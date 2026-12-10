"""Phase 1 setup check: snapshot, mute outputs, signal check with prompts,
phantom/patch compare against known-good, volunteer confirmations, result.

The check runs in a background thread. The web page reads `state` and sends
answers back through `answer()`.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import snapshot as snapmod
from .config import Config, InputDef
from .mixer import X32, MixerTimeout
from .units import SILENCE_DB, headamp_gain_to_db, lin_to_db

log = logging.getLogger("x32check.checks")

SIGNAL_HOLD_S = 0.5      # signal must be above threshold this long to pass
NO_PROMPT_LISTEN_S = 5.0  # inputs without a prompt get this long


class Aborted(Exception):
    pass


class SetupCheck:
    REPORT_NAME = "check"

    def __init__(self, mx: X32, cfg: Config, data_dir: str | Path = ".", board_info: Optional[dict] = None):
        self.mx = mx
        self.cfg = cfg
        self.data = Path(data_dir)
        self.board_info = board_info or {}
        self._lock = threading.Lock()
        self._answer: Optional[str] = None
        self._answer_ev = threading.Event()
        self._abort = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.undo_snapshot: Optional[snapmod.Snapshot] = None
        self.ready_outputs: Dict[str, Any] = {}
        self.state: Dict[str, Any] = self._fresh_state("idle")
        self._prompt_seq = 0

    # -- state helpers -----------------------------------------------------------
    def _fresh_state(self, status: str) -> Dict[str, Any]:
        return {"status": status, "step": "", "prompt": None, "results": [], "faults": [],
                "warnings": [], "board": {k: v for k, v in self.board_info.items() if k != "raw"},
                "started_at": None, "finished_at": None, "report": None, "undo_available": False,
                "messages": []}

    def _set(self, **kw) -> None:
        with self._lock:
            self.state.update(kw)

    def _note(self, msg: str) -> None:
        log.info(msg)
        with self._lock:
            self.state["messages"].append(time.strftime("%H:%M:%S ") + msg)

    def _fault(self, text: str) -> None:
        with self._lock:
            self.state["faults"].append(text)

    def _warn(self, text: str) -> None:
        with self._lock:
            self.state["warnings"].append(text)

    def snapshot_state(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.state, default=str))

    # -- control from the web page -----------------------------------------------
    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return False
        self._abort.clear()
        self.state = self._fresh_state("running")
        self.state["undo_available"] = self.undo_snapshot is not None
        self._thread = threading.Thread(target=self._run_safe, name="setup-check", daemon=True)
        self._thread.start()
        return True

    def answer(self, prompt_id: int, value: str) -> bool:
        with self._lock:
            p = self.state.get("prompt")
            if not p or p["id"] != prompt_id:
                return False
        self._answer = value
        self._answer_ev.set()
        return True

    def abort(self) -> None:
        self._abort.set()
        self._answer_ev.set()

    def wait(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def undo(self) -> Dict[str, List[str]]:
        """Put back everything exactly as it was before the last check started."""
        if self.undo_snapshot is None:
            raise RuntimeError("nothing to undo yet")
        self.abort()
        self.wait(5)
        res = snapmod.restore(self.mx, self.undo_snapshot)
        self._note(f"Undo: put back {len(res['changed'])} settings"
                   + (f", {len(res['failed'])} could not be confirmed" if res["failed"] else ""))
        self._set(status="undone", prompt=None)
        return res

    def panic(self) -> str:
        """Stop automation; reload the Sunday scene if one is configured."""
        self.abort()
        self.wait(5)
        if self.cfg.sunday_scene is not None:
            self.mx.load_scene(int(self.cfg.sunday_scene))
            msg = f"Stopped. Reloaded Sunday scene {self.cfg.sunday_scene}."
        elif self.ready_outputs:
            snapmod.restore(self.mx, snapmod.Snapshot(taken_at="", values=self.ready_outputs))
            msg = "Stopped. No Sunday scene is set, so mains and stream were put back as they were."
        else:
            msg = "Stopped. Nothing was changed."
        self._note(msg)
        self._set(status="stopped", prompt=None)
        return msg

    # -- prompts -------------------------------------------------------------------
    def _ask(self, kind: str, text: str, options: List[str], timeout: Optional[float] = None,
             poll=None, **extra) -> Optional[str]:
        """Show a prompt and wait for an answer, a timeout, or poll() returning a value."""
        self._prompt_seq += 1
        self._answer = None
        self._answer_ev.clear()
        prompt = {"id": self._prompt_seq, "kind": kind, "text": text, "options": options, **extra}
        self._set(prompt=prompt, status="waiting")
        deadline = None if timeout is None else time.time() + timeout
        try:
            while True:
                if self._abort.is_set():
                    raise Aborted()
                if self._answer_ev.wait(0.05):
                    if self._abort.is_set():
                        raise Aborted()
                    return self._answer
                if poll is not None:
                    r = poll(prompt)
                    if r is not None:
                        return r
                if deadline is not None:
                    left = deadline - time.time()
                    with self._lock:
                        prompt["seconds_left"] = max(0, round(left))
                    if left <= 0:
                        return None
        finally:
            self._set(prompt=None, status="running")

    # -- the run -------------------------------------------------------------------
    def _run_safe(self) -> None:
        self._set(started_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        try:
            self._run()
            self._set(status="done")
        except Aborted:
            self._note("Check stopped before the end.")
            self._restore_outputs()
            if self.state["status"] not in ("stopped", "undone"):
                self._set(status="aborted")
        except MixerTimeout as e:
            self._fault(f"Lost contact with the X32 ({e}). Check the network cable to the board.")
            self._restore_outputs()
            self._set(status="done")
        except Exception as e:  # noqa: BLE001
            log.exception("check crashed")
            self._fault(f"The check program hit an error: {e}")
            self._restore_outputs()
            self._set(status="done")
        finally:
            self._set(finished_at=time.strftime("%Y-%m-%d %H:%M:%S"), prompt=None)
            self._write_report()

    def _check_abort(self) -> None:
        if self._abort.is_set():
            raise Aborted()

    def _run(self) -> None:
        cfg, mx = self.cfg, self.mx

        # 1. Snapshot so the whole run can be undone.
        self._set(step="Saving the board's current settings (for Undo)")
        self.undo_snapshot = snapmod.take(mx, cfg, self.board_info)
        path = self.undo_snapshot.save(self.data / "snapshots", "before-check")
        self._set(undo_available=True)
        self._note(f"Saved current settings to {path.name}")
        for addr in self.undo_snapshot.missing:
            self._warn(f"Could not read {addr} from the board (it will not be part of Undo).")
        self._check_abort()

        # 2. Load the Sunday scene (recall only, never save).
        if cfg.sunday_scene is not None:
            self._set(step=f"Loading Sunday scene {cfg.sunday_scene}")
            mx.load_scene(int(cfg.sunday_scene))
            time.sleep(1.5)
            self._note(f"Loaded scene {cfg.sunday_scene}")
        self._check_abort()

        # 3. Mute mains and stream. Remember their state to put back at the end.
        self._set(step="Muting mains and stream for the check")
        outs = snapmod.output_paths(cfg)
        self.ready_outputs = {}
        for key in ("main_on", "stream_on"):
            if key in outs:
                self.ready_outputs[outs[key]] = mx.get(outs[key])
                mx.set(outs[key], 0)
        if cfg.stream_path is None:
            self._warn("The stream output is not set in config.toml, so the stream was NOT muted "
                       "during this check.")
        self._note("Mains muted" + (" and stream muted" if cfg.stream_path else ""))

        # 4. Signal check, one input at a time.
        for inp in cfg.inputs:
            self._check_abort()
            self._signal_check(inp)

        # 5. Phantom and patch compare.
        self._check_abort()
        self._set(step="Comparing phantom power, names and patching to known-good")
        self._patch_check()

        # 6. Volunteer confirmations (e.g. batteries).
        for q in cfg.confirm:
            self._check_abort()
            self._set(step="A few questions")
            a = self._ask("confirm", q, ["Yes", "No"])
            ok = a == "Yes"
            self._result(None, q, "ok" if ok else "fault", "Confirmed" if ok else "Answered No")
            if not ok:
                self._fault(f"{q}: answered No.")

        # 7. Put mains/stream back the way the scene had them.
        self._set(step="Unmuting mains and stream")
        self._restore_outputs()
        self._set(step="Finished")

    def _restore_outputs(self) -> None:
        if not self.ready_outputs:
            return
        try:
            snapmod.restore(self.mx, snapmod.Snapshot(taken_at="", values=self.ready_outputs))
            self._note("Mains and stream put back to how the scene had them")
        except MixerTimeout:
            self._fault("Could not un-mute mains/stream. Check the MAIN and stream mutes on the board.")
        self.ready_outputs = {}

    def _result(self, inp: Optional[InputDef], label: str, status: str, detail: str, **extra) -> None:
        with self._lock:
            self.state["results"].append({"ch": inp.ch if inp else None, "label": label,
                                          "status": status, "detail": detail, **extra})

    def _signal_check(self, inp: InputDef) -> None:
        cfg = self.cfg
        self._set(step=f"Checking signal: {inp.label}")
        peak = [SILENCE_DB]
        above = [0.0]
        last = [time.time()]

        def poll(prompt):
            now = time.time()
            lvl = self.mx.strip_level(inp.ch)
            db = lin_to_db(lvl) if lvl is not None else SILENCE_DB
            peak[0] = max(peak[0], db)
            if db > cfg.min_dbfs:
                above[0] += now - last[0]
            last[0] = now
            with self._lock:
                prompt["level_db"] = round(db, 1)
            if above[0] >= SIGNAL_HOLD_S:
                time.sleep(1.0)  # let a hot source show its peak
                lvl = self.mx.strip_level(inp.ch)
                if lvl is not None:
                    peak[0] = max(peak[0], lin_to_db(lvl))
                return "signal"
            return None

        text = inp.prompt_text
        if text:
            ans = self._ask("signal", text, ["Skip (not used today)"], timeout=cfg.listen_seconds,
                            poll=poll, ch=inp.ch, label=inp.label)
        else:
            ans = self._ask("signal", f"Listening to {inp.label}...", ["Skip (not used today)"],
                            timeout=NO_PROMPT_LISTEN_S, poll=poll, ch=inp.ch, label=inp.label)
        if ans == "signal":
            detail = f"Signal OK (peak {peak[0]:.0f} dBFS)"
            status = "ok"
            if peak[0] > cfg.hot_dbfs:
                status = "warn"
                detail = f"Signal too hot (peak {peak[0]:.0f} dBFS). Turn the source or gain down."
                self._warn(f"{inp.label}: {detail}")
            self._result(inp, inp.label, status, detail, peak_db=round(peak[0], 1))
        elif ans is not None:  # skipped
            self._result(inp, inp.label, "skip", "Skipped by volunteer")
            self._warn(f"{inp.label}: skipped by volunteer.")
        else:
            if self.mx.meters() == []:
                msg = "No meter data from the board, so signal could not be checked."
            else:
                msg = f"No signal after {cfg.listen_seconds:.0f} s. {inp.fix_hint}"
            status = "fault" if inp.required else "warn"
            self._result(inp, inp.label, status, msg, peak_db=round(peak[0], 1))
            (self._fault if inp.required else self._warn)(f"{inp.label}: {msg}")

    def _patch_check(self) -> None:
        kg_path = self.data / "known_good.json"
        kg = None
        if kg_path.exists():
            kg = json.loads(kg_path.read_text(encoding="utf-8"))
        else:
            self._warn("No known-good file yet, so names and patching were not compared. "
                       "Paul: run 'save-known-good' once the board is set up right.")
        snap = self.undo_snapshot
        # Compare against the board as it is now (after the scene load).
        current = snapmod.take(self.mx, self.cfg) if self.cfg.sunday_scene is not None else snap
        problems = 0
        for inp in self.cfg.inputs:
            want = (kg or {}).get("channels", {}).get(str(inp.ch), {})
            have = {k: current.input_value(inp.ch, k) for k in ("name", "source", "phantom", "gain")}
            issues: List[str] = []
            want_phantom = inp.phantom if inp.phantom is not None else (
                bool(want["phantom"]) if want.get("phantom") is not None else None)
            if want_phantom is not None and have["phantom"] is not None and bool(have["phantom"]) != want_phantom:
                issues.append(f"48V phantom is {'ON' if have['phantom'] else 'OFF'}, should be "
                              f"{'ON' if want_phantom else 'OFF'}")
            if want.get("name") is not None and have["name"] != want["name"]:
                issues.append(f"name is '{have['name']}', known-good is '{want['name']}'")
            if want.get("source") is not None and have["source"] != want["source"]:
                issues.append(f"input source/patch changed ({have['source']} vs known-good {want['source']})")
            if want.get("gain") is not None and have["gain"] is not None:
                d = headamp_gain_to_db(have["gain"]) - headamp_gain_to_db(want["gain"])
                if abs(d) > self.cfg.gain_warn_db:
                    self._warn(f"{inp.label}: preamp gain is {d:+.0f} dB from known-good.")
            if issues:
                problems += 1
                text = "; ".join(issues)
                self._fault(f"{inp.label}: {text}.")
                self._result(inp, f"{inp.label} (patch)", "fault", text)
        if kg is not None and problems == 0:
            self._result(None, "Phantom, names and patching", "ok", "Match known-good")
        elif kg is None and any(i.phantom is not None for i in self.cfg.inputs) and problems == 0:
            self._result(None, "Phantom power", "ok", "Matches config")

    def _write_report(self) -> None:
        try:
            folder = self.data / "reports"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (time.strftime("%Y-%m-%d_%H%M%S") + f"_{self.REPORT_NAME}.json")
            st = self.snapshot_state()
            st["writes"] = [list(w) for w in self.mx.write_log]
            path.write_text(json.dumps(st, indent=2, default=str), encoding="utf-8")
            self._set(report=str(path))
        except OSError:
            log.exception("could not write report")
