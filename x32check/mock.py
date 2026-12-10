"""A small fake X32 for testing without the board.

It answers the same OSC messages this program uses: /info, /xremote,
/meters ,s /meters/0, get/set of channel, headamp, bus and main parameters,
and /load scene. It is not a full emulator; for that see Patrick-Gilles
Maillot's X32 emulator (README has the link).

Phase 2 additions:
  * channel meters follow the preamp gain, so auto gain has something to trim
  * bus meters show the test signal on its way to the stream bus
  * MockAudio simulates the measurement mic in the room and the X32 USB
    stream capture, from the board's faders and mutes
"""
from __future__ import annotations

import math
import random
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from . import dsp, osc
from .audio import AudioIO, Capture, Playback
from .units import fader_to_db, headamp_gain_to_db

REF_GAIN_DB = 24.0   # mock.live(ch, dbfs) is the meter level with the preamp at this gain


def default_state() -> Dict[str, Any]:
    s: Dict[str, Any] = {}
    for n in range(1, 33):
        s[f"/ch/{n:02d}/config/name"] = f"Ch {n}"
        s[f"/ch/{n:02d}/config/source"] = n
        s[f"/ch/{n:02d}/mix/on"] = 1
        s[f"/ch/{n:02d}/mix/fader"] = 0.75
        s[f"/-ha/{n - 1:02d}/index"] = n - 1
        for b in range(1, 17):
            s[f"/ch/{n:02d}/mix/{b:02d}/on"] = 1
            s[f"/ch/{n:02d}/mix/{b:02d}/level"] = 0.0
    for n in range(1, 9):
        s[f"/auxin/{n:02d}/config/name"] = f"Aux {n}"
        s[f"/auxin/{n:02d}/config/source"] = 32 + n
        s[f"/auxin/{n:02d}/mix/on"] = 1
        s[f"/auxin/{n:02d}/mix/fader"] = 0.75
        s[f"/-ha/{31 + n:02d}/index"] = -1
        for b in range(1, 17):
            s[f"/auxin/{n:02d}/mix/{b:02d}/on"] = 1
            s[f"/auxin/{n:02d}/mix/{b:02d}/level"] = 0.0
    for n in range(128):
        s[f"/headamp/{n:03d}/gain"] = 0.5
        s[f"/headamp/{n:03d}/phantom"] = 0
    for n in range(1, 17):
        s[f"/bus/{n:02d}/mix/on"] = 1
        s[f"/bus/{n:02d}/mix/fader"] = 0.75
    for n in range(1, 7):
        s[f"/mtx/{n:02d}/mix/on"] = 1
        s[f"/mtx/{n:02d}/mix/fader"] = 0.75
    s["/main/st/mix/on"] = 1
    s["/main/st/mix/fader"] = 0.75
    return s


def _quantize(v: Any) -> Any:
    # The real board stores values at a fixed resolution; mimic a little rounding.
    if isinstance(v, float):
        return round(v * 1023) / 1023
    return v


class MockX32:
    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, port))
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.state = default_state()
        self.scenes: Dict[int, Dict[str, Any]] = {}
        self.signals: Dict[int, float] = {}   # strip 1-40 -> linear level
        self.loaded: List[int] = []
        self.violations: List[str] = []
        self.received: List[Tuple[str, list]] = []
        self.meter_subs: Dict[Tuple[str, int], float] = {}
        self.silent = False   # simulate a board that stops answering
        self.audio_src: Optional[Tuple[int, float]] = None  # (strip, rms dBFS) MockAudio is playing
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._serve, daemon=True),
                         threading.Thread(target=self._meter_loop, daemon=True)]

    def start(self) -> "MockX32":
        for t in self._threads:
            t.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(1)
        self.sock.close()

    def live(self, ch: int, dbfs: float = -20.0) -> None:
        self.signals[ch] = 10 ** (dbfs / 20)

    def dead(self, ch: int) -> None:
        self.signals.pop(ch, None)

    # -- signal chain (for Phase 2) ---------------------------------------------
    @staticmethod
    def strip(ch: int) -> str:
        return f"/ch/{ch:02d}" if ch <= 32 else f"/auxin/{ch - 32:02d}"

    def gain_offset_db(self, ch: int) -> float:
        """How far this strip's preamp gain is from REF_GAIN_DB."""
        if ch > 32:
            return 0.0
        idx = self.state.get(f"/-ha/{ch - 1:02d}/index", -1)
        if not isinstance(idx, int) or idx < 0:
            return 0.0
        return headamp_gain_to_db(self.state[f"/headamp/{idx:03d}/gain"]) - REF_GAIN_DB

    def to_main_db(self, ch: int) -> Optional[float]:
        """Level change from strip input to the main LR output, or None if muted."""
        st, p = self.state, self.strip(ch)
        if not st[f"{p}/mix/on"] or not st["/main/st/mix/on"]:
            return None
        v = self.gain_offset_db(ch) + fader_to_db(st[f"{p}/mix/fader"]) + fader_to_db(st["/main/st/mix/fader"])
        return v if math.isfinite(v) else None

    def to_bus_db(self, ch: int, bus: int) -> Optional[float]:
        """Level change from strip input to a mix bus output (post-fader send), or None."""
        st, p, b = self.state, self.strip(ch), f"/bus/{bus:02d}"
        if not (st[f"{p}/mix/on"] and st[f"{p}/mix/{bus:02d}/on"] and st[f"{b}/mix/on"]):
            return None
        v = (self.gain_offset_db(ch) + fader_to_db(st[f"{p}/mix/fader"])
             + fader_to_db(st[f"{p}/mix/{bus:02d}/level"]) + fader_to_db(st[f"{b}/mix/fader"]))
        return v if math.isfinite(v) else None

    def _reply(self, addr, address: str, *args) -> None:
        self.sock.sendto(osc.encode(address, *args), addr)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if self.silent:
                continue
            try:
                address, args = osc.decode(data)
            except Exception:  # noqa: BLE001
                continue
            self.received.append((address, args))
            self._handle(addr, address, args)

    def _handle(self, addr, address: str, args: list) -> None:
        if address.startswith(("/save", "/delete", "/copy", "/rename")):
            self.violations.append(address)
            return
        if address in ("/info", "/xinfo"):
            if address == "/info":
                self._reply(addr, "/info", "V2.07", "mock-x32", "X32", "4.06")
            else:
                self._reply(addr, "/xinfo", "127.0.0.1", "mock-x32", "X32", "4.06")
            return
        if address == "/xremote":
            return
        if address == "/meters":
            if args and args[0] == "/meters/0":
                self.meter_subs[addr] = time.time() + 10.0
            return
        if address == "/load":
            if len(args) >= 2 and args[0] == "scene":
                n = int(args[1])
                self.loaded.append(n)
                self.state.update(self.scenes.get(n, {}))
            return
        if not args:
            if address in self.state:
                self._reply(addr, address, self.state[address])
            return
        if address in self.state:
            self.state[address] = _quantize(args[0])

    def _meter_loop(self) -> None:
        while not self._stop.wait(0.05):
            now = time.time()
            vals = [0.0] * 70
            for ch, lvl in list(self.signals.items()):
                if 1 <= ch <= 40:
                    g = 10 ** (self.gain_offset_db(ch) / 20)
                    vals[ch - 1] = min(1.0, lvl * g * (0.7 + 0.3 * abs(math.sin(now * 3 + ch))))
            if self.audio_src:
                ch, src_db = self.audio_src
                if 1 <= ch <= 40:  # channel meters are pre-fader: they show the test signal whenever it plays
                    vals[ch - 1] = min(1.0, 10 ** ((src_db + self.gain_offset_db(ch)) / 20)
                                       * (0.7 + 0.3 * abs(math.sin(now * 4))))
                for bus in range(1, 17):
                    d = self.to_bus_db(ch, bus)
                    if d is not None:
                        vals[47 + bus] = min(1.0, 10 ** ((src_db + d) / 20) * (0.7 + 0.3 * abs(math.sin(now * 5))))
            blob = osc.meter_blob(vals)
            for addr, until in list(self.meter_subs.items()):
                if until < now:
                    self.meter_subs.pop(addr, None)
                    continue
                try:
                    self._reply(addr, "/meters/0", blob)
                except OSError:
                    pass


class _MockPlayback(Playback):
    def __init__(self, audio: "MockAudio"):
        self.audio = audio

    def stop(self) -> None:
        self.audio.signal = None
        self.audio.mock.audio_src = None


class _MockCapture(Capture):
    def __init__(self, audio: "MockAudio", kind: str):
        self.audio, self.kind, self.pos = audio, kind, 0

    def read(self, seconds: float) -> List[List[float]]:
        a = self.audio
        n = int(seconds * a.rate)
        if a.realtime:
            time.sleep(seconds)
        sig = a.signal
        if self.kind == "mic":
            chain = a.mock.to_main_db(a.test_channel) if sig else None
            g = 10 ** ((chain + a.room_db) / 20) if chain is not None else 0.0
            floor = 10 ** ((a.noise_floor_dba - a.mic_offset_db) / 20)
            out = [a.rng.gauss(0.0, floor) for _ in range(n)]
        else:
            chain = a.mock.to_bus_db(a.test_channel, a.stream_bus) if sig else None
            g = 10 ** (chain / 20) if chain is not None else 0.0
            out = [0.0] * n
        if g and sig:
            L = len(sig)
            for i in range(n):
                out[i] += sig[(self.pos + i) % L] * g
        self.pos += n
        return [out] if self.kind == "mic" else [out, list(out)]


class MockAudio(AudioIO):
    """A pretend room: what the measurement mic and the X32 USB stream capture
    would hear, given the mock board's faders and mutes.

    True SPL = A-weighted dBFS at the mic + mic_offset_db, so a test can
    calibrate with Calibration(offset_db=mock_audio.mic_offset_db).
    """

    def __init__(self, mock: MockX32, test_channel: int, stream_bus: int = 0, rate: int = 16000,
                 room_db: float = -23.0, mic_offset_db: float = 120.0, noise_floor_dba: float = 35.0,
                 realtime: bool = False, seed: int = 7):
        self.mock, self.test_channel, self.stream_bus, self.rate = mock, test_channel, stream_bus, rate
        self.room_db, self.mic_offset_db, self.noise_floor_dba = room_db, mic_offset_db, noise_floor_dba
        self.realtime = realtime
        self.rng = random.Random(seed)
        self.signal: Optional[List[float]] = None
        self.played: List[float] = []   # rms dBFS of each signal played, for tests

    def play(self, signal, loop: bool = True) -> Playback:
        self.signal = list(signal)
        lvl = dsp.rms_dbfs(self.signal)
        self.played.append(lvl)
        self.mock.audio_src = (self.test_channel, lvl)
        return _MockPlayback(self)

    def open_mic(self) -> Capture:
        return _MockCapture(self, "mic")

    def open_stream(self) -> Capture:
        if not self.stream_bus:
            raise RuntimeError("MockAudio has no stream bus set")
        return _MockCapture(self, "stream")


def run_demo(port: int = 10023, dead: Optional[Set[int]] = None, live_channels=range(1, 41)) -> None:
    """Run a fake board on this computer until Ctrl+C."""
    m = MockX32("127.0.0.1", port).start()
    for ch in live_channels:
        if not dead or ch not in dead:
            m.live(ch, random.uniform(-30, -15))
    print(f"Fake X32 listening on 127.0.0.1:{m.port}. Dead channels: {sorted(dead or [])}. Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        if m.violations:
            print("WARNING: program tried to save to the board:", m.violations)
        m.stop()
