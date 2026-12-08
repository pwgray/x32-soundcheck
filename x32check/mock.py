"""A small fake X32 for testing without the board.

It answers the same OSC messages this program uses: /info, /xremote,
/meters ,s /meters/0, get/set of channel, headamp, bus and main parameters,
and /load scene. It is not a full emulator; for that see Patrick-Gilles
Maillot's X32 emulator (README has the link).
"""
from __future__ import annotations

import math
import random
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from . import osc


def default_state() -> Dict[str, Any]:
    s: Dict[str, Any] = {}
    for n in range(1, 33):
        s[f"/ch/{n:02d}/config/name"] = f"Ch {n}"
        s[f"/ch/{n:02d}/config/source"] = n
        s[f"/ch/{n:02d}/mix/on"] = 1
        s[f"/ch/{n:02d}/mix/fader"] = 0.75
        s[f"/-ha/{n - 1:02d}/index"] = n - 1
    for n in range(1, 9):
        s[f"/auxin/{n:02d}/config/name"] = f"Aux {n}"
        s[f"/auxin/{n:02d}/config/source"] = 32 + n
        s[f"/auxin/{n:02d}/mix/on"] = 1
        s[f"/auxin/{n:02d}/mix/fader"] = 0.75
        s[f"/-ha/{31 + n:02d}/index"] = -1
    for n in range(128):
        s[f"/headamp/{n:03d}/gain"] = 0.5
        s[f"/headamp/{n:03d}/phantom"] = 0
    for n in range(1, 17):
        s[f"/bus/{n:02d}/mix/on"] = 1
        s[f"/bus/{n:02d}/mix/fader"] = 0.75
    for n in range(1, 7):
        s[f"/mtx/{n:02d}/mix/on"] = 1
        s[f"/mtx/{n:02d}/mix/fader"] = 0.75
    s["/main/st/mix/on"] = 1
    s["/main/st/mix/fader"] = 0.75
    return s


def _quantize(v: Any) -> Any:
    # The real board stores values at a fixed resolution; mimic a little rounding.
    if isinstance(v, float):
        return round(v * 1023) / 1023
    return v


class MockX32:
    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, port))
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.state = default_state()
        self.scenes: Dict[int, Dict[str, Any]] = {}
        self.signals: Dict[int, float] = {}   # strip 1-40 -> linear level
        self.loaded: List[int] = []
        self.violations: List[str] = []
        self.received: List[Tuple[str, list]] = []
        self.meter_subs: Dict[Tuple[str, int], float] = {}
        self.silent = False   # simulate a board that stops answering
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._serve, daemon=True),
                         threading.Thread(target=self._meter_loop, daemon=True)]

    def start(self) -> "MockX32":
        for t in self._threads:
            t.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(1)
        self.sock.close()

    def live(self, ch: int, dbfs: float = -20.0) -> None:
        self.signals[ch] = 10 ** (dbfs / 20)

    def dead(self, ch: int) -> None:
        self.signals.pop(ch, None)

    def _reply(self, addr, address: str, *args) -> None:
        self.sock.sendto(osc.encode(address, *args), addr)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if self.silent:
                continue
            try:
                address, args = osc.decode(data)
            except Exception:  # noqa: BLE001
                continue
            self.received.append((address, args))
            self._handle(addr, address, args)

    def _handle(self, addr, address: str, args: list) -> None:
        if address.startswith(("/save", "/delete", "/copy", "/rename")):
            self.violations.append(address)
            return
        if address in ("/info", "/xinfo"):
            if address == "/info":
                self._reply(addr, "/info", "V2.07", "mock-x32", "X32", "4.06")
            else:
                self._reply(addr, "/xinfo", "127.0.0.1", "mock-x32", "X32", "4.06")
            return
        if address == "/xremote":
            return
        if address == "/meters":
            if args and args[0] == "/meters/0":
                self.meter_subs[addr] = time.time() + 10.0
            return
        if address == "/load":
            if len(args) >= 2 and args[0] == "scene":
                n = int(args[1])
                self.loaded.append(n)
                self.state.update(self.scenes.get(n, {}))
            return
        if not args:
            if address in self.state:
                self._reply(addr, address, self.state[address])
            return
        if address in self.state:
            self.state[address] = _quantize(args[0])

    def _meter_loop(self) -> None:
        while not self._stop.wait(0.05):
            now = time.time()
            vals = [0.0] * 70
            for ch, lvl in self.signals.items():
                if 1 <= ch <= 40:
                    vals[ch - 1] = lvl * (0.7 + 0.3 * abs(math.sin(now * 3 + ch)))
            blob = osc.meter_blob(vals)
            for addr, until in list(self.meter_subs.items()):
                if until < now:
                    self.meter_subs.pop(addr, None)
                    continue
                try:
                    self._reply(addr, "/meters/0", blob)
                except OSError:
                    pass


def run_demo(port: int = 10023, dead: Optional[Set[int]] = None, live_channels=range(1, 41)) -> None:
    """Run a fake board on this computer until Ctrl+C."""
    m = MockX32("127.0.0.1", port).start()
    for ch in live_channels:
        if not dead or ch not in dead:
            m.live(ch, random.uniform(-30, -15))
    print(f"Fake X32 listening on 127.0.0.1:{m.port}. Dead channels: {sorted(dead or [])}. Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        if m.violations:
            print("WARNING: program tried to save to the board:", m.violations)
        m.stop()
