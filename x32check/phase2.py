"""Phase 2 shared pieces: the base class for jobs that change the board
within limits, plus the auto gain job.

Both Phase 2 jobs reuse the Phase 1 machinery (background thread, prompts,
Undo, STOP, report) from checks.SetupCheck. What they add:

* every write goes through limits.GuardedWriter, so the hard limits can't be
  bypassed by a bug elsewhere;
* "temporary" settings (mutes, the test channel) are recorded first and put
  back at the end of the run, on STOP, on error and on Undo;
* a CSV history per job in history/, so Paul can compare week to week.
"""
from __future__ import annotations

import csv
import json
import logging
import math
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import snapshot as snapmod
from .checks import SetupCheck
from .config import Config, InputDef
from .limits import GuardedWriter
from .mixer import X32
from .units import SILENCE_DB, db_to_headamp_gain, headamp_gain_to_db, lin_to_db

log = logging.getLogger("x32check.phase2")

STEP_PAUSE_S = 0.15   # pause between 1 dB steps, so a change is a smooth move not a jump
SETTLE_S = 0.25       # wait after a write before measuring


def power_avg_db(dbs: Sequence[float]) -> float:
    """Average of dB readings on a power basis (what an RMS meter would show)."""
    if not dbs:
        return SILENCE_DB
    return 10 * math.log10(sum(10 ** (d / 10) for d in dbs) / len(dbs))


class Phase2Job(SetupCheck):
    """SetupCheck's runner (thread, prompts, Undo, STOP, report) with guarded writes."""

    REPORT_NAME = "phase2"

    def __init__(self, mx: X32, cfg: Config, data_dir: str | Path = ".", board_info: Optional[dict] = None):
        super().__init__(mx, cfg, data_dir, board_info)
        self.guard = GuardedWriter(mx)

    # -- writes ------------------------------------------------------------------
    def _temp_set(self, address: str, value: Any) -> None:
        """Change a setting that is put back at the end of the run."""
        if address not in self.ready_outputs:
            self.ready_outputs[address] = self.undo_snapshot.values.get(address) if self.undo_snapshot else None
            if self.ready_outputs[address] is None:
                self.ready_outputs[address] = self.mx.get(address)
        self.guard.allow_temp(address)
        self.guard.set(address, value)

    def _restore_outputs(self) -> None:
        if not self.ready_outputs:
            return
        try:
            res = snapmod.restore(self.mx, snapmod.Snapshot(taken_at="", values=self.ready_outputs))
            self._note(f"Temporary settings put back ({len(res['changed'])} changed)")
            if res["failed"]:
                self._fault("Could not confirm these were put back: " + ", ".join(res["failed"])
                            + ". Check them on the board, or press Undo.")
        except Exception:  # noqa: BLE001 - must not hide the original problem
            log.exception("restore of temporary settings failed")
            self._fault("Could not put the mutes back. Check MAIN, the stream bus and channel mutes on the "
                        "board, or press STOP.")
        self.ready_outputs = {}

    def panic(self) -> str:
        """Stop; reload the Sunday scene, or with no scene put back the whole snapshot."""
        self.abort()
        self.wait(5)
        if self.cfg.sunday_scene is None and self.undo_snapshot is not None:
            res = snapmod.restore(self.mx, self.undo_snapshot)
            msg = f"Stopped. No Sunday scene is set, so {len(res['changed'])} settings were put back as they were."
            self._note(msg)
            self._set(status="stopped", prompt=None)
            return msg
        return super().panic()

    # -- files ---------------------------------------------------------------------
    def _known_good(self) -> Dict[str, Any]:
        p = self.data / "known_good.json"
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except ValueError:
                self._warn("known_good.json could not be read; using today's settings as the reference.")
        return {}

    def _history(self, name: str, row: Dict[str, Any]) -> None:
        folder = self.data / "history"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.csv"
        new = not path.exists()
        row = {"date": time.strftime("%Y-%m-%d %H:%M"), **row}
        with path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(row.keys()))
            if new:
                w.writeheader()
            w.writerow(row)

    def _last_history(self, name: str) -> List[Dict[str, str]]:
        path = self.data / "history" / f"{name}.csv"
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))


class AutoGain(Phase2Job):
    """Prompt each input in turn, measure it on the X32 meter, trim the preamp.

    Limits: whole-dB steps, never more than [gain] max_change_db (at most 10 dB)
    from the saved value (known_good.json, or the board's value at the start).
    Inputs with no X32 preamp (Aux In, digital sources) are measured and get a
    recommendation only.
    """

    REPORT_NAME = "gain"

    def _run(self) -> None:
        cfg, mx = self.cfg, self.mx
        self._set(step="Saving the board's current settings (for Undo)")
        self.undo_snapshot = snapmod.take(mx, cfg, self.board_info)
        path = self.undo_snapshot.save(self.data / "snapshots", "before-gain")
        self._set(undo_available=True)
        self._note(f"Saved current settings to {path.name}")
        for addr in self.undo_snapshot.missing:
            self._warn(f"Could not read {addr} from the board (it will not be part of Undo).")
        kg = self._known_good().get("channels", {})
        if not kg:
            self._warn("No known-good file, so gain limits are measured from today's starting gains.")
        self._check_abort()

        # Mains and stream stay muted while people talk into mics at full level.
        self._set(step="Muting mains and stream while gains are set")
        outs = snapmod.output_paths(cfg)
        for key in ("main_on", "stream_on"):
            if key in outs:
                self._temp_set(outs[key], 0)
        if cfg.stream_path is None:
            self._warn("The stream output is not set in config.toml, so the stream was NOT muted.")
        self._note("Mains muted" + (" and stream muted" if cfg.stream_path else ""))

        rows = []
        for inp in cfg.inputs:
            self._check_abort()
            row = self._gain_one(inp, kg.get(str(inp.ch), {}))
            if row:
                rows.append(row)

        self._set(step="Unmuting mains and stream")
        self._restore_outputs()
        for r in rows:
            self._history("gain", r)
        self._set(step="Finished")

    # -- one input -------------------------------------------------------------------
    def _listen(self, inp: InputDef, text: str, seconds: float, first: bool) -> Tuple[str, List[float]]:
        """Collect meter readings while the input has signal. Returns (outcome, dB readings)."""
        readings: List[float] = []
        active = [0.0]
        last = [time.time()]
        min_db = self.cfg.min_dbfs

        def poll(prompt):
            now = time.time()
            lvl = self.mx.strip_level(inp.ch)
            d = lin_to_db(lvl) if lvl is not None else SILENCE_DB
            dt, last[0] = now - last[0], now
            if d > min_db:
                active[0] += dt
                readings.append(d)
            with self._lock:
                prompt["level_db"] = round(d, 1)
                prompt["progress"] = min(100, round(100 * active[0] / seconds))
            return "done" if active[0] >= seconds else None

        wait = self.cfg.listen_seconds if first else 5.0
        ans = self._ask("signal", text, ["Skip (not used today)"] if first else [],
                        timeout=wait + 2 * seconds, poll=poll, ch=inp.ch, label=inp.label)
        if ans == "done":
            return "ok", readings
        if ans is not None:
            return "skip", readings
        return ("ok" if active[0] >= min(2.0, seconds / 2) else "none"), readings

    def _gain_one(self, inp: InputDef, kg_ch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        gs = self.cfg.gain
        self._set(step=f"Setting gain: {inp.label}")
        if not inp.autogain:
            self._result(inp, inp.label, "skip", "Auto gain is off for this input in config.toml")
            return None
        target = inp.gain_target if inp.gain_target is not None else gs.target_dbfs

        outcome, readings = self._listen(inp, inp.gain_prompt_text, gs.listen_seconds, first=True)
        if outcome == "skip":
            self._result(inp, inp.label, "skip", "Skipped by volunteer")
            return None
        if outcome == "none":
            msg = f"Not enough signal to set the gain. {inp.fix_hint}"
            self._result(inp, inp.label, "fault" if inp.required else "warn", msg)
            (self._fault if inp.required else self._warn)(f"{inp.label}: {msg}")
            return None
        avg, peak = power_avg_db(readings), max(readings)
        want = round(min(target - avg, gs.peak_max_dbfs - peak))
        level = f"average {avg:.0f} dBFS, peaks {peak:.0f}"

        gain_addr = self.undo_snapshot.inputs.get(str(inp.ch), {}).get("gain")
        start_val = self.undo_snapshot.values.get(gain_addr) if gain_addr else None
        if gain_addr is None or start_val is None:
            if abs(target - avg) <= gs.tolerance_db and peak <= gs.peak_max_dbfs:
                self._result(inp, inp.label, "ok", f"Level good ({level}). No X32 preamp to trim.")
            else:
                msg = (f"Level {level}. This input has no X32 preamp the script can trim; "
                       f"turn the source {'up' if want > 0 else 'down'} about {abs(want)} dB.")
                self._result(inp, inp.label, "warn", msg)
                self._warn(f"{inp.label}: {msg}")
            return {"ch": inp.ch, "name": inp.name, "avg_dbfs": round(avg, 1), "peak_dbfs": round(peak, 1),
                    "gain_before": "", "gain_after": "", "known_good": "", "limited": ""}

        cur = headamp_gain_to_db(start_val)
        saved_val = kg_ch.get("gain") if isinstance(kg_ch.get("gain"), (int, float)) else start_val
        saved = headamp_gain_to_db(saved_val)
        row = {"ch": inp.ch, "name": inp.name, "avg_dbfs": round(avg, 1), "peak_dbfs": round(peak, 1),
               "gain_before": round(cur, 1), "gain_after": round(cur, 1), "known_good": round(saved, 1),
               "limited": ""}
        if abs(target - avg) <= gs.tolerance_db and peak <= gs.peak_max_dbfs:
            self._result(inp, inp.label, "ok", f"Gain already right at {cur:+.0f} dB ({level})")
            return row

        self.guard.allow_gain(gain_addr, saved_val, gs.max_change_db)
        wanted_db = cur + want
        new = self.guard.headroom(gain_addr, wanted_db)
        new = max(-12.0, min(60.0, new))
        limited = abs(new - wanted_db) > 0.25
        self._step_gain(gain_addr, cur, new)
        row.update(gain_after=round(new, 1), limited="yes" if limited else "")

        # Listen again to confirm where it landed.
        _, again = self._listen(inp, "Keep going...", gs.verify_seconds, first=False)
        after = f"now average {power_avg_db(again):.0f} dBFS, peaks {max(again):.0f}" if again else "not re-checked"
        detail = f"Gain {cur:+.0f} → {new:+.0f} dB ({after}; saved value {saved:+.0f} dB)"
        if limited:
            detail += (f". Wanted {wanted_db:+.0f} dB but the limit is {gs.max_change_db:g} dB from the saved value. "
                       f"{inp.fix_hint}")
            self._warn(f"{inp.label}: needed more change than allowed. {inp.fix_hint}")
        self._result(inp, inp.label, "warn" if limited else "ok", detail,
                     gain_before=round(cur, 1), gain_after=round(new, 1))
        return row

    def _step_gain(self, addr: str, cur: float, new: float) -> None:
        """Move gain in 1 dB steps (last step lands exactly on `new`)."""
        n = int(math.ceil(abs(new - cur)))
        if n == 0:
            return
        step = (new - cur) / n
        for i in range(1, n + 1):
            self._check_abort()
            self.guard.set(addr, db_to_headamp_gain(cur + step * i))
            time.sleep(STEP_PAUSE_S)
        time.sleep(SETTLE_S)
