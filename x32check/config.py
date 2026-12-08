"""Load and validate config.toml."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

KINDS = ("wired", "wireless", "playback", "line")

DEFAULT_PROMPTS = {
    "wired": "Speak or sing into {name} for a few seconds.",
    "wireless": "Turn on {name}, check it is unmuted, and speak into it.",
    "playback": "Press play on {name} (any song or video).",
    "line": "Play something on {name}.",
}

FIX_HINTS = {
    "wired": "Check the cable at the stage box and the mic's on switch.",
    "wireless": "Check the pack is on, unmuted, and the receiver shows signal. Try fresh batteries.",
    "playback": "Check the playback computer's volume and that its cable is plugged into the board.",
    "line": "Check the instrument's volume and its cable/DI box.",
}


class ConfigError(Exception):
    pass


@dataclass
class InputDef:
    ch: int
    name: str
    kind: str = "wired"
    prompt: Optional[str] = None
    phantom: Optional[bool] = None
    required: bool = True

    @property
    def strip(self) -> str:
        """OSC path prefix for this strip: /ch/01 .. /ch/32, /auxin/01 .. /auxin/08."""
        if self.ch <= 32:
            return f"/ch/{self.ch:02d}"
        return f"/auxin/{self.ch - 32:02d}"

    @property
    def label(self) -> str:
        if self.ch <= 32:
            return f"Ch {self.ch} {self.name}"
        return f"Aux {self.ch - 32} {self.name}"

    @property
    def prompt_text(self) -> str:
        if self.prompt is not None:
            return self.prompt
        return DEFAULT_PROMPTS[self.kind].format(name=self.name)

    @property
    def fix_hint(self) -> str:
        return FIX_HINTS[self.kind]


@dataclass
class Config:
    ip: str
    port: int = 10023
    sunday_scene: Optional[int] = None
    stream_type: str = ""
    stream_number: int = 0
    listen_seconds: float = 20.0
    min_dbfs: float = -50.0
    hot_dbfs: float = -3.0
    gain_warn_db: float = 6.0
    web_port: int = 8032
    confirm: List[str] = field(default_factory=list)
    inputs: List[InputDef] = field(default_factory=list)

    @property
    def stream_path(self) -> Optional[str]:
        """OSC prefix of the stream feed, or None if not configured."""
        if self.stream_type == "bus" and 1 <= self.stream_number <= 16:
            return f"/bus/{self.stream_number:02d}"
        if self.stream_type == "mtx" and 1 <= self.stream_number <= 6:
            return f"/mtx/{self.stream_number:02d}"
        return None


def load(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"{path} not found. Copy config.example.toml to config.toml and edit it.")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    return from_dict(raw)


def from_dict(raw: dict) -> Config:
    m = raw.get("mixer", {})
    if "ip" not in m:
        raise ConfigError("[mixer] ip is missing")
    s = raw.get("stream", {})
    c = raw.get("checks", {})
    cfg = Config(
        ip=str(m["ip"]),
        port=int(m.get("port", 10023)),
        sunday_scene=m.get("sunday_scene"),
        stream_type=str(s.get("type", "")).lower(),
        stream_number=int(s.get("number", 0)),
        listen_seconds=float(c.get("listen_seconds", 20)),
        min_dbfs=float(c.get("min_dbfs", -50)),
        hot_dbfs=float(c.get("hot_dbfs", -3)),
        gain_warn_db=float(c.get("gain_warn_db", 6)),
        web_port=int(c.get("web_port", 8032)),
        confirm=[str(q) for q in c.get("confirm", [])],
    )
    if cfg.stream_type not in ("", "bus", "mtx"):
        raise ConfigError('[stream] type must be "bus", "mtx" or ""')
    if cfg.stream_type and cfg.stream_path is None:
        raise ConfigError("[stream] number is out of range for that type")
    if cfg.sunday_scene is not None and not (0 <= int(cfg.sunday_scene) <= 99):
        raise ConfigError("[mixer] sunday_scene must be 0-99")
    seen = set()
    for i, d in enumerate(raw.get("input", []), 1):
        try:
            inp = InputDef(
                ch=int(d["ch"]), name=str(d["name"]), kind=str(d.get("kind", "wired")).lower(),
                prompt=d.get("prompt"), phantom=d.get("phantom"),
                required=bool(d.get("required", True)),
            )
        except KeyError as e:
            raise ConfigError(f"input #{i} is missing {e}") from e
        if not 1 <= inp.ch <= 40:
            raise ConfigError(f"input #{i} ({inp.name}): ch must be 1-40")
        if inp.kind not in KINDS:
            raise ConfigError(f"input #{i} ({inp.name}): kind must be one of {', '.join(KINDS)}")
        if inp.ch in seen:
            raise ConfigError(f"input #{i} ({inp.name}): channel {inp.ch} is listed twice")
        seen.add(inp.ch)
        cfg.inputs.append(inp)
    return cfg
