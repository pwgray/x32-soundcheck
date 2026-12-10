"""Audio measurement maths, standard library only.

* A-weighted level (for room SPL from the measurement mic)
* ITU-R BS.1770-4 loudness (LUFS, K-weighting + gating) and true peak (dBTP)
* Test signals: pink noise and a speech-like signal
* WAV read/write

Signals are plain Python lists of floats, 1.0 = digital full scale.
Speed: pure Python handles a few seconds at 48 kHz in about a second, which is
all a Sunday check needs.
"""
from __future__ import annotations

import math
import random
import struct
import wave
from pathlib import Path
from typing import List, Sequence, Tuple

Biquad = Tuple[Tuple[float, float, float], Tuple[float, float, float]]  # (b, a), a[0] == 1

SILENCE = -120.0


def db(x: float) -> float:
    return 20.0 * math.log10(x) if x > 1e-12 else SILENCE


def power_db(ms: float) -> float:
    return 10.0 * math.log10(ms) if ms > 1e-24 else SILENCE


# --- filters -------------------------------------------------------------------

def biquad(x: Sequence[float], f: Biquad) -> List[float]:
    (b0, b1, b2), (_, a1, a2) = f
    y: List[float] = [0.0] * len(x)
    x1 = x2 = y1 = y2 = 0.0
    for i, xi in enumerate(x):
        yi = b0 * xi + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1, y2, y1 = x1, xi, y1, yi
        y[i] = yi
    return y


def cascade(x: Sequence[float], filters: Sequence[Biquad]) -> List[float]:
    y = list(x)
    for f in filters:
        y = biquad(y, f)
    return y


def response_db(filters: Sequence[Biquad], freq: float, rate: int) -> float:
    """Magnitude response of a biquad cascade at one frequency, in dB."""
    w = 2 * math.pi * freq / rate
    z1 = complex(math.cos(-w), math.sin(-w))
    z2 = z1 * z1
    h = complex(1, 0)
    for (b0, b1, b2), (a0, a1, a2) in filters:
        h *= (b0 + b1 * z1 + b2 * z2) / (a0 + a1 * z1 + a2 * z2)
    return db(abs(h))


def _bilinear(B: Sequence[float], A: Sequence[float], rate: int) -> Biquad:
    """Analog (B2 s^2 + B1 s + B0)/(A2 s^2 + A1 s + A0) to a digital biquad."""
    c = 2.0 * rate
    B2, B1, B0 = B
    A2, A1, A0 = A
    b = (B2 * c * c + B1 * c + B0, 2 * B0 - 2 * B2 * c * c, B2 * c * c - B1 * c + B0)
    a = (A2 * c * c + A1 * c + A0, 2 * A0 - 2 * A2 * c * c, A2 * c * c - A1 * c + A0)
    return (b[0] / a[0], b[1] / a[0], b[2] / a[0]), (1.0, a[1] / a[0], a[2] / a[0])


def a_weighting(rate: int) -> List[Biquad]:
    """IEC 61672 A-weighting as three biquads, normalised to 0 dB at 1 kHz."""
    # Pre-warp the pole frequencies so the bilinear transform puts them in the right place
    # (only possible below Nyquist; at low test sample rates the top pole is left as is).
    w1, w2, w3, w4 = (2 * rate * math.tan(math.pi * f / rate) if f < 0.4 * rate else 2 * math.pi * f
                      for f in (20.598997, 107.65265, 737.86223, 12194.217))
    filters = [
        _bilinear((1, 0, 0), (1, 2 * w4, w4 * w4), rate),          # s^2 / (s + w4)^2
        _bilinear((1, 0, 0), (1, 2 * w1, w1 * w1), rate),          # s^2 / (s + w1)^2
        _bilinear((0, 0, 1), (1, w2 + w3, w2 * w3), rate),         # 1 / ((s + w2)(s + w3))
    ]
    g = 10 ** (-response_db(filters, 1000.0, rate) / 20)
    (b0, b1, b2), a = filters[0]
    filters[0] = ((b0 * g, b1 * g, b2 * g), a)
    return filters


def k_weighting(rate: int) -> List[Biquad]:
    """BS.1770 K-weighting (shelf + high-pass), for any sample rate (libebur128 method)."""
    f0, G, Q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    K = math.tan(math.pi * f0 / rate)
    Vh = 10 ** (G / 20)
    Vb = Vh ** 0.4996667741545416
    a0 = 1 + K / Q + K * K
    shelf = ((Vh + Vb * K / Q + K * K) / a0, 2 * (K * K - Vh) / a0, (Vh - Vb * K / Q + K * K) / a0), \
            (1.0, 2 * (K * K - 1) / a0, (1 - K / Q + K * K) / a0)
    f0, Q = 38.13547087602444, 0.5003270373238773
    K = math.tan(math.pi * f0 / rate)
    a0 = 1 + K / Q + K * K
    hp = (1.0, -2.0, 1.0), (1.0, 2 * (K * K - 1) / a0, (1 - K / Q + K * K) / a0)
    return [shelf, hp]


def butter2(kind: str, freq: float, rate: int) -> Biquad:
    """2nd-order Butterworth low- or high-pass (RBJ cookbook)."""
    w = 2 * math.pi * freq / rate
    alpha = math.sin(w) / (2 * math.sqrt(0.5))
    cw = math.cos(w)
    a0 = 1 + alpha
    if kind == "low":
        b = ((1 - cw) / 2, 1 - cw, (1 - cw) / 2)
    else:
        b = ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2)
    return (b[0] / a0, b[1] / a0, b[2] / a0), (1.0, -2 * cw / a0, (1 - alpha) / a0)


# --- levels --------------------------------------------------------------------

def mean_square(x: Sequence[float]) -> float:
    return sum(v * v for v in x) / len(x) if x else 0.0


def rms_dbfs(x: Sequence[float]) -> float:
    """RMS level where a full-scale sine reads 0 dBFS (AES17 convention)."""
    return power_db(mean_square(x)) + 3.0103


def a_weighted_dbfs(x: Sequence[float], rate: int, settle: float = 0.1) -> float:
    """A-weighted RMS level of a signal in dBFS (full-scale sine = 0).

    The first `settle` seconds are dropped so the filter's start-up doesn't count.
    Add the mic calibration offset to get dBA SPL.
    """
    y = cascade(x, a_weighting(rate))
    skip = min(int(settle * rate), len(y) // 4)
    return rms_dbfs(y[skip:])


def integrated_loudness(channels: Sequence[Sequence[float]], rate: int) -> float:
    """BS.1770-4 integrated loudness in LUFS (gated). Channels weighted 1.0 (L, R or mono)."""
    filt = k_weighting(rate)
    kw = [cascade(c, filt) for c in channels]
    n = len(kw[0]) if kw else 0
    block, step = int(0.4 * rate), int(0.1 * rate)
    if n < block:
        return SILENCE
    # Cumulative sums of squares per channel for fast block energies.
    cums = []
    for c in kw:
        acc, cum = 0.0, [0.0]
        for v in c:
            acc += v * v
            cum.append(acc)
        cums.append(cum)
    energies = []
    for start in range(0, n - block + 1, step):
        e = sum((cum[start + block] - cum[start]) / block for cum in cums)
        energies.append(e)
    to_lufs = lambda e: -0.691 + 10 * math.log10(e) if e > 0 else SILENCE  # noqa: E731
    abs_gated = [e for e in energies if to_lufs(e) > -70.0]
    if not abs_gated:
        return SILENCE
    rel = to_lufs(sum(abs_gated) / len(abs_gated)) - 10.0
    gated = [e for e in abs_gated if to_lufs(e) > rel]
    return to_lufs(sum(gated) / len(gated)) if gated else SILENCE


def _tp_kernel(taps_per_phase: int = 12, factor: int = 4) -> List[List[float]]:
    """Polyphase windowed-sinc interpolation kernel for 4x oversampling."""
    n = taps_per_phase * factor
    centre = (n - 1) / 2
    h = []
    for i in range(n):
        t = (i - centre) / factor
        s = 1.0 if t == 0 else math.sin(math.pi * t) / (math.pi * t)
        w = 0.5 - 0.5 * math.cos(2 * math.pi * (i + 0.5) / n)  # Hann
        h.append(s * w)
    phases = [h[p::factor] for p in range(factor)]
    # Each phase should pass DC at unity.
    return [[v / sum(ph) for v in ph] for ph in phases]


_TP_KERNEL = _tp_kernel()


def true_peak_dbtp(channels: Sequence[Sequence[float]]) -> float:
    """Approximate BS.1770 true peak (4x oversampled), in dBTP.

    Only the neighbourhoods of loud samples are oversampled: an inter-sample
    peak can't be much more than 3 dB above the samples around it (6 dB margin used).
    """
    best = 0.0
    taps = len(_TP_KERNEL[0])
    half = taps // 2
    for x in channels:
        if not x:
            continue
        sp = max(abs(v) for v in x)
        best = max(best, sp)
        if sp == 0:
            continue
        thresh = sp / 2.0
        n = len(x)
        for i, v in enumerate(x):
            if abs(v) < thresh:
                continue
            for ph in _TP_KERNEL:
                acc = 0.0
                for k, hk in enumerate(ph):
                    j = i + half - k
                    if 0 <= j < n:
                        acc += hk * x[j]
                if abs(acc) > best:
                    best = abs(acc)
    return db(best)


# --- test signals ---------------------------------------------------------------

def scale_to_rms(x: List[float], target_dbfs: float) -> List[float]:
    """Scale so rms_dbfs(x) == target_dbfs."""
    now = rms_dbfs(x)
    g = 10 ** ((target_dbfs - now) / 20)
    return [v * g for v in x]


def pink_noise(seconds: float, rate: int, rms_dbfs_target: float = -20.0, seed: int | None = None) -> List[float]:
    """Pink noise (Paul Kellet's filter) at an RMS level in dBFS."""
    rng = random.Random(seed)
    n = int(seconds * rate)
    b0 = b1 = b2 = b3 = b4 = b5 = b6 = 0.0
    out = [0.0] * n
    for i in range(n):
        w = rng.gauss(0.0, 1.0)
        b0 = 0.99886 * b0 + w * 0.0555179
        b1 = 0.99332 * b1 + w * 0.0750759
        b2 = 0.96900 * b2 + w * 0.1538520
        b3 = 0.86650 * b3 + w * 0.3104856
        b4 = 0.55000 * b4 + w * 0.5329522
        b5 = -0.7616 * b5 - w * 0.0168980
        out[i] = b0 + b1 + b2 + b3 + b4 + b5 + b6 + w * 0.5362
        b6 = w * 0.115926
    out = cascade(out, [butter2("high", 20.0, rate)])
    return scale_to_rms(out, rms_dbfs_target)


def speech_like(seconds: float, rate: int, rms_dbfs_target: float = -18.0, seed: int | None = None) -> List[float]:
    """Speech-shaped noise with syllable-rate bursts and pauses.

    A stand-in when Paul hasn't supplied a recorded speech clip. A real clip
    of the pastor's voice is better: set [loudness] speech_clip.
    """
    x = pink_noise(seconds, rate, -20.0, seed)
    x = cascade(x, [butter2("high", 150.0, rate), butter2("low", 4000.0, rate)])
    out = []
    phrase_len = int(rate * 2.5)
    for i, v in enumerate(x):
        t = i / rate
        syll = abs(math.sin(math.pi * 4.0 * t)) ** 1.5           # ~4 syllables per second
        pause = 0.08 if (i % phrase_len) > phrase_len * 0.8 else 1.0  # breath between phrases
        out.append(v * syll * pause)
    return scale_to_rms(out, rms_dbfs_target)


# --- WAV ----------------------------------------------------------------------

def write_wav(path: str | Path, x: Sequence[float], rate: int) -> None:
    """Mono 16-bit WAV."""
    frames = struct.pack(f"<{len(x)}h", *(max(-32767, min(32767, int(round(v * 32767)))) for v in x))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)


def read_wav(path: str | Path, rate: int | None = None) -> Tuple[List[float], int]:
    """Read a PCM WAV (16/24/32-bit), mixed to mono, optionally resampled (linear)."""
    with wave.open(str(path), "rb") as w:
        nch, width, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width == 2:
        vals = [v / 32768.0 for v in struct.unpack(f"<{len(raw) // 2}h", raw)]
    elif width == 3:
        vals = []
        for i in range(0, len(raw), 3):
            v = int.from_bytes(raw[i:i + 3], "little", signed=True)
            vals.append(v / 8388608.0)
    elif width == 4:
        vals = [v / 2147483648.0 for v in struct.unpack(f"<{len(raw) // 4}i", raw)]
    else:
        raise ValueError(f"{path}: unsupported WAV sample width {width}")
    mono = [sum(vals[i:i + nch]) / nch for i in range(0, len(vals), nch)]
    if rate and rate != sr:
        mono = resample_linear(mono, sr, rate)
        sr = rate
    return mono, sr


def resample_linear(x: Sequence[float], src: int, dst: int) -> List[float]:
    if not x:
        return []
    n = int(len(x) * dst / src)
    out = []
    for i in range(n):
        pos = i * src / dst
        j = int(pos)
        f = pos - j
        a = x[j]
        b = x[j + 1] if j + 1 < len(x) else a
        out.append(a + (b - a) * f)
    return out
