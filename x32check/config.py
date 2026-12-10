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


GAIN_PROMPTS = {
    "wired": "Speak or sing into {name} as loud as you will during the service. Keep going until this says done.",
    "wireless": "Speak or sing into {name} as loud as you will during the service. Keep going until this says done.",
    "playback": "Play something loud on {name} (a worship song) until this says done.",
    "line": "Play {name} at its loudest normal level until this says done.",
}

# Hard limits from the spec. config.toml can make these tighter, never looser.
GAIN_HARD_MAX_DB = 10.0      # preamp gain never moves more than this from the saved value
BUS_HARD_MAX_DB = 3.0        # main and stream bus faders never move more than this per run
SPL_HARD_CEILING_DBA = 100.0  # loudness test never lets the room go above this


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
    autogain: bool = True             # Phase 2: let auto gain trim this input's preamp
    gain_target: Optional[float] = None  # average dBFS target; None = [gain] target_dbfs
    gain_prompt: Optional[str] = None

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

    @property
    def gain_prompt_text(self) -> str:
        if self.gain_prompt:
            return self.gain_prompt
        return GAIN_PROMPTS[self.kind].format(name=self.name)


@dataclass
class GainSettings:
    target_dbfs: float = -18.0     # average level on the channel meter
    peak_max_dbfs: float = -6.0    # never raise gain so peaks go above this
    tolerance_db: float = 2.0      # within this of target = leave it alone
    listen_seconds: float = 8.0    # seconds of actual signal to measure
    verify_seconds: float = 4.0    # seconds to listen again after a change
    max_change_db: float = GAIN_HARD_MAX_DB


@dataclass
class AudioSettings:
    rate: int = 48000
    mic_device: str = "default"     # arecord -D name of the measurement mic
    mic_format: str = "S16_LE"
    mic_channels: int = 1
    mic_channel: int = 1            # which channel of that device is the mic (1-based)
    play_device: str = "default"    # aplay -D name of the output feeding test_channel
    calibration_file: str = "mic_calibration.json"


@dataclass
class LoudnessSettings:
    test_channel: int = 0          # spare X32 input fed from the computer's audio out; 0 = not set
    noise_dbfs: float = -20.0      # pink noise level sent to the test channel
    speech_target_dba: tuple = (75.0, 80.0)
    music_target_dba: tuple = (85.0, 90.0)
    spl_ceiling_dba: float = 95.0
    speech_clip: str = ""          # WAV; blank = built-in speech-like noise
    music_clip: str = ""           # WAV; blank = skip the music measurement
    measure_seconds: float = 8.0
    max_bus_change_db: float = BUS_HARD_MAX_DB
    stream_lufs: float = -16.0
    stream_true_peak: float = -1.0
    stream_source: str = "usb"     # "usb" = record the stream bus from the X32 USB card; "meters" = estimate
    usb_device: str = "default"
    usb_format: str = "S32_LE"
    usb_channels: int = 32
    stream_usb_left: int = 31      # USB channels carrying the stream bus (X32 Routing > Card Output)
    stream_usb_right: int = 32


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
    gain: GainSettings = field(default_factory=GainSettings)
    audio: AudioSettings = field(default_factory=AudioSettings)
    loudness: LoudnessSettings = field(default_factory=LoudnessSettings)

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
    _phase2(cfg, raw)
    seen = set()
    for i, d in enumerate(raw.get("input", []), 1):
        try:
            inp = InputDef(
                ch=int(d["ch"]), name=str(d["name"]), kind=str(d.get("kind", "wired")).lower(),
                prompt=d.get("prompt"), phantom=d.get("phantom"),
                required=bool(d.get("required", True)),
                autogain=bool(d.get("autogain", True)),
                gain_target=float(d["gain_target"]) if "gain_target" in d else None,
                gain_prompt=d.get("gain_prompt"),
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
    if cfg.loudness.test_channel and cfg.loudness.test_channel in seen:
        raise ConfigError(f"[loudness] test_channel {cfg.loudness.test_channel} is also listed as an input; "
                          "it must be a spare channel")
    return cfg


def _pair(v, name: str) -> tuple:
    try:
        lo, hi = float(v[0]), float(v[1])
    except (TypeError, ValueError, IndexError, KeyError) as e:
        raise ConfigError(f"{name} must be two numbers, e.g. [75, 80]") from e
    if lo > hi:
        raise ConfigError(f"{name}: first number must be the lower one")
    return lo, hi


def _phase2(cfg: Config, raw: dict) -> None:
    g = raw.get("gain", {})
    gs = cfg.gain
    gs.target_dbfs = float(g.get("target_dbfs", gs.target_dbfs))
    gs.peak_max_dbfs = float(g.get("peak_max_dbfs", gs.peak_max_dbfs))
    gs.tolerance_db = float(g.get("tolerance_db", gs.tolerance_db))
    gs.listen_seconds = float(g.get("listen_seconds", gs.listen_seconds))
    gs.verify_seconds = float(g.get("verify_seconds", gs.verify_seconds))
    gs.max_change_db = float(g.get("max_change_db", gs.max_change_db))
    if not 0 < gs.max_change_db <= GAIN_HARD_MAX_DB:
        raise ConfigError(f"[gain] max_change_db must be more than 0 and at most {GAIN_HARD_MAX_DB:g}")
    if gs.target_dbfs >= gs.peak_max_dbfs:
        raise ConfigError("[gain] target_dbfs must be below peak_max_dbfs")

    a = raw.get("audio", {})
    au = cfg.audio
    au.rate = int(a.get("rate", au.rate))
    au.mic_device = str(a.get("mic_device", au.mic_device))
    au.mic_format = str(a.get("mic_format", au.mic_format))
    au.mic_channels = int(a.get("mic_channels", au.mic_channels))
    au.mic_channel = int(a.get("mic_channel", au.mic_channel))
    au.play_device = str(a.get("play_device", au.play_device))
    au.calibration_file = str(a.get("calibration_file", au.calibration_file))
    if not 1 <= au.mic_channel <= au.mic_channels:
        raise ConfigError("[audio] mic_channel must be between 1 and mic_channels")

    lo = raw.get("loudness", {})
    ls = cfg.loudness
    ls.test_channel = int(lo.get("test_channel", ls.test_channel))
    ls.noise_dbfs = float(lo.get("noise_dbfs", ls.noise_dbfs))
    if "speech_target_dba" in lo:
        ls.speech_target_dba = _pair(lo["speech_target_dba"], "[loudness] speech_target_dba")
    if "music_target_dba" in lo:
        ls.music_target_dba = _pair(lo["music_target_dba"], "[loudness] music_target_dba")
    ls.spl_ceiling_dba = float(lo.get("spl_ceiling_dba", ls.spl_ceiling_dba))
    ls.speech_clip = str(lo.get("speech_clip", ls.speech_clip))
    ls.music_clip = str(lo.get("music_clip", ls.music_clip))
    ls.measure_seconds = float(lo.get("measure_seconds", ls.measure_seconds))
    ls.max_bus_change_db = float(lo.get("max_bus_change_db", ls.max_bus_change_db))
    ls.stream_lufs = float(lo.get("stream_lufs", ls.stream_lufs))
    ls.stream_true_peak = float(lo.get("stream_true_peak", ls.stream_true_peak))
    ls.stream_source = str(lo.get("stream_source", ls.stream_source)).lower()
    ls.usb_device = str(lo.get("usb_device", ls.usb_device))
    ls.usb_format = str(lo.get("usb_format", ls.usb_format))
    ls.usb_channels = int(lo.get("usb_channels", ls.usb_channels))
    ls.stream_usb_left = int(lo.get("stream_usb_left", ls.stream_usb_left))
    ls.stream_usb_right = int(lo.get("stream_usb_right", ls.stream_usb_right))
    if ls.test_channel and not 1 <= ls.test_channel <= 40:
        raise ConfigError("[loudness] test_channel must be 1-40 (or 0 if not set)")
    if not 0 < ls.max_bus_change_db <= BUS_HARD_MAX_DB:
        raise ConfigError(f"[loudness] max_bus_change_db must be more than 0 and at most {BUS_HARD_MAX_DB:g}")
    if ls.spl_ceiling_dba > SPL_HARD_CEILING_DBA:
        raise ConfigError(f"[loudness] spl_ceiling_dba can't be above {SPL_HARD_CEILING_DBA:g}")
    if ls.stream_source not in ("usb", "meters"):
        raise ConfigError('[loudness] stream_source must be "usb" or "meters"')
    for name in ("stream_usb_left", "stream_usb_right"):
        if not 1 <= getattr(ls, name) <= ls.usb_channels:
            raise ConfigError(f"[loudness] {name} must be between 1 and usb_channels")
