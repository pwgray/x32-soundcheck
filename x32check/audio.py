"""Measurement mic, X32 USB stream capture and test-signal playback.

On the Pi (Linux) this uses ALSA's `arecord` and `aplay` (package alsa-utils,
installed on Raspberry Pi OS). Nothing else to install.

* Mic: the Dayton iMM-6C plugs into the Pi's USB (or an ECM8000 through the
  Scarlett 2i2). One channel is read.
* Stream: the X32's USB card shows up as a 32-in/32-out sound card. The
  stream bus is routed to two of its outputs (Routing > Card Output on the
  board), and those two channels are read for LUFS and true peak.
* Playback: pink noise and the speech clip play from the computer's audio
  out (e.g. the iMM-6C's line out) into one spare X32 line input, the
  "test channel".

Run `py -m x32check audio-devices` to list device names for config.toml.
"""
from __future__ import annotations

import array
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

from . import dsp
from .config import AudioSettings, LoudnessSettings

log = logging.getLogger("x32check.audio")


class AudioError(Exception):
    pass


# --- calibration -----------------------------------------------------------------

@dataclass
class Calibration:
    offset_db: float           # add to A-weighted dBFS to get dBA SPL
    calibrated_at: str = ""
    reference_dba: float = 0.0
    note: str = ""

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.__dict__, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> Optional["Calibration"]:
        p = Path(path)
        if not p.exists():
            return None
        try:
            return cls(**json.loads(p.read_text(encoding="utf-8")))
        except (ValueError, TypeError):
            log.warning("could not read %s", p)
            return None


def calibrate(measured_dbfs_a: float, meter_dba: float, note: str = "") -> Calibration:
    """Offset from one reading: the handheld SPL meter (A, slow) vs the mic's A-weighted dBFS."""
    return Calibration(offset_db=meter_dba - measured_dbfs_a,
                       calibrated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                       reference_dba=meter_dba, note=note)


# --- interfaces -------------------------------------------------------------------

class Capture:
    """An open input. read() returns one list of floats per selected channel."""

    def read(self, seconds: float) -> List[List[float]]:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Playback:
    def stop(self) -> None:
        pass


class AudioIO:
    """What the Phase 2 jobs need from the audio side. AlsaIO is the real one;
    mock.MockAudio simulates the room for tests and home practice."""

    rate: int = 48000

    def open_mic(self) -> Capture:
        raise NotImplementedError

    def open_stream(self) -> Capture:
        """Two channels (left, right) of the stream bus from the X32 USB card."""
        raise NotImplementedError

    def play(self, signal: Sequence[float], loop: bool = True) -> Playback:
        raise NotImplementedError


# --- ALSA (Raspberry Pi / Linux) ----------------------------------------------------

_FORMATS = {"S16_LE": ("h", 2, 32768.0), "S32_LE": ("i", 4, 2147483648.0)}


class _AlsaCapture(Capture):
    def __init__(self, device: str, fmt: str, rate: int, nch: int, pick: Sequence[int]):
        if fmt not in _FORMATS:
            raise AudioError(f"audio format {fmt} not supported; use S16_LE or S32_LE (with a plughw: device)")
        self.code, self.width, self.full = _FORMATS[fmt]
        self.rate, self.nch, self.pick = rate, nch, [p - 1 for p in pick]
        cmd = ["arecord", "-q", "-D", device, "-f", fmt, "-r", str(rate), "-c", str(nch), "-t", "raw"]
        log.info("capture: %s", " ".join(cmd))
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            raise AudioError(f"could not start arecord: {e}") from e
        self.buf = bytearray()
        self.cv = threading.Condition()
        self.done = False
        # A reader thread drains the pipe all the time so a 32-channel USB
        # capture never overruns while we're busy with the other device.
        self.thread = threading.Thread(target=self._drain, daemon=True)
        self.thread.start()

    def _drain(self) -> None:
        while True:
            chunk = self.proc.stdout.read1(65536) if hasattr(self.proc.stdout, "read1") else self.proc.stdout.read(65536)
            with self.cv:
                if not chunk:
                    self.done = True
                    self.cv.notify_all()
                    return
                self.buf += chunk
                self.cv.notify_all()

    def read(self, seconds: float) -> List[List[float]]:
        frame = self.width * self.nch
        need = int(seconds * self.rate) * frame
        deadline = time.time() + seconds + 3.0
        with self.cv:
            while len(self.buf) < need and not self.done:
                if not self.cv.wait(max(0.0, deadline - time.time())) and time.time() >= deadline:
                    break
            if len(self.buf) < need:
                err = self.proc.stderr.read().decode(errors="replace") if self.done else ""
                raise AudioError(f"audio device stopped sending ({err.strip() or 'timeout'})")
            data = bytes(self.buf[:need])
            del self.buf[:need]
        a = array.array(self.code)
        a.frombytes(data)
        if sys.byteorder != "little":
            a.byteswap()
        return [[v / self.full for v in a[p::self.nch]] for p in self.pick]

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(2)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()


class _AlsaPlayback(Playback):
    def __init__(self, device: str, signal: Sequence[float], rate: int, loop: bool):
        fd, self.path = tempfile.mkstemp(suffix=".wav", prefix="x32check-")
        os.close(fd)
        dsp.write_wav(self.path, signal, rate)
        self.device, self.loop = device, loop
        self.proc: Optional[subprocess.Popen] = None
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self.proc = subprocess.Popen(["aplay", "-q", "-D", self.device, self.path],
                                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                self.proc.wait()
                if not self.loop:
                    break
        except OSError:
            log.exception("aplay failed")

    def stop(self) -> None:
        self._stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.thread.join(2)
        try:
            os.unlink(self.path)
        except OSError:
            pass


class AlsaIO(AudioIO):
    def __init__(self, audio: AudioSettings, loud: LoudnessSettings):
        for tool in ("arecord", "aplay"):
            if shutil.which(tool) is None:
                raise AudioError(f"'{tool}' not found. Phase 2 audio runs on the Pi (Linux): "
                                 "sudo apt install alsa-utils")
        self.a, self.l = audio, loud
        self.rate = audio.rate

    def open_mic(self) -> Capture:
        return _AlsaCapture(self.a.mic_device, self.a.mic_format, self.rate, self.a.mic_channels,
                            [self.a.mic_channel])

    def open_stream(self) -> Capture:
        return _AlsaCapture(self.l.usb_device, self.l.usb_format, self.rate, self.l.usb_channels,
                            [self.l.stream_usb_left, self.l.stream_usb_right])

    def play(self, signal: Sequence[float], loop: bool = True) -> Playback:
        return _AlsaPlayback(self.a.play_device, signal, self.rate, loop)


def list_devices() -> str:
    out = []
    for tool in ("arecord", "aplay"):
        if shutil.which(tool) is None:
            out.append(f"{tool}: not installed (Linux/Pi only)")
            continue
        r = subprocess.run([tool, "-l"], capture_output=True, text=True)
        out.append(f"== {tool} -l ==\n{r.stdout or r.stderr}")
    out.append("Use names like plughw:CARD=<card name>,DEV=0 in config.toml [audio] and [loudness].")
    return "\n".join(out)
