"""Serve the session explorer locally and persist picks/stars to a JSON file on disk."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 2 * 1024 * 1024  # 2 MB is far more than any plan needs


def validate(state: object) -> dict:
    """Accept only {"plan": {id: 1|2}, "stars": [id, ...]}; raise ValueError otherwise."""
    if not isinstance(state, dict):
        raise ValueError("state must be an object")
    plan = state.get("plan", {})
    stars = state.get("stars", [])
    if not isinstance(plan, dict) or not all(isinstance(k, str) and v in (1, 2) for k, v in plan.items()):
        raise ValueError("plan must map session id -> 1 or 2")
    if not isinstance(stars, list) or not all(isinstance(x, str) for x in stars):
        raise ValueError("stars must be a list of session ids")
    return {"plan": plan, "stars": sorted(set(stars))}


def make_handler(html_path: Path, state_path: Path, lock: threading.Lock):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: object) -> None:
            self._send(status, json.dumps(obj).encode(), "application/json")

        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/index.html", "/sessions.html"):
                if not html_path.exists():
                    self._send(404, f"{html_path} not found; run `uv run reinvent-viz` first".encode(), "text/plain")
                    return
                self._send(200, html_path.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                with lock:
                    data = json.loads(state_path.read_text()) if state_path.exists() else {"plan": {}, "stars": []}
                self._json(200, {**data, "path": str(state_path)})
            else:
                self._send(404, b"not found", "text/plain")

        def do_PUT(self) -> None:  # noqa: N802
            if self.path != "/api/state":
                self._send(404, b"not found", "text/plain")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "bad body size"})
                return
            try:
                state = validate(json.loads(self.rfile.read(length)))
            except (ValueError, json.JSONDecodeError) as e:
                self._json(400, {"error": str(e)})
                return
            with lock:
                state_path.parent.mkdir(parents=True, exist_ok=True)
                # Atomic write: never leave a half-written plan file behind.
                fd, tmp = tempfile.mkstemp(dir=state_path.parent, prefix=".plan-", suffix=".json")
                with os.fdopen(fd, "w") as f:
                    json.dump(state, f, indent=2, sort_keys=True)
                os.replace(tmp, state_path)
            self._json(200, {"ok": True, "path": str(state_path)})

        def log_message(self, fmt: str, *args) -> None:
            if "/api/state" in (args[0] if args else "") and self.command == "GET":
                return
            sys.stderr.write("%s\n" % (fmt % args))

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--html", type=Path, default=Path("data/sessions.html"))
    ap.add_argument("--state", type=Path, default=Path("data/plan.json"), help="where picks/stars are saved")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="don't open a browser tab")
    args = ap.parse_args()

    # Bind to localhost only: this server writes files and has no auth.
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.html, args.state.resolve(), threading.Lock()))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"serving {args.html} at {url}\nsaving picks to {args.state.resolve()}\nCtrl-C to stop", file=sys.stderr)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
