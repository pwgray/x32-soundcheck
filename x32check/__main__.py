"""Command line entry point.  python -m x32check <command>

Commands:
  check            Start the setup-check web page (default)
  probe            Connect, show board info, live meter levels, and what we read
  snapshot         Save the board's current settings to snapshots/
  restore FILE     Put the board back to a saved snapshot
  save-known-good  Record names, patching and phantom as the reference
  mock             Run a fake X32 on this computer for practice/testing

Phase 2 (the web page also has Gain and Loudness pages at /soundcheck):
  calibrate-mic    One-time: match the measurement mic to a handheld SPL meter
  audio-devices    List sound devices (names for config.toml [audio])
  audio-test       Record a few seconds from the mic (and the stream bus) and show levels
  demo             Fake X32 + fake room + the web page, all in one, for practice
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import webbrowser
from pathlib import Path

from . import __version__
from . import config as cfgmod
from . import snapshot as snapmod
from .mixer import X32, MixerTimeout
from .units import fader_to_db, headamp_gain_to_db, lin_to_db


def _connect(cfg) -> tuple[X32, dict]:
    mx = X32(cfg.ip, cfg.port)
    try:
        info = mx.connect()
    except MixerTimeout:
        mx.close()
        print(f"\nCould not reach the X32 at {cfg.ip}:{cfg.port}.\n"
              "  - Is the laptop's network cable plugged into the board (or the same switch)?\n"
              "  - Is the IP in config.toml the one shown on the board under Setup > Network?\n"
              "  - Is Windows Firewall blocking Python? Allow it on private networks.\n")
        sys.exit(2)
    print(f"Connected: {info.get('model', '?')} '{info.get('name', '?')}' firmware {info.get('firmware', '?')}")
    return mx, info


def cmd_probe(cfg, args) -> None:
    mx, info = _connect(cfg)
    with mx:
        print("Waiting for meters...")
        time.sleep(1.5)
        m = mx.meters()
        print(f"Meter values received: {len(m)} (expect 70)")
        snap = snapmod.take(mx, cfg, info)
        print(f"\n{'Input':28} {'Meter':>8} {'Gain':>7} {'48V':>4} {'Fader':>8}  Name on board")
        for inp in cfg.inputs:
            lvl = mx.strip_level(inp.ch)
            g = snap.input_value(inp.ch, "gain")
            ph = snap.input_value(inp.ch, "phantom")
            f = snap.input_value(inp.ch, "fader")
            print(f"{inp.label[:28]:28} {lin_to_db(lvl) if lvl is not None else float('nan'):7.1f}"
                  f" {headamp_gain_to_db(g) if g is not None else float('nan'):6.1f}"
                  f" {('on' if ph else 'off') if ph is not None else '-':>4}"
                  f" {fader_to_db(f) if f is not None else float('nan'):7.1f}  {snap.input_value(inp.ch, 'name')}")
        print(f"\nMain LR on: {snap.values.get('/main/st/mix/on')}")
        if cfg.stream_path:
            print(f"Stream ({cfg.stream_path}) on: {snap.values.get(cfg.stream_path + '/mix/on')}")
        else:
            print("Stream output not set in config.toml")
        if snap.missing:
            print("\nCould not read:", ", ".join(snap.missing))
        print("\nIf meter numbers move when someone talks into a mic, Phase 0 reading works.")


def cmd_snapshot(cfg, args) -> None:
    mx, info = _connect(cfg)
    with mx:
        snap = snapmod.take(mx, cfg, info)
        print("Saved", snap.save(args.data / "snapshots", "manual"))


def cmd_restore(cfg, args) -> None:
    snap = snapmod.Snapshot.load(args.file)
    print(f"Snapshot from {snap.taken_at}: {len(snap.values)} settings")
    if not args.yes and input("Put the board back to this snapshot? Type yes: ").strip().lower() != "yes":
        print("Nothing changed.")
        return
    mx, _ = _connect(cfg)
    with mx:
        res = snapmod.restore(mx, snap)
        print(f"Changed {len(res['changed'])} settings back.")
        for a in res["changed"]:
            print("  ", a)
        if res["failed"]:
            print("Could not confirm:", ", ".join(res["failed"]))
            sys.exit(1)


def cmd_save_known_good(cfg, args) -> None:
    mx, info = _connect(cfg)
    with mx:
        snap = snapmod.take(mx, cfg, info)
        kg = snapmod.known_good_from(snap)
        path = args.data / "known_good.json"
        if path.exists():
            backup = args.data / "snapshots" / (time.strftime("%Y-%m-%d_%H%M%S") + "_old_known_good.json")
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            print("Old known-good kept as", backup)
        path.write_text(json.dumps(kg, indent=2), encoding="utf-8")
        print("Saved", path)
        for ch, v in kg["channels"].items():
            print(f"  ch {ch:>2}: name={v['name']!r} source={v['source']} phantom={v['phantom']}")


def _open_audio(cfg):
    """(AudioIO or None, error text). Audio is only needed by the loudness check."""
    from .audio import AlsaIO, AudioError
    try:
        return AlsaIO(cfg.audio, cfg.loudness), ""
    except AudioError as e:
        return None, str(e)


def _serve_all(mx, cfg, args, info, audio, audio_error="") -> None:
    from .checks import SetupCheck
    from .loudness import LoudnessCheck
    from .phase2 import AutoGain
    from .web import serve
    check = SetupCheck(mx, cfg, args.data, info)
    jobs = {"gain": AutoGain(mx, cfg, args.data, info),
            "loudness": LoudnessCheck(mx, cfg, args.data, info, audio=audio, audio_error=audio_error)}
    srv = serve(check, args.host, cfg.web_port, jobs)
    url = f"http://localhost:{cfg.web_port}"
    print(f"Setup check page: {url}")
    print(f"Gain and loudness: {url}/soundcheck   (Ctrl+C to quit)")
    if audio is None:
        print(f"Loudness check unavailable here: {audio_error}")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
        for j in [check, *jobs.values()]:
            j.abort()
            j.wait(5)
    finally:
        srv.server_close()
        mx.close()


def cmd_check(cfg, args) -> None:
    mx, info = _connect(cfg)
    audio, err = _open_audio(cfg)
    _serve_all(mx, cfg, args, info, audio, err)


def cmd_calibrate_mic(cfg, args) -> None:
    from . import dsp
    from .audio import calibrate
    audio, err = _open_audio(cfg)
    if audio is None:
        print("Audio not available:", err)
        sys.exit(2)
    print("Mic calibration (nothing on the board is changed by this command).\n"
          "1. Put a handheld SPL meter (A-weighting, SLOW) right next to the measurement mic at the mix position.\n"
          "2. Pink noise now plays from the computer's audio out. Bring up the test channel on the board by hand\n"
          "   until the SPL meter reads a steady 80-85 dBA.")
    play = audio.play(dsp.pink_noise(10.0, audio.rate, cfg.loudness.noise_dbfs, seed=1))
    mic = audio.open_mic()
    try:
        input("3. Press Enter when the meter is steady...")
        mic.read(0.5)  # throw away anything buffered while waiting
        x = mic.read(5.0)[0]
        level = dsp.a_weighted_dbfs(x, audio.rate)
        print(f"Mic reads {level:.1f} dBFS (A-weighted).")
        while True:
            raw = input("4. Type the SPL meter reading in dBA (e.g. 82.5): ").strip()
            try:
                meter = float(raw)
                break
            except ValueError:
                print("Please type a number.")
    finally:
        play.stop()
        mic.close()
    cal = calibrate(level, meter, note=f"device {cfg.audio.mic_device}")
    path = args.data / cfg.audio.calibration_file
    cal.save(path)
    print(f"Saved {path}: offset {cal.offset_db:+.1f} dB. Pull the test channel back down on the board.")


def cmd_audio_devices(cfg, args) -> None:
    from .audio import list_devices
    print(list_devices())


def cmd_audio_test(cfg, args) -> None:
    from . import dsp
    from .audio import AudioError, Calibration
    audio, err = _open_audio(cfg)
    if audio is None:
        print("Audio not available:", err)
        sys.exit(2)
    cal = Calibration.load(args.data / cfg.audio.calibration_file)
    with audio.open_mic() as mic:
        x = mic.read(3.0)[0]
    lvl = dsp.a_weighted_dbfs(x, audio.rate)
    print(f"Mic: {lvl:.1f} dBFS A-weighted" + (f" = {lvl + cal.offset_db:.1f} dBA" if cal else " (not calibrated)"))
    if cfg.loudness.stream_source == "usb":
        try:
            with audio.open_stream() as st:
                l, r = st.read(3.0)
            print(f"Stream bus (USB ch {cfg.loudness.stream_usb_left}/{cfg.loudness.stream_usb_right}): "
                  f"{dsp.integrated_loudness([l, r], audio.rate):.1f} LUFS, "
                  f"true peak {dsp.true_peak_dbtp([l, r]):.1f} dBTP")
        except AudioError as e:
            print("Stream capture failed:", e)


def cmd_demo(cfg, args) -> None:
    """Fake board + fake room + web page in one process, for practice on any computer."""
    import random
    from .audio import Calibration
    from .mock import MockAudio, MockX32
    mock = MockX32("127.0.0.1", 0).start()
    used = {i.ch for i in cfg.inputs}
    for inp in cfg.inputs:
        mock.live(inp.ch, random.uniform(-32, -12))
    if not cfg.loudness.test_channel:
        cfg.loudness.test_channel = next(c for c in range(32, 0, -1) if c not in used)
    if not cfg.stream_path:
        cfg.stream_type, cfg.stream_number = "bus", 16
    cfg.ip, cfg.port = "127.0.0.1", mock.port
    args.data = args.data / "demo-data"
    (args.data / "snapshots").mkdir(parents=True, exist_ok=True)
    audio = MockAudio(mock, cfg.loudness.test_channel, cfg.stream_number, realtime=True)
    Calibration(offset_db=audio.mic_offset_db, note="demo").save(args.data / cfg.audio.calibration_file)
    print(f"Demo: fake X32 on port {mock.port}, test channel {cfg.loudness.test_channel}, "
          f"stream bus {cfg.stream_number}. Files go to {args.data}")
    mx, info = _connect(cfg)
    try:
        _serve_all(mx, cfg, args, info, audio)
    finally:
        mock.stop()
    if not args.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
        check.abort()
        check.wait(5)
    finally:
        srv.server_close()
        mx.close()


def cmd_mock(cfg, args) -> None:
    from .mock import run_demo
    dead = {int(x) for x in args.dead.split(",") if x.strip()} if args.dead else set()
    run_demo(args.port, dead)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="x32check", description="X32 setup check and undo (prototype)")
    p.add_argument("--config", default="config.toml", help="config file (default config.toml)")
    p.add_argument("--ip", help="override the X32 IP from the config (e.g. 127.0.0.1 for the fake board)")
    p.add_argument("--data", help="folder for snapshots, reports, known_good.json (default: next to config)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    c = sub.add_parser("check", help="start the setup-check web page (default)")
    c.add_argument("--host", default="0.0.0.0", help="0.0.0.0 lets a tablet on the LAN open the page; "
                   "use 127.0.0.1 for this laptop only")
    c.add_argument("--no-browser", action="store_true")
    sub.add_parser("probe", help="show board info, meters and settings")
    sub.add_parser("snapshot", help="save current settings")
    r = sub.add_parser("restore", help="put the board back to a snapshot")
    r.add_argument("file")
    r.add_argument("--yes", action="store_true", help="don't ask")
    sub.add_parser("save-known-good", help="save names/patching/phantom as the reference")
    sub.add_parser("calibrate-mic", help="one-time: match the measurement mic to a handheld SPL meter")
    sub.add_parser("audio-devices", help="list sound devices for config.toml")
    sub.add_parser("audio-test", help="record a few seconds and show mic and stream levels")
    d = sub.add_parser("demo", help="fake X32 + fake room + web page, for practice")
    d.add_argument("--host", default="127.0.0.1")
    d.add_argument("--no-browser", action="store_true")
    m = sub.add_parser("mock", help="run a fake X32 on this computer")
    m.add_argument("--port", type=int, default=10023)
    m.add_argument("--dead", default="", help="channels with no signal, e.g. 2,9")
    args = p.parse_args(argv)
    cmd = args.cmd or "check"
    if cmd == "check" and not hasattr(args, "host"):
        args.host, args.no_browser = "0.0.0.0", False

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler()] if args.verbose else [logging.NullHandler()])

    if cmd == "mock":
        cmd_mock(None, args)
        return
    if cmd == "demo" and not Path(args.config).exists():
        example = Path(__file__).resolve().parent.parent / "config.example.toml"
        if example.exists():
            print(f"No {args.config}; the demo uses {example.name}.")
            args.config = str(example)
    try:
        cfg = cfgmod.load(args.config)
    except cfgmod.ConfigError as e:
        print("Config problem:", e)
        sys.exit(1)
    if args.ip:
        cfg.ip = args.ip
    args.data = Path(args.data) if args.data else Path(args.config).resolve().parent
    # Always keep a log file of every run.
    (args.data / "logs").mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(args.data / "logs" / (time.strftime("%Y-%m-%d") + ".log"), encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(fh)
    logging.getLogger().setLevel(logging.DEBUG if args.verbose else logging.INFO)

    {"check": cmd_check, "probe": cmd_probe, "snapshot": cmd_snapshot, "restore": cmd_restore,
     "save-known-good": cmd_save_known_good, "calibrate-mic": cmd_calibrate_mic,
     "audio-devices": cmd_audio_devices, "audio-test": cmd_audio_test, "demo": cmd_demo}[cmd](cfg, args)


if __name__ == "__main__":
    main()
