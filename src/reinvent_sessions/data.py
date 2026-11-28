"""Lock/unlock the crawled catalog as a passphrase-encrypted snapshot safe to commit publicly.

  lock:   data/sessions.json  -> gzip -> age (scrypt passphrase) -> snapshots/sessions.json.gz.age
  unlock: snapshots/sessions.json.gz.age -> data/sessions.json, then rebuild CSV + HTML

The snapshot is a standard age file, so `age -d snapshots/sessions.json.gz.age | gunzip` also works.
The passphrase is read from REINVENT_DATA_PASSPHRASE if set, otherwise prompted for (never echoed).
"""

from __future__ import annotations

import argparse
import getpass
import gzip
import json
import os
import sys
from pathlib import Path

from pyrage import DecryptError, passphrase as age_pw

ENV_VAR = "REINVENT_DATA_PASSPHRASE"
DEFAULT_PLAIN = Path("data/sessions.json")
DEFAULT_SNAPSHOT = Path("snapshots/sessions.json.gz.age")
MIN_LEN = 12


def get_passphrase(confirm: bool) -> str:
    pw = os.environ.get(ENV_VAR)
    if pw:
        return pw
    if not sys.stdin.isatty():
        sys.exit(f"no terminal to prompt on; set {ENV_VAR} or run in an interactive shell")
    pw = getpass.getpass("Passphrase: ")
    if confirm:
        if len(pw) < MIN_LEN:
            sys.exit(f"passphrase too short (min {MIN_LEN} chars); a few random words works well")
        if getpass.getpass("Repeat passphrase: ") != pw:
            sys.exit("passphrases do not match")
    return pw


def decrypt_snapshot(path: Path, pw: str) -> bytes:
    try:
        return gzip.decompress(age_pw.decrypt(path.read_bytes(), pw))
    except DecryptError:
        sys.exit(f"wrong passphrase for {path} (or file is corrupt)")


def lock(plain: Path, snapshot: Path, force: bool) -> None:
    if not plain.exists():
        sys.exit(f"{plain} not found; run `uv run reinvent-sessions` first")
    data = plain.read_bytes()
    json.loads(data)  # refuse to lock something that isn't valid JSON
    pw = get_passphrase(confirm=not snapshot.exists())
    if snapshot.exists():
        # age output is randomized, so compare plaintexts to avoid committing an identical new blob.
        try:
            old = gzip.decompress(age_pw.decrypt(snapshot.read_bytes(), pw))
        except DecryptError:
            if not force:
                sys.exit(
                    f"passphrase does not open the existing {snapshot}.\n"
                    "If you meant to change the passphrase, re-run with --force."
                )
            old = None
        if old == data:
            print(f"{snapshot} already matches {plain}; nothing to do", file=sys.stderr)
            return
    blob = age_pw.encrypt(gzip.compress(data, compresslevel=9, mtime=0), pw)
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    tmp = snapshot.with_suffix(snapshot.suffix + ".tmp")
    tmp.write_bytes(blob)
    tmp.replace(snapshot)
    print(f"locked {plain} ({len(data) / 1e6:.1f} MB) -> {snapshot} ({len(blob) / 1e6:.1f} MB)", file=sys.stderr)


def unlock(plain: Path, snapshot: Path, force: bool, rebuild: bool) -> None:
    if not snapshot.exists():
        sys.exit(f"{snapshot} not found")
    data = decrypt_snapshot(snapshot, get_passphrase(confirm=False))
    if plain.exists() and plain.read_bytes() != data and not force:
        sys.exit(f"{plain} exists and differs from the snapshot; re-run with --force to overwrite it")
    plain.parent.mkdir(parents=True, exist_ok=True)
    plain.write_bytes(data)
    print(f"unlocked {snapshot} -> {plain} ({len(data) / 1e6:.1f} MB)", file=sys.stderr)
    if rebuild:
        from . import viz, write_outputs

        write_outputs(json.loads(data), plain.parent)
        n = viz.build(plain, plain.parent / "sessions.html")
        print(f"rebuilt {plain.parent}/sessions.csv and sessions.html ({n} sessions)", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["lock", "unlock"])
    ap.add_argument("--plain", type=Path, default=DEFAULT_PLAIN)
    ap.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    ap.add_argument("--force", action="store_true", help="lock: allow a new passphrase; unlock: overwrite plain file")
    ap.add_argument("--no-rebuild", action="store_true", help="unlock: skip rebuilding CSV/HTML")
    args = ap.parse_args()
    if args.action == "lock":
        lock(args.plain, args.snapshot, args.force)
    else:
        unlock(args.plain, args.snapshot, args.force, not args.no_rebuild)
