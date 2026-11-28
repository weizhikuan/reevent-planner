"""Crawl the AWS re:Invent 2026 session catalog (RainFocus) into JSON + CSV."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import ssl
import time
from pathlib import Path
from typing import Any

import httpx
import truststore

CATALOG_PAGE = "https://registration.awsevents.com/flow/awsevents/reinvent2026/eventcatalog/page/eventcatalog"
# The catalog page's widget calls this RainFocus API. The profile/widget IDs are
# public values the page sends from every visitor's browser (see /api/widgetConfig).
SESSIONS_URL = "https://catalog.awsevents.com/api/sessions"
RF_API_PROFILE_ID = "mSEPBdEOSHwzxJwd7H8MfSWVylSYQsS4"
RF_WIDGET_ID = "nbNFIlUhukEGI22KvPEwpPdWgK6FoPsi"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def make_client() -> httpx.Client:
    return httpx.Client(
        headers={
            "User-Agent": UA,
            "Referer": "https://registration.awsevents.com/",
            "Origin": "https://registration.awsevents.com",
            "rfApiProfileId": RF_API_PROFILE_ID,
            "rfWidgetId": RF_WIDGET_ID,
        },
        follow_redirects=True,
        # Use the OS trust store so corporate TLS proxies work.
        verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
        timeout=60,
    )


def search(client: httpx.Client, *, from_: int, size: int) -> dict[str, Any]:
    data = {"type": "session", "browserTimezone": "America/Los_Angeles", "from": str(from_), "size": str(size)}
    for attempt in range(4):
        r = client.post(SESSIONS_URL, data=data)
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(2**attempt)
            continue
        r.raise_for_status()
        body = r.json()
        if str(body.get("responseCode", "0")) != "0":
            raise RuntimeError(f"search failed: {json.dumps(body)[:500]}")
        return body
    r.raise_for_status()
    raise RuntimeError("unreachable")


def extract_items(body: dict[str, Any]) -> tuple[list[dict], int | None]:
    """Return (items, total) from a RainFocus search response."""
    sections = body.get("sectionList") or []
    if sections:
        items: list[dict] = []
        total = 0
        for sec in sections:
            items.extend(sec.get("items") or [])
            total += int(sec.get("total") or sec.get("numItems") or 0)
        return items, total or None
    items = body.get("items") or []
    total = body.get("totalSearchItems") or body.get("total")
    return items, int(total) if total is not None else None


def crawl(page_size: int, delay: float) -> list[dict]:
    sessions: dict[str, dict] = {}
    client = make_client()
    try:
        from_ = 0
        total = None
        while True:
            body = search(client, from_=from_, size=page_size)
            items, t = extract_items(body)
            total = total or t
            if not items:
                break
            for it in items:
                key = it.get("sessionID") or it.get("sessionId") or it.get("code") or json.dumps(it, sort_keys=True)
                sessions[key] = it
            from_ += len(items)
            print(f"fetched {len(sessions)}/{total or '?'}", file=sys.stderr)
            if total is not None and from_ >= total:
                break
            time.sleep(delay)
    finally:
        client.close()
    return list(sessions.values())


# ---------- flattening ----------

def _join(values: list[str]) -> str:
    return "; ".join(v for v in dict.fromkeys(values) if v)


def _attributes(s: dict) -> dict[str, str]:
    """Collect attribute name -> joined values (topic, level, area of interest, ...)."""
    out: dict[str, list[str]] = {}
    for av in s.get("attributevalues") or s.get("attributeValues") or []:
        name = av.get("attribute") or av.get("attributeName") or av.get("attribute_id")
        val = av.get("value") or av.get("attributeValue")
        if name and val:
            out.setdefault(str(name), []).append(str(val))
    # Some catalogs expose attributes as a dict of lists of {value: ...}
    attrs = s.get("attributes")
    if isinstance(attrs, dict):
        for name, vals in attrs.items():
            vals = vals if isinstance(vals, list) else [vals]
            for v in vals:
                val = v.get("value") or v.get("name") if isinstance(v, dict) else v
                if val:
                    out.setdefault(str(name), []).append(str(val))
    return {k: _join(v) for k, v in out.items()}


def _times(s: dict) -> list[dict]:
    return s.get("times") or s.get("sessionTimes") or []


def _speakers(s: dict) -> str:
    people = []
    for p in s.get("participants") or s.get("speakers") or []:
        name = p.get("fullName") or " ".join(
            x for x in (p.get("preferredFirstname") or p.get("firstName"), p.get("lastName")) if x
        )
        extra = ", ".join(x for x in (p.get("jobTitle"), p.get("companyName")) if x)
        people.append(f"{name} ({extra})" if extra else name)
    return _join(people)


# Attributes that are internal flags or duplicate a base column.
DROP_ATTRS = {"Embargo Session?", "Hide Speakers?", "Type", "Day", "Time"}

BASE_FIELDS = [
    "code", "title", "type", "level", "date", "start", "end", "room",
    "length_min", "speakers", "abstract", "url",
]


def flatten(s: dict) -> dict[str, str]:
    times = _times(s)
    t0 = times[0] if times else {}
    attrs = _attributes(s)
    code = s.get("code") or ""
    row = {
        "code": code,
        "title": s.get("title") or s.get("name") or "",
        "type": s.get("type") or attrs.pop("Session Type", ""),
        "level": attrs.pop("Level", ""),
        "date": _join([" ".join(x for x in (t.get("date"), t.get("dayName")) if x) for t in times]),
        "start": t0.get("startTime") or "",
        "end": t0.get("endTime") or "",
        "room": _join([t.get("room") or t.get("roomName") or "" for t in times]),
        "length_min": str(s.get("length") or t0.get("length") or ""),
        "speakers": _speakers(s),
        "abstract": " ".join((s.get("abstract") or s.get("description") or "").split()),
        "url": f"{CATALOG_PAGE}?search={code}" if code else "",
    }
    for noise in DROP_ATTRS:
        attrs.pop(noise, None)
    row.update(attrs)
    return row


def write_outputs(sessions: list[dict], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "sessions.json").write_text(json.dumps(sessions, indent=2, ensure_ascii=False))

    rows = [flatten(s) for s in sessions]
    rows.sort(key=lambda r: (r["date"], r["start"], r["code"]))
    extra = sorted({k for r in rows for k in r} - set(BASE_FIELDS))
    with (out_dir / "sessions.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=BASE_FIELDS + extra, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-o", "--out", type=Path, default=Path("data"), help="output dir (default: data)")
    ap.add_argument("--page-size", type=int, default=50)
    ap.add_argument("--delay", type=float, default=0.5, help="seconds between requests")
    ap.add_argument("--from-json", type=Path, help="re-flatten an existing sessions.json, no network")
    args = ap.parse_args()

    if args.from_json:
        sessions = json.loads(args.from_json.read_text())
    else:
        sessions = crawl(args.page_size, args.delay)
    write_outputs(sessions, args.out)
    print(f"wrote {len(sessions)} sessions to {args.out}/sessions.{{json,csv}}", file=sys.stderr)
