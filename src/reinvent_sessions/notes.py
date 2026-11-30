"""Per-session audio notes: transcribe recordings locally with Whisper, then turn them into structured notes.

Layout (all under data/notes/, gitignored):
  data/notes/<CODE>/notes.md                 your own notes (skeleton prefilled from the catalog)
  data/notes/<CODE>/audio-<ts>.<ext>         recordings (browser .webm, or imported phone audio)
  data/notes/<CODE>/audio-<ts>.<ext>.json    Whisper segments for that recording
  data/notes/<CODE>/transcript.md            all recordings, timestamped
  data/notes/<CODE>/summary.md               structured notes generated from the transcript

Commands:
  reinvent-notes init                        create notes.md for every session in data/plan.json
  reinvent-notes import CODE FILE...         copy phone recordings in, then transcribe
  reinvent-notes transcribe CODE [--force]   transcribe recordings that have no transcript yet
  reinvent-notes summarize CODE              transcript -> summary.md (Claude)
  reinvent-notes status                      what exists per session
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

NOTES_DIR = Path("data/notes")
SESSIONS_JSON = Path("data/sessions.json")
PLAN_JSON = Path("data/plan.json")
CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{1,30}$")
AUDIO_EXT = {".webm", ".ogg", ".m4a", ".mp4", ".mp3", ".wav", ".aiff", ".aif", ".caf", ".flac"}
DEFAULT_WHISPER = os.environ.get("REINVENT_WHISPER_MODEL", "turbo")
CLAUDE_MODEL = "claude-opus-5-5"

# ---------------------------------------------------------------- catalog lookup

_sessions: dict[str, dict] | None = None


def sessions() -> dict[str, dict]:
    """code -> compact session record (same shape the explorer uses)."""
    global _sessions
    if _sessions is None:
        from .viz import record

        raw = json.loads(SESSIONS_JSON.read_text()) if SESSIONS_JSON.exists() else []
        _sessions = {r["code"]: r for r in map(record, raw)}
    return _sessions


def session_dir(code: str) -> Path:
    if not CODE_RE.match(code):
        raise ValueError(f"invalid session code: {code!r}")
    return NOTES_DIR / code


def ensure_note(code: str) -> Path:
    d = session_dir(code)
    d.mkdir(parents=True, exist_ok=True)
    note = d / "notes.md"
    if not note.exists():
        s = sessions().get(code, {})
        when = f"{s.get('day', '')} {s.get('start', '')}–{s.get('end', '')}".strip()
        lines = [
            f"# {code} — {s.get('title', '')}",
            "",
            f"- **When:** {when}",
            f"- **Where:** {s.get('venue', '')} · {s.get('room', '')}",
            f"- **Type / level:** {s.get('type', '')} · {s.get('level') or '-'}",
        ]
        if s.get("speakers"):
            lines.append(f"- **Speakers:** {'; '.join(s['speakers'])}")
        if s.get("services"):
            lines.append(f"- **Services:** {', '.join(s['services'])}")
        lines += ["", "> " + (s.get("abstract") or ""), "", "## My notes", "", ""]
        note.write_text("\n".join(lines))
    return d


def audio_files(code: str) -> list[Path]:
    d = session_dir(code)
    if not d.exists():
        return []
    return sorted(p for p in d.iterdir() if p.name.startswith("audio-") and p.suffix.lower() in AUDIO_EXT)


MY_NOTES_HEADER = "## My notes"
EDITABLE = {"transcript": "transcript.md", "summary": "summary.md"}


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


def my_notes(code: str) -> str:
    """The free-form part of notes.md (everything under "## My notes")."""
    note = session_dir(code) / "notes.md"
    if not note.exists():
        return ""
    text = note.read_text()
    return text.split(MY_NOTES_HEADER, 1)[1].strip("\n") if MY_NOTES_HEADER in text else ""


def set_my_notes(code: str, body: str) -> None:
    note = ensure_note(code) / "notes.md"
    text = note.read_text()
    head = text.split(MY_NOTES_HEADER, 1)[0].rstrip("\n") if MY_NOTES_HEADER in text else text.rstrip("\n")
    _atomic_write(note, f"{head}\n\n{MY_NOTES_HEADER}\n\n{body.rstrip()}\n")


def save_edit(code: str, kind: str, text: str) -> None:
    """Save a hand-edited transcript/summary; remember it was edited so regeneration keeps a backup."""
    d = ensure_note(code)
    _atomic_write(d / EDITABLE[kind], text.rstrip() + "\n")
    (d / f".{kind}-edited").touch()


def _backup_if_edited(code: str, kind: str, log=print) -> None:
    d = session_dir(code)
    marker, f = d / f".{kind}-edited", d / EDITABLE[kind]
    if marker.exists() and f.exists():
        backup = d / f"{kind}.edited-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
        f.replace(backup)
        log(f"kept your edited {kind} as {backup.name}")
    marker.unlink(missing_ok=True)


def status(code: str) -> dict:
    d = session_dir(code)
    audios = audio_files(code)
    return {
        "code": code,
        "audio": [
            {"name": p.name, "bytes": p.stat().st_size, "transcribed": Path(str(p) + ".json").exists()}
            for p in audios
        ],
        "notes": (d / "notes.md").exists(),
        "transcript": (d / "transcript.md").exists(),
        "summary": (d / "summary.md").exists(),
        "my_notes": bool(my_notes(code).strip()),
    }


def all_status() -> dict[str, dict]:
    if not NOTES_DIR.exists():
        return {}
    return {p.name: status(p.name) for p in sorted(NOTES_DIR.iterdir()) if p.is_dir() and CODE_RE.match(p.name)}


# ---------------------------------------------------------------- transcription

_model = None
_model_name = None
_model_lock = threading.Lock()


def _load_model(name: str):
    global _model, _model_name
    with _model_lock:
        if _model is None or _model_name != name:
            import truststore

            truststore.inject_into_ssl()  # model download must work behind corporate TLS proxies
            import whisper

            print(f"loading Whisper model {name!r} (first use downloads it to ~/.cache/whisper)…", file=sys.stderr)
            _model = whisper.load_model(name, device="cpu")
            _model_name = name
        return _model


def load_audio(path: Path, sr: int = 16000):
    """Decode any audio file to mono float32 at 16 kHz with PyAV (no ffmpeg binary needed)."""
    import av
    import numpy as np

    chunks = []
    with av.open(str(path)) as c:
        resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
        for frame in c.decode(audio=0):
            chunks.extend(f.to_ndarray().reshape(-1) for f in resampler.resample(frame))
        chunks.extend(f.to_ndarray().reshape(-1) for f in resampler.resample(None))
    return np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, dtype=np.float32)


def whisper_prompt(code: str) -> str:
    """Vocabulary hint: Whisper spells jargon better when it has seen the words."""
    s = sessions().get(code, {})
    names = [sp.split(" (")[0] for sp in s.get("speakers", [])]
    parts = [
        f"AWS re:Invent session {code}: {s.get('title', '')}.",
        f"Speakers: {', '.join(names)}." if names else "",
        f"Services: {', '.join(s.get('services', []))}." if s.get("services") else "",
        f"Topics: {', '.join(s.get('topics', []) + s.get('aoi', []))}.",
    ]
    return " ".join(p for p in parts if p)[:900]


def _fmt_ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60:02d}:{sec % 60:02d}"


def transcribe_file(code: str, audio: Path, model: str = DEFAULT_WHISPER) -> dict:
    t0 = time.time()
    samples = load_audio(audio)
    duration = len(samples) / 16000
    if duration < 1:
        result = {"text": "", "segments": []}
    else:
        result = _load_model(model).transcribe(
            samples,
            language="en",
            initial_prompt=whisper_prompt(code),
            fp16=False,
            condition_on_previous_text=False,  # avoids runaway repetition on long recordings
            verbose=None,
        )
    out = {
        "audio": audio.name,
        "model": model,
        "duration_sec": round(duration, 1),
        "elapsed_sec": round(time.time() - t0, 1),
        "segments": [{"start": round(s["start"], 2), "end": round(s["end"], 2), "text": s["text"].strip()} for s in result["segments"]],
    }
    Path(str(audio) + ".json").write_text(json.dumps(out, indent=1))
    return out


def build_transcript(code: str, log=print) -> Path | None:
    parts = []
    for audio in audio_files(code):
        j = Path(str(audio) + ".json")
        if not j.exists():
            continue
        data = json.loads(j.read_text())
        parts.append(f"## Recording {audio.stem.removeprefix('audio-')} ({_fmt_ts(data['duration_sec'])})\n")
        parts += [f"[{_fmt_ts(s['start'])}] {s['text']}" for s in data["segments"] if s["text"]]
        parts.append("")
    if not parts:
        return None
    _backup_if_edited(code, "transcript", log)
    s = sessions().get(code, {})
    path = session_dir(code) / "transcript.md"
    path.write_text(f"# Transcript — {code} {s.get('title', '')}\n\n_Automatic transcript (Whisper); expect misheard words._\n\n" + "\n".join(parts))
    return path


def transcribe(code: str, model: str = DEFAULT_WHISPER, force: bool = False, log=print) -> Path | None:
    ensure_note(code)
    for audio in audio_files(code):
        if force or not Path(str(audio) + ".json").exists():
            log(f"transcribing {audio.name} with Whisper {model}…")
            r = transcribe_file(code, audio, model)
            log(f"  {r['duration_sec']:.0f}s of audio in {r['elapsed_sec']:.0f}s, {len(r['segments'])} segments")
    return build_transcript(code, log)


# ---------------------------------------------------------------- structured notes

SYSTEM_PROMPT = """You turn an automatically transcribed conference session into concise, accurate study notes for an engineer who works on infrastructure, AI, data, and DevOps.

The transcript comes from speech recognition, so expect misheard words, especially AWS service and product names. Use the session metadata to correct obvious mishearings; mark anything you are still unsure of with "(?)". Only include what was actually said: do not add facts, numbers, or recommendations from your own knowledge. Where the transcript is garbled or a passage is missing, say so briefly rather than guessing. Attribute audience questions as "Audience:". If the attendee's own notes are provided, treat them as more reliable than the transcript and fold them in. If there is no transcript (the recording failed or wasn't allowed), build the notes from the attendee's notes alone: organize and clarify them, keep their meaning, and don't pad them with outside knowledge; skip timestamps unless the attendee wrote them.

Write Markdown with these sections, leaving out any that would be empty:

## TL;DR
3-5 bullets: the most important takeaways.

## Key ideas
Bullets, each a short explanation (1-2 sentences) of an idea, technique, or argument from the talk.

## Architecture & patterns
Designs, diagrams, or flows the speaker described, written so they could be redrawn.

## AWS services & features
A table with columns: Service | What was said | New or announced?

## Numbers & limits
Concrete figures (latency, cost, scale, quotas, percentages) with their context.

## Q&A highlights
The most useful audience questions and answers.

## Follow-ups for me
Concrete next steps worth trying or reading, based on what was said.

## Resources mentioned
Repos, docs, blog posts, other session codes, or tools named in the talk.

After key points, add the transcript timestamp in brackets, like [12:34], so the reader can jump back to that part of the recording. Aim for roughly 500-900 words; go longer only if the session is unusually dense."""


def build_prompt(code: str) -> str:
    d = session_dir(code)
    transcript = d / "transcript.md"
    own_section = my_notes(code).strip()
    if not transcript.exists() and not own_section:
        raise FileNotFoundError(f"nothing to summarize for {code}: no transcript and no notes under '{MY_NOTES_HEADER}'")
    s = sessions().get(code, {})
    meta = {k: s.get(k) for k in ("code", "title", "type", "level", "day", "start", "end", "venue", "room", "speakers", "services", "topics", "aoi", "abstract")}
    return (
        "<session_metadata>\n" + json.dumps(meta, indent=1, ensure_ascii=False) + "\n</session_metadata>\n\n"
        + (f"<attendee_notes>\n{own_section}\n</attendee_notes>\n\n" if own_section else "")
        + ("<transcript>\n" + transcript.read_text() + "\n</transcript>\n\n" if transcript.exists()
           else "There is no transcript for this session; the attendee's notes are the only source.\n\n")
        + "Write the study notes for this session."
    )


def _summarize_api(prompt: str) -> str:
    import anthropic

    client = anthropic.Anthropic()
    try:
        # Server-side fallback re-runs the request on another model if this one declines.
        with client.beta.messages.stream(
            model=CLAUDE_MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium"},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            msg = stream.get_final_message()
    except anthropic.AuthenticationError as e:
        raise RuntimeError("Claude API rejected the credentials (check ANTHROPIC_API_KEY)") from e
    except anthropic.RateLimitError as e:
        raise RuntimeError("Claude API rate limit hit; try again in a minute") from e
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Claude API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise RuntimeError("could not reach the Claude API (network)") from e
    if msg.stop_reason == "refusal":
        raise RuntimeError("Claude declined to summarize this transcript")
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    if msg.stop_reason == "max_tokens":
        text += "\n\n_(cut off: output limit reached)_"
    return text


def _summarize_claude_cli(prompt: str) -> str:
    cmd = ["claude", "-p", "--model", "opus", "--output-format", "text", "--tools", "",
           "--no-session-persistence", "--system-prompt", SYSTEM_PROMPT]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=900)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"`claude -p` failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def pick_backend(requested: str = "auto") -> str:
    if requested != "auto":
        return requested
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "api"
    if shutil.which("claude"):
        return "claude"
    return "prompt"


def summarize(code: str, backend: str = "auto", log=print) -> Path:
    prompt = build_prompt(code)
    d = session_dir(code)
    backend = pick_backend(backend)
    if backend == "prompt":
        out = d / "summary.prompt.md"
        out.write_text(f"<!-- system prompt -->\n{SYSTEM_PROMPT}\n\n<!-- user message -->\n{prompt}\n")
        log(f"no Claude access configured; wrote the prompt to {out} (paste it into Claude)")
        return out
    log(f"summarizing {code} with Claude ({'API' if backend == 'api' else 'claude CLI'})…")
    text = _summarize_api(prompt) if backend == "api" else _summarize_claude_cli(prompt)
    _backup_if_edited(code, "summary", log)
    s = sessions().get(code, {})
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    out = d / "summary.md"
    src = "the transcript" + (" and your notes" if my_notes(code).strip() else "") if (d / "transcript.md").exists() else "your notes"
    out.write_text(f"# {code} — {s.get('title', '')}\n\n_Generated {stamp} from {src}; verify before relying on it._\n\n{text}\n")
    log(f"wrote {out}")
    return out


# ---------------------------------------------------------------- CLI


def _plan_codes() -> list[str]:
    if not PLAN_JSON.exists():
        return []
    plan = json.loads(PLAN_JSON.read_text()).get("plan", {})
    by_id = {r["id"]: r["code"] for r in sessions().values()}
    return sorted({by_id[i] for i in plan if i in by_id})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create notes.md for every picked session")
    p = sub.add_parser("import", help="copy recordings in, then transcribe")
    p.add_argument("code"); p.add_argument("files", nargs="+", type=Path)
    p.add_argument("--model", default=DEFAULT_WHISPER); p.add_argument("--no-transcribe", action="store_true")
    p = sub.add_parser("transcribe"); p.add_argument("code"); p.add_argument("--model", default=DEFAULT_WHISPER); p.add_argument("--force", action="store_true")
    p = sub.add_parser("summarize"); p.add_argument("code"); p.add_argument("--backend", choices=["auto", "api", "claude", "prompt"], default="auto")
    sub.add_parser("status")
    a = ap.parse_args()
    log = lambda m: print(m, file=sys.stderr)  # noqa: E731
    try:
        if a.cmd == "init":
            codes = _plan_codes()
            for c in codes:
                ensure_note(c)
            log(f"{len(codes)} note files under {NOTES_DIR}/" if codes else "no picks in data/plan.json yet")
        elif a.cmd == "import":
            code = a.code.upper(); d = ensure_note(code)
            for f in a.files:
                if f.suffix.lower() not in AUDIO_EXT:
                    sys.exit(f"{f}: unsupported audio type")
                ts = datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y%m%d-%H%M%S")
                dest = d / f"audio-{ts}{f.suffix.lower()}"
                shutil.copy2(f, dest); log(f"imported {f} -> {dest}")
            if not a.no_transcribe:
                transcribe(code, a.model, log=log)
        elif a.cmd == "transcribe":
            p = transcribe(a.code.upper(), a.model, a.force, log=log)
            log(f"wrote {p}" if p else "no recordings found")
        elif a.cmd == "summarize":
            summarize(a.code.upper(), a.backend, log=log)
        elif a.cmd == "status":
            for code, st in all_status().items():
                n = len(st["audio"]); t = sum(x["transcribed"] for x in st["audio"])
                log(f"{code:14} audio {n} (transcribed {t})  transcript {'✓' if st['transcript'] else '-'}  summary {'✓' if st['summary'] else '-'}")
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        sys.exit(str(e))
