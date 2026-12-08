"""Command line entry point.  python -m x32check <command>

Commands:
  check            Start the setup-check web page (default)
  probe            Connect, show board info, live meter levels, and what we read
  snapshot         Save the board's current settings to snapshots/
  restore FILE     Put the board back to a saved snapshot
  save-known-good  Record names, patching and phantom as the reference
  mock             Run a fake X32 on this computer for practice/testing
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


def cmd_check(cfg, args) -> None:
    from .checks import SetupCheck
    from .web import serve
    mx, info = _connect(cfg)
    check = SetupCheck(mx, cfg, args.data, info)
    srv = serve(check, args.host, cfg.web_port)
    url = f"http://localhost:{cfg.web_port}"
    print(f"Setup check page: {url}   (Ctrl+C to quit)")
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
     "save-known-good": cmd_save_known_good}[cmd](cfg, args)


if __name__ == "__main__":
    main()
