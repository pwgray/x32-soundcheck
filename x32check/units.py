"""Conversions between X32 OSC float values and dB, for display only.

Undo always writes back the raw float the board gave us, so these never
affect what gets restored.
"""
import math

SILENCE_DB = -90.0


def lin_to_db(v: float) -> float:
    if v <= 0.0000316:  # about -90 dBFS
        return SILENCE_DB
    return 20.0 * math.log10(v)


def fader_to_db(f: float) -> float:
    """X32 fader float (0..1) to dB, per the unofficial OSC protocol doc."""
    if f >= 0.5:
        return f * 40.0 - 30.0
    if f >= 0.25:
        return f * 80.0 - 50.0
    if f >= 0.0625:
        return f * 160.0 - 70.0
    if f > 0.0:
        return f * 480.0 - 90.0
    return float("-inf")


def headamp_gain_to_db(g: float) -> float:
    """Preamp gain float (0..1) maps linearly to -12..+60 dB."""
    return -12.0 + 72.0 * g


def db_to_headamp_gain(db: float) -> float:
    return max(0.0, min(1.0, (db + 12.0) / 72.0))


def db_to_fader(db: float) -> float:
    """Inverse of fader_to_db: dB (-inf..+10) to X32 fader float (0..1)."""
    if db >= 10.0:
        return 1.0
    if db >= -10.0:
        return (db + 30.0) / 40.0
    if db >= -30.0:
        return (db + 50.0) / 80.0
    if db >= -60.0:
        return (db + 70.0) / 160.0
    if db > -90.0:
        return (db + 90.0) / 480.0
    return 0.0
