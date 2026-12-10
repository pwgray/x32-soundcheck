"""Hard limits for Phase 2 writes.

Every value auto gain and the loudness check write to the board goes through
GuardedWriter.set(). An address can only be written after it has been
registered with its baseline and kind, and a value outside the limit raises
LimitExceeded instead of reaching the board:

* preamp gain: at most GAIN_HARD_MAX_DB (10 dB) from the saved value
* main / stream bus fader: at most BUS_HARD_MAX_DB (3 dB) from where the run found it
* "temporary" settings (mutes, the test channel) may take any value, because
  the job puts them back at the end and Undo covers them too

config.toml can tighten these limits but not loosen them.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Dict

from .config import BUS_HARD_MAX_DB, GAIN_HARD_MAX_DB
from .mixer import X32
from .units import fader_to_db, headamp_gain_to_db

log = logging.getLogger("x32check.limits")

# The board stores values at a fixed resolution, so allow a hair over the limit.
_SLACK_DB = 0.15


class LimitExceeded(Exception):
    pass


@dataclass
class _Rule:
    kind: str          # "gain", "fader" or "temp"
    baseline_db: float
    max_db: float


class GuardedWriter:
    def __init__(self, mx: X32):
        self.mx = mx
        self.rules: Dict[str, _Rule] = {}

    def allow_gain(self, address: str, saved_value: float, max_db: float = GAIN_HARD_MAX_DB) -> None:
        self.rules[address] = _Rule("gain", headamp_gain_to_db(saved_value), min(max_db, GAIN_HARD_MAX_DB))

    def allow_fader(self, address: str, start_value: float, max_db: float = BUS_HARD_MAX_DB) -> None:
        base = fader_to_db(start_value)
        if not math.isfinite(base):
            raise LimitExceeded(f"{address} is at -inf; the script won't move a fader that is all the way down")
        self.rules[address] = _Rule("fader", base, min(max_db, BUS_HARD_MAX_DB))

    def allow_temp(self, address: str) -> None:
        self.rules[address] = _Rule("temp", 0.0, 0.0)

    def headroom(self, address: str, want_db: float) -> float:
        """Clamp a wanted dB value for a gain/fader address to its allowed range."""
        r = self.rules[address]
        lo, hi = r.baseline_db - r.max_db, r.baseline_db + r.max_db
        return max(lo, min(hi, want_db))

    def set(self, address: str, value: Any) -> None:
        r = self.rules.get(address)
        if r is None:
            raise LimitExceeded(f"{address} is not on the list of things this job may change")
        if r.kind in ("gain", "fader"):
            new_db = headamp_gain_to_db(value) if r.kind == "gain" else fader_to_db(value)
            if not math.isfinite(new_db) or abs(new_db - r.baseline_db) > r.max_db + _SLACK_DB:
                raise LimitExceeded(
                    f"{address}: {new_db:+.1f} dB is more than {r.max_db:g} dB from {r.baseline_db:+.1f} dB")
        self.mx.set(address, value)
