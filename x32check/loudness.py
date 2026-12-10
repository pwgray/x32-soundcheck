"""Phase 2 loudness check: room level from the measurement mic, stream
loudness from the X32 USB card, small main/stream fader corrections.

Loud test: it only runs when a person presses Start (never on a schedule),
asks them to warn the room first, ramps the test signal up in 3 dB steps and
stops at the SPL ceiling.

What it plays, through one spare X32 input (the "test channel", fed from
the computer's audio out):
  1. pink noise at [loudness] noise_dbfs: a system check, logged weekly so a
     dead speaker or a changed amp shows up as a change;
  2. a speech clip: measured at the mix position (dBA) and on the stream bus
     (LUFS, dBTP). The main fader is nudged toward the speech target and the
     stream bus fader toward the stream target, each at most 3 dB;
  3. a music clip, if set: measured and reported only.

The speech numbers are corrected to "a speech mic set by auto gain, fader at
0 dB": the test channel's own meter is compared with [gain] target_dbfs and
the difference is added. So the result says how loud a gain-staged pastor's
mic would be, not how loud the test clip happened to be.

What it changes and keeps: main LR fader, stream bus fader (live, not saved
in the scene). What it changes and puts back: every listed input's mute,
the stream mute, main mute, and the test channel's mute, fader and sends.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import dsp
from . import snapshot as snapmod
from .audio import AudioError, AudioIO, Calibration, Capture
from .checks import Aborted
from .config import Config
from .limits import LimitExceeded
from .mixer import X32
from .phase2 import SETTLE_S, STEP_PAUSE_S, Phase2Job, power_avg_db
from .units import db_to_fader, fader_to_db, lin_to_db

log = logging.getLogger("x32check.loudness")

CHUNK_S = 0.5            # mic is checked against the SPL ceiling this often
METER_POLL_S = 0.05      # X32 meter sampling during a measurement
RAMP_FROM_DB = -30.0     # test channel fader start for the pink-noise ramp
RAMP_STEP_DB = 3.0
NOISY_ROOM_DBA = 60.0
SYSTEM_CHANGE_DB = 3.0   # pink-noise level this far from last time = something changed


class CeilingHit(Exception):
    pass


class LoudnessCheck(Phase2Job):
    REPORT_NAME = "loudness"

    def __init__(self, mx: X32, cfg: Config, data_dir: str | Path = ".", board_info: Optional[dict] = None,
                 audio: Optional[AudioIO] = None, audio_error: str = ""):
        super().__init__(mx, cfg, data_dir, board_info)
        self.audio = audio
        self.audio_error = audio_error
        self._play = None
        # Real audio blocks for as long as it records; the test fake returns at once.
        self.audio_realtime = bool(getattr(audio, "realtime", True))

    def start(self, manual: bool = False) -> bool:  # noqa: D401
        """Start only when a person pressed the button (spec: no loud tests on a schedule)."""
        if not manual:
            raise RuntimeError("The loudness check plays loud noise and only starts from a person pressing Start.")
        return super().start()

    # -- helpers ---------------------------------------------------------------------
    @property
    def tc(self) -> str:
        ch = self.cfg.loudness.test_channel
        return f"/ch/{ch:02d}" if ch <= 32 else f"/auxin/{ch - 32:02d}"

    def _stream_bus(self) -> Optional[int]:
        return self.cfg.stream_number if self.cfg.stream_type == "bus" else None

    def _test_paths(self) -> List[str]:
        p = [f"{self.tc}/mix/on", f"{self.tc}/mix/fader"]
        for b in range(1, 17):
            p += [f"{self.tc}/mix/{b:02d}/on", f"{self.tc}/mix/{b:02d}/level"]
        return p

    def _spl(self, x: List[float], cal: Calibration) -> float:
        return dsp.a_weighted_dbfs(x, self.audio.rate, settle=0.05) + cal.offset_db

    def _stop_play(self) -> None:
        if self._play is not None:
            try:
                self._play.stop()
            except Exception:  # noqa: BLE001
                log.exception("stopping playback failed")
            self._play = None

    def _emergency_quiet(self) -> None:
        """Ceiling hit or error: silence the test channel at once."""
        self._stop_play()
        try:
            self.guard.set(f"{self.tc}/mix/on", 0)
        except Exception:  # noqa: BLE001
            log.exception("could not mute the test channel")

    def _measure(self, mic: Capture, stream: Optional[Capture], cal: Calibration, seconds: float,
                 ceiling: float) -> Dict[str, Optional[float]]:
        """Record mic (and stream) for `seconds`, checking the ceiling every chunk."""
        mic_all: List[float] = []
        st_l: List[float] = []
        st_r: List[float] = []
        tc_meter: List[float] = []
        bus_meter: List[float] = []
        loud = self.cfg.loudness
        want_bus = bool(self.cfg.stream_path) and loud.stream_source == "meters"
        stop = threading.Event()

        def sample_meters():
            # The board's meters update ~20 times a second; average them over the whole measurement.
            while not stop.wait(METER_POLL_S):
                lvl = self.mx.strip_level(loud.test_channel)
                if lvl is not None and lvl > 0:
                    tc_meter.append(lin_to_db(lvl))
                if want_bus:
                    ol = self.mx.output_level(self.cfg.stream_type, self.cfg.stream_number)
                    if ol is not None and ol > 0:
                        bus_meter.append(lin_to_db(ol))

        sampler = threading.Thread(target=sample_meters, daemon=True)
        sampler.start()
        try:
            t = 0.0
            while t < seconds - 1e-6:
                self._check_abort()
                chunk = mic.read(CHUNK_S)[0]
                level = self._spl(chunk, cal)
                if level > ceiling:
                    raise CeilingHit(level)
                mic_all += chunk
                if stream is not None:
                    l, r = stream.read(CHUNK_S)
                    st_l += l
                    st_r += r
                t += CHUNK_S
                if not self.audio_realtime:
                    time.sleep(CHUNK_S / 5)  # fake audio returns instantly; give the meter sampler time
        finally:
            stop.set()
            sampler.join(1)
        out: Dict[str, Optional[float]] = {
            "dba": self._spl(mic_all, cal),
            "tc_meter": power_avg_db(tc_meter) if tc_meter else None,
            "lufs": None, "dbtp": None,
            "bus_meter": power_avg_db(bus_meter) if bus_meter else None,
        }
        if stream is not None and st_l:
            out["lufs"] = dsp.integrated_loudness([st_l, st_r], self.audio.rate)
            out["dbtp"] = dsp.true_peak_dbtp([st_l, st_r])
        return out

    def _move_fader(self, addr: str, cur_db: float, new_db: float) -> None:
        n = int(math.ceil(abs(new_db - cur_db)))
        for i in range(1, n + 1):
            self._check_abort()
            self.guard.set(addr, db_to_fader(cur_db + (new_db - cur_db) * i / n))
            time.sleep(STEP_PAUSE_S)
        time.sleep(SETTLE_S)

    # -- the run -----------------------------------------------------------------------
    def _run(self) -> None:
        cfg, mx, loud = self.cfg, self.mx, self.cfg.loudness

        # 0. Can we run at all?
        if not loud.test_channel:
            self._fault("No test channel set. Paul: set [loudness] test_channel in config.toml to the spare "
                        "X32 input fed from the computer's audio out.")
            return
        if self.audio is None:
            self._fault("The measurement mic isn't available: " + (self.audio_error or "audio not set up") + ".")
            return
        cal = Calibration.load(self.data / cfg.audio.calibration_file)
        if cal is None:
            self._fault("The measurement mic hasn't been calibrated. Paul: run 'calibrate-mic' once with a "
                        "handheld SPL meter.")
            return

        # 1. A person confirms the room is warned. Never runs without this.
        a = self._ask("confirm", "This plays loud test noise through the main speakers for about a minute. "
                      "Warn anyone in the room and keep away from the speakers. Start?", ["Start", "Cancel"])
        if a != "Start":
            self._result(None, "Loudness check", "skip", "Cancelled before any sound was played")
            return
        stream_ok = False
        if cfg.stream_path:
            a = self._ask("confirm", "Is the live stream OFF-AIR right now? (The test sound also goes to the "
                          "stream bus so its loudness can be measured.)", ["Yes", "No"])
            stream_ok = a == "Yes"
            if not stream_ok:
                self._warn("Stream loudness not measured: the stream might be live, so the stream bus stayed muted.")
        else:
            self._warn("The stream output is not set in config.toml, so stream loudness was not measured.")

        # 2. Snapshot (for Undo) including the test channel and its sends.
        self._set(step="Saving the board's current settings (for Undo)")
        self.undo_snapshot = snapmod.take(mx, cfg, self.board_info, extra=self._test_paths())
        path = self.undo_snapshot.save(self.data / "snapshots", "before-loudness")
        self._set(undo_available=True)
        self._note(f"Saved current settings to {path.name}")
        outs = snapmod.output_paths(cfg)
        main_start = self.undo_snapshot.values.get(outs["main_fader"])
        stream_start = self.undo_snapshot.values.get(outs.get("stream_fader", ""), None)

        # 3. Temporary routing: only the test channel to the mains (and stream bus).
        self._set(step="Muting microphones and setting up the test channel")
        for inp in cfg.inputs:
            self._temp_set(f"{inp.strip}/mix/on", 0)
        self._temp_set(f"{self.tc}/mix/fader", db_to_fader(RAMP_FROM_DB))
        bus = self._stream_bus()
        for b in range(1, 17):
            if b == bus and stream_ok:
                self._temp_set(f"{self.tc}/mix/{b:02d}/on", 1)
                self._temp_set(f"{self.tc}/mix/{b:02d}/level", db_to_fader(0.0))
            else:
                self._temp_set(f"{self.tc}/mix/{b:02d}/on", 0)   # keep test noise out of monitors
        self._temp_set(f"{self.tc}/mix/on", 1)
        self._temp_set(outs["main_on"], 1)
        if "stream_on" in outs:
            self._temp_set(outs["stream_on"], 1 if stream_ok else 0)
        if cfg.stream_type == "mtx" and stream_ok:
            self._warn("The stream is a matrix, so the test channel can't be sent to it directly; the stream "
                       "reading follows whatever feeds that matrix.")

        try:
            mic = self.audio.open_mic()
        except AudioError as e:
            self._fault(f"Could not open the measurement mic: {e}")
            self._restore_outputs()
            return
        stream_cap = None
        if stream_ok and loud.stream_source == "usb":
            try:
                stream_cap = self.audio.open_stream()
            except (AudioError, RuntimeError) as e:
                self._warn(f"Could not record the stream bus from the X32 USB card ({e}); stream not measured.")
        try:
            self._sequence(mic, stream_cap, cal, outs, main_start, stream_start, stream_ok)
        except CeilingHit as e:
            self._emergency_quiet()
            self._fault(f"Stopped: the room reached {e.args[0]:.0f} dBA, above the {loud.spl_ceiling_dba:.0f} dBA "
                        "ceiling. Check the amp and main levels before running it again.")
        except LimitExceeded as e:
            self._emergency_quiet()
            self._fault(f"Stopped by a safety limit: {e}")
        except (Aborted, Exception):
            self._emergency_quiet()
            raise
        finally:
            self._stop_play()
            mic.close()
            if stream_cap is not None:
                stream_cap.close()
        self._set(step="Putting the microphones and test channel back")
        self._restore_outputs()
        self._set(step="Finished")

    def _sequence(self, mic: Capture, stream_cap: Optional[Capture], cal: Calibration, outs: Dict[str, str],
                  main_start, stream_start, stream_ok: bool) -> None:
        cfg, loud, rate = self.cfg, self.cfg.loudness, self.audio.rate
        ceiling = loud.spl_ceiling_dba

        # Background noise first (nothing playing yet).
        self._set(step="Measuring the room's background noise (quiet please)")
        bg = self._spl(mic.read(2.0)[0], cal)
        self._result(None, "Room background noise", "ok" if bg < NOISY_ROOM_DBA else "warn", f"{bg:.0f} dBA")
        if bg >= NOISY_ROOM_DBA:
            self._warn(f"The room is noisy ({bg:.0f} dBA), so the readings may be high.")

        # Pink noise: ramp up in 3 dB steps, stop at the ceiling.
        self._set(step="Pink noise: raising the level slowly")
        self._play = self.audio.play(dsp.pink_noise(10.0, rate, loud.noise_dbfs, seed=1))
        fdb = RAMP_FROM_DB
        while True:
            time.sleep(SETTLE_S)
            self._measure(mic, None, cal, CHUNK_S, ceiling)
            if fdb >= 0.0:
                break
            fdb = min(0.0, fdb + RAMP_STEP_DB)
            self.guard.set(f"{self.tc}/mix/fader", db_to_fader(fdb))
        self._set(step="Pink noise: measuring")
        pink = self._measure(mic, None, cal, 3.0, ceiling)["dba"]
        self._stop_play()
        detail = f"{pink:.1f} dBA at the mix position from {loud.noise_dbfs:.0f} dBFS pink noise"
        status = "ok"
        prev = [r for r in self._last_history("loudness") if r.get("pink_dba")]
        if prev:
            last = float(prev[-1]["pink_dba"])
            detail += f" (last time {last:.1f})"
            if abs(pink - last) > SYSTEM_CHANGE_DB:
                status = "warn"
                self._warn(f"The system is {pink - last:+.0f} dB different from last time with the same test "
                           "signal. Check amps, speakers and the main level.")
        self._result(None, "System check (pink noise)", status, detail)

        # Speech clip: room level and stream loudness.
        clip = self._clip(loud.speech_clip, speech=True)
        self._set(step="Playing the speech test")
        self._play = self.audio.play(clip)
        time.sleep(SETTLE_S)
        m = self._measure(mic, stream_cap, cal, loud.measure_seconds, ceiling)
        corr = self._correction(m)
        speech = m["dba"] + corr
        lufs = m["lufs"] + corr if m["lufs"] is not None else None
        dbtp = m["dbtp"] + corr if m["dbtp"] is not None else None

        changed = False
        main_new = self._adjust_main(outs, main_start, speech)
        changed |= main_new is not None
        stream_new = None
        if lufs is not None and stream_start is not None:
            stream_new = self._adjust_stream(outs, stream_start, lufs, dbtp)
            changed |= stream_new is not None
        if changed:
            self._set(step="Playing the speech test again to confirm")
            m2 = self._measure(mic, stream_cap, cal, loud.measure_seconds, ceiling)
            speech2 = m2["dba"] + self._correction(m2)
            lufs2 = m2["lufs"] + self._correction(m2) if m2["lufs"] is not None else None
            dbtp2 = m2["dbtp"] + self._correction(m2) if m2["dbtp"] is not None else None
        else:
            speech2, lufs2, dbtp2 = speech, lufs, dbtp
        self._stop_play()
        self._report_speech(speech, speech2, main_start, main_new)
        if stream_cap is not None:
            self._report_stream(lufs, dbtp, lufs2, dbtp2, stream_start, stream_new)
        elif stream_ok and loud.stream_source == "meters" and m["bus_meter"] is not None:
            self._result(None, "Stream (estimate)", "warn",
                         f"Stream bus meter averaged {m['bus_meter'] + corr:.0f} dBFS. This is only an estimate, "
                         "so nothing was changed. Set stream_source = \"usb\" for a real LUFS reading.")

        # Music: report only.
        music = None
        if loud.music_clip:
            self._set(step="Playing the music test")
            self._play = self.audio.play(self._clip(loud.music_clip, speech=False))
            time.sleep(SETTLE_S)
            mm = self._measure(mic, None, cal, loud.measure_seconds, ceiling)
            self._stop_play()
            music = mm["dba"]
            lo, hi = loud.music_target_dba
            ok = lo <= music <= hi
            self._result(None, "Music level (report only)", "ok" if ok else "warn",
                         f"{music:.1f} dBA with the band channels as the clip was mixed (target {lo:.0f}-{hi:.0f}). "
                         + ("" if ok else "Adjust the band DCA by ear; the script does not change it."))

        self._history("loudness", {
            "background_dba": round(bg, 1), "pink_dba": round(pink, 1),
            "speech_dba_before": round(speech, 1), "speech_dba_after": round(speech2, 1),
            "stream_lufs_before": "" if lufs is None else round(lufs, 1),
            "stream_lufs_after": "" if lufs2 is None else round(lufs2, 1),
            "stream_dbtp_after": "" if dbtp2 is None else round(dbtp2, 1),
            "main_fader_db": round(main_new if main_new is not None else fader_to_db(main_start), 1),
            "stream_fader_db": "" if stream_start is None else
            round(stream_new if stream_new is not None else fader_to_db(stream_start), 1),
            "music_dba": "" if music is None else round(music, 1),
            "calibration_offset": round(cal.offset_db, 2),
        })

    def _clip(self, path: str, speech: bool) -> List[float]:
        rate = self.audio.rate
        secs = max(self.cfg.loudness.measure_seconds + 2, 6.0)
        if path:
            p = Path(path) if Path(path).is_absolute() else self.data / path
            try:
                x, _ = dsp.read_wav(p, rate)
                return x
            except (OSError, ValueError, EOFError) as e:
                self._warn(f"Could not read {p.name} ({e}); using the built-in test signal instead.")
        if not speech:
            return dsp.pink_noise(secs, rate, -14.0, seed=3)
        self._note("No speech clip set; using built-in speech-like noise. A recording of the pastor is better.")
        return dsp.speech_like(secs, rate, -18.0, seed=2)

    def _correction(self, m: Dict[str, Optional[float]]) -> float:
        """dB to add so the reading means 'a speech mic gain-staged to the target, fader 0 dB'."""
        if m["tc_meter"] is None:
            return 0.0
        return self.cfg.gain.target_dbfs - m["tc_meter"]

    def _adjust_main(self, outs: Dict[str, str], main_start, speech: float) -> Optional[float]:
        lo, hi = self.cfg.loudness.speech_target_dba
        if lo <= speech <= hi or main_start is None:
            return None
        cur = fader_to_db(main_start)
        if not math.isfinite(cur):
            self._warn("The main fader is all the way down, so it was not adjusted.")
            return None
        addr = outs["main_fader"]
        self.guard.allow_fader(addr, main_start, self.cfg.loudness.max_bus_change_db)
        want = cur + ((lo + hi) / 2 - speech)
        new = round(self.guard.headroom(addr, want) * 2) / 2
        if abs(new - cur) < 0.25:
            return None
        self._set(step="Adjusting the main fader")
        self._move_fader(addr, cur, new)
        return new

    def _adjust_stream(self, outs: Dict[str, str], stream_start, lufs: float, dbtp: Optional[float]) -> Optional[float]:
        loud = self.cfg.loudness
        want = loud.stream_lufs - lufs
        if dbtp is not None:
            want = min(want, loud.stream_true_peak - dbtp)
        if abs(want) < 1.0:
            return None
        cur = fader_to_db(stream_start)
        if not math.isfinite(cur):
            self._warn("The stream bus fader is all the way down, so it was not adjusted.")
            return None
        addr = outs["stream_fader"]
        self.guard.allow_fader(addr, stream_start, loud.max_bus_change_db)
        new = round(self.guard.headroom(addr, cur + want) * 2) / 2
        if abs(new - cur) < 0.25:
            return None
        self._set(step="Adjusting the stream bus fader")
        self._move_fader(addr, cur, new)
        return new

    def _report_speech(self, before: float, after: float, main_start, main_new: Optional[float]) -> None:
        lo, hi = self.cfg.loudness.speech_target_dba
        ok = lo - 0.5 <= after <= hi + 0.5
        if main_new is None:
            detail = f"{after:.1f} dBA (target {lo:.0f}-{hi:.0f})"
            if not ok:
                detail += ". The main fader was not moved."
        else:
            cur = fader_to_db(main_start)
            detail = (f"{before:.1f} → {after:.1f} dBA (target {lo:.0f}-{hi:.0f}). Main fader {cur:+.1f} → "
                      f"{main_new:+.1f} dB, live now but NOT saved in the scene: save the scene by hand to keep it.")
            if not ok:
                detail += f" The {self.cfg.loudness.max_bus_change_db:g} dB limit stopped it short of the target."
        self._result(None, "Speech level in the room", "ok" if ok else "warn", detail)
        if not ok:
            self._warn(f"Speech level is {after:.0f} dBA, outside {lo:.0f}-{hi:.0f}. Paul should check the main "
                       "level; the script only moves it 3 dB per run.")

    def _report_stream(self, lufs, dbtp, lufs2, dbtp2, stream_start, stream_new) -> None:
        loud = self.cfg.loudness
        if lufs2 is None:
            self._warn("No audio came back from the stream bus on the USB card. Check the card routing.")
            return
        ok = abs(lufs2 - loud.stream_lufs) <= 1.5 and (dbtp2 is None or dbtp2 <= loud.stream_true_peak + 0.3)
        detail = f"{lufs2:.1f} LUFS, true peak {dbtp2:.1f} dBTP (target {loud.stream_lufs:.0f} LUFS, " \
                 f"peak ≤ {loud.stream_true_peak:.0f} dBTP)"
        if stream_new is not None:
            cur = fader_to_db(stream_start)
            detail = (f"{lufs:.1f} → " + detail + f". Stream fader {cur:+.1f} → {stream_new:+.1f} dB, "
                      "live now but NOT saved in the scene.")
        self._result(None, "Stream loudness", "ok" if ok else "warn", detail)
        if not ok:
            self._warn(f"Stream is {lufs2:.0f} LUFS / {dbtp2:.0f} dBTP after the check; Paul should look at the "
                       "stream bus level or its limiter.")
