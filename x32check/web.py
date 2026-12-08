"""Local web page for the volunteer: start, prompts, result, Undo, Stop.

Standard library only. Open http://localhost:8032 on the booth laptop, or
http://<laptop-ip>:8032 on a tablet on the same network.
"""
from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

from .checks import SetupCheck

log = logging.getLogger("x32check.web")


def make_handler(check: SetupCheck):
    page = resources.files("x32check").joinpath("page.html").read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the console quiet
            log.debug(fmt, *args)

        def _json(self, obj, code=200):
            body = json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                body = page.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/state":
                st = check.snapshot_state()
                st["undo_available"] = check.undo_snapshot is not None
                self._json(st)
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                data = {}
            try:
                if self.path == "/api/start":
                    self._json({"ok": check.start()})
                elif self.path == "/api/answer":
                    self._json({"ok": check.answer(int(data.get("id", -1)), str(data.get("value", "")))})
                elif self.path == "/api/abort":
                    check.abort()
                    self._json({"ok": True})
                elif self.path == "/api/undo":
                    res = check.undo()
                    self._json({"ok": not res["failed"], **res})
                elif self.path == "/api/panic":
                    self._json({"ok": True, "message": check.panic()})
                else:
                    self._json({"error": "not found"}, 404)
            except Exception as e:  # noqa: BLE001
                log.exception("request failed")
                self._json({"ok": False, "error": str(e)}, 500)

    return Handler


def serve(check: SetupCheck, host: str, port: int) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), make_handler(check))
    srv.daemon_threads = True
    return srv
