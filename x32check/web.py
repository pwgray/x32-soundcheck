"""Local web page for the volunteer: start, prompts, result, Undo, Stop.

Standard library only. Open http://localhost:8032 on the booth laptop, or
http://<laptop-ip>:8032 on a tablet on the same network.

  /                         Phase 1 setup check   (API: /api/...)
  /soundcheck?job=gain      Phase 2 auto gain     (API: /api/gain/...)
  /soundcheck?job=loudness  Phase 2 loudness      (API: /api/loudness/...)

Only one job runs at a time, since they all drive the same board.
"""
from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Dict, Optional

from .checks import SetupCheck

log = logging.getLogger("x32check.web")


def make_handler(check: SetupCheck, jobs: Optional[Dict[str, SetupCheck]] = None):
    page = resources.files("x32check").joinpath("page.html").read_text(encoding="utf-8")
    sc_page = resources.files("x32check").joinpath("soundcheck.html").read_text(encoding="utf-8")
    all_jobs: Dict[str, SetupCheck] = {"": check, **(jobs or {})}

    def route(path: str):
        """'/api/gain/start' -> (gain job, 'start'); '/api/start' -> (setup check, 'start')."""
        parts = path.split("?")[0].strip("/").split("/")
        if len(parts) == 3 and parts[0] == "api" and parts[1] in all_jobs and parts[1]:
            return all_jobs[parts[1]], parts[2]
        if len(parts) == 2 and parts[0] == "api":
            return check, parts[1]
        return None, None

    def busy_other(job) -> bool:
        return any(j is not job and j._thread is not None and j._thread.is_alive() for j in all_jobs.values())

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

        def _html(self, text: str):
            body = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._html(page)
                return
            if path == "/soundcheck":
                self._html(sc_page)
                return
            job, action = route(self.path)
            if job is not None and action == "state":
                st = job.snapshot_state()
                st["undo_available"] = job.undo_snapshot is not None
                self._json(st)
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                data = {}
            job, action = route(self.path)
            try:
                if job is None:
                    self._json({"error": "not found"}, 404)
                elif action == "start":
                    if busy_other(job):
                        self._json({"ok": False, "error": "Another check is still running. Wait for it to finish."})
                    elif getattr(job, "REPORT_NAME", "") == "loudness":
                        # A person pressed Start on the page: the only way the loud test may begin.
                        self._json({"ok": job.start(manual=True)})
                    else:
                        self._json({"ok": job.start()})
                elif action == "answer":
                    self._json({"ok": job.answer(int(data.get("id", -1)), str(data.get("value", "")))})
                elif action == "abort":
                    job.abort()
                    self._json({"ok": True})
                elif action == "undo":
                    res = job.undo()
                    self._json({"ok": not res["failed"], **res})
                elif action == "panic":
                    self._json({"ok": True, "message": job.panic()})
                else:
                    self._json({"error": "not found"}, 404)
            except Exception as e:  # noqa: BLE001
                log.exception("request failed")
                self._json({"ok": False, "error": str(e)}, 500)

    return Handler


def serve(check: SetupCheck, host: str, port: int,
          jobs: Optional[Dict[str, SetupCheck]] = None) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), make_handler(check, jobs))
    srv.daemon_threads = True
    return srv
