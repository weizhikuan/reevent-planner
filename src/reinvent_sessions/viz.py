"""Build a self-contained HTML explorer (data/sessions.html) from data/sessions.json."""

from __future__ import annotations

import argparse
import json
import re
import sys
from importlib import resources
from pathlib import Path

# Interest domains. A session can belong to several; anything unmatched is "Other".
DOMAIN_RULES: dict[str, dict[str, set[str]]] = {
    "AI": {
        "topics": {"Artificial Intelligence"},
        "aoi": {"Agentic AI", "Generative AI", "Machine Learning", "Responsible AI"},
        "prefix": {"AIM"},
    },
    "Data": {
        "topics": {"Analytics", "Databases", "Storage"},
        "aoi": {"Business Intelligence", "Data Protection"},
        "prefix": {"ANT", "DAT", "STG"},
    },
    "DevOps": {
        "topics": {"Developer Tools", "Cloud Operations", "Containers", "Serverless"},
        "aoi": {
            "DevOps", "DevSecOps", "Automation", "Monitoring & Observability",
            "Kubernetes", "Lambda-Based Applications", "Event-Driven Architecture",
        },
        "prefix": {"DVT", "COP", "CNS", "SVS", "CON"},
    },
    "Infra": {
        "topics": {
            "Compute", "Networking & Content Delivery", "Architecture",
            "Hybrid Cloud & Multicloud", "Open Source",
        },
        "aoi": {"Global Infrastructure", "Resilience", "Edge Computing", "Well-Architected Framework"},
        "prefix": {"CMP", "NET", "ARC", "HMC", "OPN"},
    },
}


def _attrs(s: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for av in s.get("attributevalues") or []:
        if av.get("attribute") and av.get("value"):
            out.setdefault(av["attribute"], []).append(av["value"])
    return out


def _speaker(p: dict) -> str:
    name = p.get("fullName") or " ".join(
        x for x in (p.get("globalFirstname") or p.get("firstName"), p.get("lastName")) if x
    )
    extra = ", ".join(x for x in (p.get("jobTitle") or p.get("globalJobtitle"), p.get("companyName") or p.get("globalCompany")) if x)
    return f"{name} ({extra})" if extra else name


def record(s: dict) -> dict:
    a = _attrs(s)
    t = (s.get("times") or [{}])[0]
    code = s.get("code") or ""
    prefix = re.match(r"[A-Z]+", code)
    prefix = prefix.group(0) if prefix else ""
    topics = a.get("Topic", [])
    aoi = a.get("Area of Interest", [])
    domains = [
        d for d, r in DOMAIN_RULES.items()
        if r["topics"] & set(topics) or r["aoi"] & set(aoi) or prefix in r["prefix"]
    ] or ["Other"]
    lvl = (a.get("Level") or [""])[0]
    m = re.match(r"(\d)00", lvl)
    room = t.get("room") or ""
    venue = (a.get("Venue") or [""])[0] or (room.split("|")[0].strip() if room else "") or "TBD"
    return {
        "id": s.get("sessionID") or code,
        "code": code,
        "title": s.get("title") or "",
        "type": s.get("type") or "",
        "level": int(m.group(1)) * 100 if m else 0,
        "day": t.get("date") or "",
        "start": t.get("startTime") or "",
        "end": t.get("endTime") or "",
        "len": int(t.get("length") or s.get("length") or 0),
        "venue": venue,
        "room": " | ".join(p.strip() for p in room.split("|")[1:]) if "|" in room else room,
        "topics": topics,
        "aoi": aoi,
        "services": a.get("Services", []),
        "roles": a.get("Role", []),
        "features": a.get("Features", []),
        "domains": domains,
        "speakers": [_speaker(p) for p in s.get("participants") or []],
        "abstract": " ".join((s.get("abstract") or "").split()),
        "walkup": bool(a.get("Walk up only session")),
        "newlaunch": bool(a.get("New launch sessions")),
    }


def build(src: Path, out: Path) -> int:
    sessions = json.loads(src.read_text())
    records = [record(s) for s in sessions]
    payload = json.dumps(records, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    template = resources.files(__package__).joinpath("viz_template.html").read_text()
    out.write_text(template.replace("/*__DATA__*/[]", payload))
    return len(records)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src", type=Path, default=Path("data/sessions.json"))
    ap.add_argument("-o", "--out", type=Path, default=Path("data/sessions.html"))
    args = ap.parse_args()
    n = build(args.src, args.out)
    print(f"wrote {n} sessions to {args.out}", file=sys.stderr)
