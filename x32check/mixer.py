"""X32 OSC client: connect, keep subscribed, get/set parameters, read meters.

Guardrails live here so no other code can get around them:
  * Anything that would save or overwrite a scene/snippet/preset on the board
    is refused (the script only ever *recalls*).
  * Every write is logged.
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import osc

log = logging.getLogger("x32check.mixer")

XREMOTE_EVERY = 8.0     # board forgets us after 10 s; renew a bit early
METERS_EVERY = 8.0      # meter subscriptions also last 10 s
METERS_0 = "/meters/0"  # 32 ch, 8 aux in, 8 fx returns, 16 buses, 6 matrices
METER_INDEX_AUX = 32
# Rest of the /meters/0 layout (unverified on the real board, see README):
METER_INDEX_BUS = 48    # bus 1-16 at 48..63
METER_INDEX_MTX = 64    # matrix 1-6 at 64..69

# Addresses that would write to the board's storage. Never sent.
_FORBIDDEN_PREFIXES = ("/save", "/delete", "/copy", "/rename", "/-action/savescene",
                       "/-action/saveshow", "/-show/showfile/scene/", "/-show/showfile/snippet/")


class ForbiddenCommand(Exception):
    pass


class MixerTimeout(Exception):
    pass


class X32:
    def __init__(self, ip: str, port: int = 10023, timeout: float = 1.0):
        self.addr = (ip, port)
        self.timeout = timeout
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", 0))
        self.sock.settimeout(0.2)
        self._lock = threading.Lock()
        self._waiters: Dict[str, List[Any]] = {}
        self._cache: Dict[str, List[Any]] = {}
        self._meters: List[float] = []
        self._meters_time = 0.0
        self._stop = threading.Event()
        self._rx = threading.Thread(target=self._rx_loop, name="x32-rx", daemon=True)
        self._ka = threading.Thread(target=self._keepalive_loop, name="x32-keepalive", daemon=True)
        self._listeners: List[Callable[[str, List[Any]], None]] = []
        self.write_log: List[tuple] = []
        self._rx.start()

    # -- lifecycle -----------------------------------------------------------
    def connect(self) -> Dict[str, str]:
        """Check the board answers, then start the keepalive. Returns board info."""
        reply = self.query("/info", timeout=2.0)
        info = {"raw": reply}
        if len(reply) >= 4:
            info.update(version=reply[0], name=reply[1], model=reply[2], firmware=reply[3])
        self._send("/xremote")
        self._send("/meters", METERS_0)
        self._ka.start()
        return info

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- sending -------------------------------------------------------------
    def _send(self, address: str, *args: Any) -> None:
        low = address.lower()
        if any(low.startswith(p) for p in _FORBIDDEN_PREFIXES):
            raise ForbiddenCommand(f"refusing to send {address}: the script never saves to the board")
        self.sock.sendto(osc.encode(address, *args), self.addr)

    def query(self, address: str, timeout: Optional[float] = None) -> List[Any]:
        """Ask the board for a value (OSC message with no arguments)."""
        timeout = self.timeout if timeout is None else timeout
        for attempt in range(3):
            ev = threading.Event()
            slot: List[Any] = [ev, None]
            with self._lock:
                self._waiters[address] = slot
            self._send(address)
            if ev.wait(timeout / 3 if attempt < 2 else timeout):
                return slot[1]
        with self._lock:
            self._waiters.pop(address, None)
        raise MixerTimeout(f"no reply from X32 for {address}")

    def get(self, address: str) -> Any:
        args = self.query(address)
        return args[0] if args else None

    def set(self, address: str, value: Any) -> None:
        self.write_log.append((time.time(), address, value))
        log.info("SET %s = %r", address, value)
        self._send(address, value)

    def load_scene(self, number: int) -> None:
        """Recall (never save) a scene. Number is the 0-based OSC index."""
        self.write_log.append((time.time(), "/load scene", number))
        log.info("LOAD scene %d", number)
        self._send("/load", "scene", int(number))

    # -- meters --------------------------------------------------------------
    def meters(self) -> List[float]:
        """Latest /meters/0 values (linear), or [] if none arrived in 2 s."""
        if time.time() - self._meters_time > 2.0:
            return []
        return list(self._meters)

    def strip_level(self, ch: int) -> Optional[float]:
        """Linear level for channel 1-32 or aux in 33-40 from /meters/0."""
        m = self.meters()
        idx = ch - 1
        return m[idx] if idx < len(m) else None

    def output_level(self, kind: str, number: int) -> Optional[float]:
        """Linear meter level of mix bus 1-16 ("bus") or matrix 1-6 ("mtx") from /meters/0."""
        m = self.meters()
        idx = (METER_INDEX_BUS if kind == "bus" else METER_INDEX_MTX) + number - 1
        return m[idx] if idx < len(m) else None

    # -- background ----------------------------------------------------------
    def add_listener(self, fn: Callable[[str, List[Any]], None]) -> None:
        self._listeners.append(fn)

    def _keepalive_loop(self) -> None:
        while not self._stop.wait(XREMOTE_EVERY):
            try:
                self._send("/xremote")
                self._send("/meters", METERS_0)
            except OSError as e:
                log.warning("keepalive failed: %s", e)

    def _rx_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, _ = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                address, args = osc.decode(data)
            except Exception:  # noqa: BLE001 - ignore junk packets
                continue
            if address == METERS_0 and args and isinstance(args[0], (bytes, bytearray)):
                self._meters = osc.parse_meter_blob(args[0])
                self._meters_time = time.time()
                continue
            self._cache[address] = args
            with self._lock:
                slot = self._waiters.pop(address, None)
            if slot is not None:
                slot[1] = args
                slot[0].set()
            for fn in self._listeners:
                try:
                    fn(address, args)
                except Exception:  # noqa: BLE001
                    log.exception("listener failed")
