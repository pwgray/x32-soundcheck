"""Minimal OSC 1.0 encoder/decoder (standard library only).

The X32 speaks plain OSC over UDP port 10023. We only need the types the
board uses: int32 (i), float32 (f), string (s) and blob (b).
"""
from __future__ import annotations

import struct
from typing import Any, List, Tuple


def _pad(b: bytes) -> bytes:
    return b + b"\x00" * ((4 - len(b) % 4) % 4)


def _osc_string(s: str) -> bytes:
    return _pad(s.encode("utf-8") + b"\x00")


def encode(address: str, *args: Any) -> bytes:
    tags = ","
    payload = b""
    for a in args:
        if isinstance(a, bool):
            a = int(a)
        if isinstance(a, int):
            tags += "i"
            payload += struct.pack(">i", a)
        elif isinstance(a, float):
            tags += "f"
            payload += struct.pack(">f", a)
        elif isinstance(a, str):
            tags += "s"
            payload += _osc_string(a)
        elif isinstance(a, (bytes, bytearray)):
            tags += "b"
            payload += struct.pack(">i", len(a)) + _pad(bytes(a))
        else:
            raise TypeError(f"unsupported OSC argument type: {type(a)!r}")
    return _osc_string(address) + _osc_string(tags) + payload


def _read_string(data: bytes, pos: int) -> Tuple[str, int]:
    end = data.index(b"\x00", pos)
    s = data[pos:end].decode("utf-8", errors="replace")
    pos = end + 1
    pos += (4 - pos % 4) % 4
    return s, pos


def decode(data: bytes) -> Tuple[str, List[Any]]:
    address, pos = _read_string(data, 0)
    if pos >= len(data):
        return address, []
    tags, pos = _read_string(data, pos)
    args: List[Any] = []
    for t in tags[1:]:
        if t == "i":
            args.append(struct.unpack(">i", data[pos:pos + 4])[0]); pos += 4
        elif t == "f":
            args.append(struct.unpack(">f", data[pos:pos + 4])[0]); pos += 4
        elif t == "s":
            s, pos = _read_string(data, pos); args.append(s)
        elif t == "b":
            n = struct.unpack(">i", data[pos:pos + 4])[0]; pos += 4
            args.append(data[pos:pos + n]); pos += n + (4 - n % 4) % 4
        else:
            raise ValueError(f"unsupported OSC type tag {t!r}")
    return address, args


# --- X32 meter blobs ---------------------------------------------------------
# The blob inside a /meters/N reply is: little-endian int32 count, then that
# many little-endian float32 values (linear, 1.0 = 0 dBFS).

def meter_blob(values: List[float]) -> bytes:
    return struct.pack("<i", len(values)) + struct.pack(f"<{len(values)}f", *values)


def parse_meter_blob(blob: bytes) -> List[float]:
    if len(blob) < 4:
        return []
    n = struct.unpack("<i", blob[:4])[0]
    n = max(0, min(n, (len(blob) - 4) // 4))
    return list(struct.unpack(f"<{n}f", blob[4:4 + 4 * n]))
