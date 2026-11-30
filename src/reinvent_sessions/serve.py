"""Serve the session explorer locally: persists picks/stars to disk, records audio, runs transcription/notes jobs."""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import notes

MAX_BODY = 2 * 1024 * 1024  # plan JSON: far more than any plan needs
MAX_CHUNK = 16 * 1024 * 1024  # one recorder chunk (~10 s of opus audio is ~20 KB)
REC_NAME_RE = re.compile(r"^audio-\d{8}-\d{6}\.(webm|ogg|mp4)$")
NOTES_ROUTE = re.compile(r"^/api/notes/([A-Z0-9][A-Z0-9-]{1,30})(/.*)?$")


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


# ---------------------------------------------------------------- background jobs
# One worker thread so only one Whisper model is in memory and CPU isn't oversubscribed.

JOBS: dict[str, dict] = {}  # code -> {kind, state, message, updated}
JOB_Q: queue.Queue = queue.Queue()
JOBS_LOCK = threading.Lock()


def _set_job(code: str, **kw) -> None:
    with JOBS_LOCK:
        JOBS[code] = {**JOBS.get(code, {}), **kw, "updated": time.time()}


def enqueue(code: str, kind: str, **opts) -> dict:
    with JOBS_LOCK:
        cur = JOBS.get(code)
        if cur and cur.get("state") in ("queued", "running") and cur.get("kind") == kind:
            return cur  # already pending; don't stack duplicates
    _set_job(code, kind=kind, state="queued", message=f"{kind} queued")
    JOB_Q.put((code, kind, opts))
    return JOBS[code]


def worker() -> None:
    while True:
        code, kind, opts = JOB_Q.get()
        log = lambda m, c=code: (_set_job(c, message=m), print(f"[{c}] {m}", file=sys.stderr))  # noqa: E731
        _set_job(code, state="running", message=f"{kind} started")
        try:
            if kind == "transcribe":
                out = notes.transcribe(code, force=opts.get("force", False), log=log)
                if out and opts.get("then_summarize"):
                    _set_job(code, kind="summarize")
                    notes.summarize(code, log=log)
            elif kind == "summarize":
                notes.summarize(code, log=log)
            _set_job(code, state="done", message=f"{kind} finished")
        except Exception as e:  # report any failure to the UI instead of killing the worker
            traceback.print_exc()
            _set_job(code, state="error", message=str(e) or e.__class__.__name__)
        finally:
            JOB_Q.task_done()


def note_payload(code: str, full: bool) -> dict:
    st = notes.status(code)
    st["job"] = JOBS.get(code)
    if full:
        d = notes.session_dir(code)
        for key, fname in (("notes_md", "notes.md"), ("transcript_md", "transcript.md"), ("summary_md", "summary.md")):
            p = d / fname
            st[key] = p.read_text() if p.exists() else None
        st["my_notes_text"] = notes.my_notes(code)
        st["backend"] = notes.pick_backend()
    return st


# ---------------------------------------------------------------- HTTP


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

        def _body(self, limit: int) -> bytes | None:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > limit:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "bad body size"})
                return None
            return self.rfile.read(length) if length else b""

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
            elif self.path == "/api/notes":
                st = notes.all_status()
                for code, job in list(JOBS.items()):
                    st.setdefault(code, notes.status(code))["job"] = job
                for code in st:
                    st[code].setdefault("job", JOBS.get(code))
                self._json(200, st)
            elif m := NOTES_ROUTE.match(self.path):
                if m.group(2):
                    self._send(404, b"not found", "text/plain")
                    return
                self._json(200, note_payload(m.group(1), full=True))
            else:
                self._send(404, b"not found", "text/plain")

        def do_PUT(self) -> None:  # noqa: N802
            m = NOTES_ROUTE.match(self.path)
            if m and m.group(2) in ("/mynotes", "/transcript", "/summary"):
                raw = self._body(MAX_BODY)
                if raw is None:
                    return
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    self._json(400, {"error": "notes must be UTF-8 text"})
                    return
                code, kind = m.group(1), m.group(2)[1:]
                job = JOBS.get(code) or {}
                if kind == "summary" and job.get("kind") == "summarize" and job.get("state") in ("queued", "running"):
                    self._json(409, {"error": "notes are being regenerated; try again when it finishes"})
                    return
                if kind == "mynotes":
                    notes.set_my_notes(code, text)
                else:
                    notes.save_edit(code, kind, text)
                self._json(200, {"ok": True, "saved": datetime.now().strftime("%H:%M:%S")})
                return
            if self.path != "/api/state":
                self._send(404, b"not found", "text/plain")
                return
            raw = self._body(MAX_BODY)
            if raw is None:
                return
            try:
                state = validate(json.loads(raw))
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

        def do_POST(self) -> None:  # noqa: N802
            m = NOTES_ROUTE.match(self.path.split("?")[0])
            if not m:
                self._send(404, b"not found", "text/plain")
                return
            code, rest = m.group(1), (m.group(2) or "")
            parts = [p for p in rest.split("/") if p]
            # POST /api/notes/<code>/rec?ext=webm          -> start a recording
            # POST /api/notes/<code>/rec/<name>            -> append an audio chunk
            # POST /api/notes/<code>/rec/<name>/stop       -> finish, queue transcription
            # POST /api/notes/<code>/transcribe|summarize  -> queue a job
            if parts == ["rec"]:
                ext = (self.path.split("ext=")[1].split("&")[0] if "ext=" in self.path else "webm")
                if ext not in ("webm", "ogg", "mp4"):
                    self._json(400, {"error": "unsupported audio container"})
                    return
                d = notes.ensure_note(code)
                name = f"audio-{datetime.now().strftime('%Y%m%d-%H%M%S')}.{ext}"
                while (d / name).exists():
                    time.sleep(1)
                    name = f"audio-{datetime.now().strftime('%Y%m%d-%H%M%S')}.{ext}"
                (d / name).touch()
                self._json(200, {"name": name})
            elif len(parts) in (2, 3) and parts[0] == "rec" and REC_NAME_RE.match(parts[1]):
                f = notes.session_dir(code) / parts[1]
                if not f.exists():
                    self._json(404, {"error": "unknown recording"})
                    return
                if len(parts) == 2:
                    raw = self._body(MAX_CHUNK)
                    if raw is None:
                        return
                    with f.open("ab") as out:
                        out.write(raw)
                    self._json(200, {"ok": True, "bytes": f.stat().st_size})
                elif parts[2] == "stop":
                    self._body(MAX_BODY)
                    if f.stat().st_size == 0:
                        f.unlink()
                        self._json(200, {"ok": True, "empty": True})
                        return
                    self._json(200, {"ok": True, "job": enqueue(code, "transcribe")})
                else:
                    self._send(404, b"not found", "text/plain")
            elif parts in (["transcribe"], ["summarize"]):
                raw = self._body(MAX_BODY) or b"{}"
                opts = json.loads(raw or b"{}") if raw.strip() else {}
                if parts == ["summarize"] and not (notes.session_dir(code) / "transcript.md").exists() and not notes.my_notes(code).strip():
                    self._json(400, {"error": "nothing to summarize yet: record the session or type some notes"})
                    return
                job = enqueue(code, parts[0], force=bool(opts.get("force")), then_summarize=bool(opts.get("then_summarize")))
                self._json(200, {"ok": True, "job": job})
            else:
                self._send(404, b"not found", "text/plain")

        def log_message(self, fmt: str, *args) -> None:
            line = args[0] if args else ""
            if isinstance(line, str) and (line.startswith("GET /api/") or "/rec/" in line and "/stop" not in line):
                return  # polling and audio chunks would flood the console
            sys.stderr.write("%s\n" % (fmt % args))

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--html", type=Path, default=Path("data/sessions.html"))
    ap.add_argument("--state", type=Path, default=Path("data/plan.json"), help="where picks/stars are saved")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="don't open a browser tab")
    args = ap.parse_args()

    threading.Thread(target=worker, daemon=True).start()
    # Bind to localhost only: this server writes files, records audio, and has no auth.
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.html, args.state.resolve(), threading.Lock()))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"serving {args.html} at {url}\nsaving picks to {args.state.resolve()}\nnotes & recordings in {notes.NOTES_DIR.resolve()}\nCtrl-C to stop", file=sys.stderr)
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
