"""Read, save and restore the parameters the script may touch.

A snapshot is a flat {osc_address: value} dict plus some metadata, saved as
JSON. Restore writes back only values that differ from the board's current
state, then re-reads them to confirm.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config, InputDef
from .mixer import X32, MixerTimeout

log = logging.getLogger("x32check.snapshot")


def headamp_index(mx: X32, inp: InputDef) -> Optional[int]:
    """Which preamp feeds this channel (0-127), or None (aux in, digital source...)."""
    if inp.ch > 32:
        return None
    try:
        idx = mx.get(f"/-ha/{inp.ch - 1:02d}/index")
    except MixerTimeout:
        return None
    if isinstance(idx, int) and 0 <= idx <= 127:
        return idx
    return None


def input_paths(mx: X32, inp: InputDef) -> Dict[str, str]:
    """Logical name -> OSC address for one input."""
    p = {
        "name": f"{inp.strip}/config/name",
        "source": f"{inp.strip}/config/source",
        "on": f"{inp.strip}/mix/on",
        "fader": f"{inp.strip}/mix/fader",
    }
    ha = headamp_index(mx, inp)
    if ha is not None:
        p["gain"] = f"/headamp/{ha:03d}/gain"
        p["phantom"] = f"/headamp/{ha:03d}/phantom"
    return p


def output_paths(cfg: Config) -> Dict[str, str]:
    p = {"main_on": "/main/st/mix/on", "main_fader": "/main/st/mix/fader"}
    if cfg.stream_path:
        p["stream_on"] = f"{cfg.stream_path}/mix/on"
        p["stream_fader"] = f"{cfg.stream_path}/mix/fader"
    return p


@dataclass
class Snapshot:
    taken_at: str
    board: Dict[str, Any] = field(default_factory=dict)
    values: Dict[str, Any] = field(default_factory=dict)
    inputs: Dict[str, Dict[str, str]] = field(default_factory=dict)  # str(ch) -> {logical: address}
    outputs: Dict[str, str] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)

    def input_value(self, ch: int, key: str) -> Any:
        addr = self.inputs.get(str(ch), {}).get(key)
        return self.values.get(addr) if addr else None

    def save(self, folder: str | Path, label: str = "snapshot") -> Path:
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d_%H%M%S")
        path = folder / f"{stamp}_{label}.json"
        path.write_text(json.dumps(self.__dict__, indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: str | Path) -> "Snapshot":
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))


def take(mx: X32, cfg: Config, board_info: Optional[dict] = None,
         extra: Optional[List[str]] = None) -> Snapshot:
    """Read every setting a job may touch. `extra` adds more addresses (Phase 2
    uses it for the test channel and its sends)."""
    snap = Snapshot(taken_at=time.strftime("%Y-%m-%d %H:%M:%S"), board=dict(board_info or {}))
    snap.board.pop("raw", None)
    for inp in cfg.inputs:
        snap.inputs[str(inp.ch)] = input_paths(mx, inp)
    snap.outputs = output_paths(cfg)
    addresses = [a for d in snap.inputs.values() for a in d.values()] + list(snap.outputs.values())
    addresses += [a for a in (extra or []) if a not in addresses]
    for addr in addresses:
        try:
            snap.values[addr] = mx.get(addr)
        except MixerTimeout:
            snap.missing.append(addr)
            log.warning("could not read %s", addr)
    return snap


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) < 0.002
    return a == b


# Order matters: restore everything else first, mains and stream last, so the
# room and stream don't hear the board while it is being put back.
def _restore_order(addr: str) -> int:
    if addr.startswith("/main/") or addr.startswith("/bus/") or addr.startswith("/mtx/"):
        return 1
    return 0


def restore(mx: X32, snap: Snapshot, only: Optional[List[str]] = None) -> Dict[str, List[str]]:
    """Put the board back to the snapshot. Returns {'changed': [...], 'failed': [...]}."""
    changed, failed = [], []
    items = [(a, v) for a, v in snap.values.items() if v is not None and (only is None or a in only)]
    items.sort(key=lambda kv: _restore_order(kv[0]))
    for addr, want in items:
        try:
            now = mx.get(addr)
        except MixerTimeout:
            failed.append(addr)
            continue
        if _same(now, want):
            continue
        mx.set(addr, want)
        changed.append(addr)
    time.sleep(0.2)
    for addr in changed:
        try:
            if not _same(mx.get(addr), snap.values[addr]):
                failed.append(addr)
        except MixerTimeout:
            failed.append(addr)
    return {"changed": changed, "failed": failed}


# --- known-good reference -----------------------------------------------------

def known_good_from(snap: Snapshot) -> Dict[str, Any]:
    """The parts of a snapshot that the patch check compares against."""
    channels = {}
    for ch in snap.inputs:
        channels[ch] = {
            "name": snap.input_value(int(ch), "name"),
            "source": snap.input_value(int(ch), "source"),
            "phantom": snap.input_value(int(ch), "phantom"),
            "gain": snap.input_value(int(ch), "gain"),
        }
    return {"saved_at": snap.taken_at, "board": snap.board, "channels": channels}
