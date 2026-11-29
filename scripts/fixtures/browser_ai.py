#!/usr/bin/env python3
"""Fixtures for the browser_ai template (ADR-0056): records as the browser extension's
receiver stores them, built through the receiver's own models (`app/ingest/browser.py`),
so every line is one the receiver would write. Some inputs carry a `text` or `title` key,
which the models drop, as they would at the receiver.

    cd backend && uv run python ../scripts/fixtures/browser_ai.py

Synthetic only: example.com people, invented device names and token ids, RFC 5737
addresses, AI hosts from the catalog.
"""

from __future__ import annotations

import json
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.ingest.browser import line, parse  # noqa: E402

FIX = ROOT / "backend" / "tests" / "fixtures" / "logs" / "browser_ai"
START = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
PEOPLE = ["alice", "bob", "carol", "dave", "erin"]
HOSTS = ["chatgpt.com", "claude.ai", "gemini.google.com", "copilot.microsoft.com", "perplexity.ai"]
FILES = [
    ("q3-plan.pdf", 48_213),
    ("notes.docx", 12_040),
    ("export.csv", 230_500),
    ("logo.png", 9_812),
]
ACTIVITY = {"visit": 2, "prompt": 1, "upload": 1, "paste": 1}


def iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> None:
    rng = random.Random(56)
    out: list[str] = []
    expected: list[dict[str, object]] = []
    for i in range(60):
        n = rng.randrange(len(PEOPLE))
        person, device = PEOPLE[n], f"ws-{40 + n:04d}"
        t = START + timedelta(minutes=3 * i)
        kind = ["visit", "prompt", "upload", "paste"][i % 4]
        rec: dict[str, object] = {
            "kind": kind,
            "time": iso(t),
            "host": rng.choice(HOSTS) + ("/c/8f2e?model=x" if i % 7 == 0 else ""),
            "extension_version": "1.0.0",
        }
        if i % 9 != 4:  # some reports name no one: no account shown, no policy value
            rec["account"] = f"{person}@example.com"
            rec["device"] = device
        if kind == "visit":
            secs = rng.randrange(60, 1800)
            rec |= {"start": iso(t - timedelta(seconds=secs)), "end": iso(t),
                    "active_seconds": rng.randrange(10, secs), "title": "Planning chat"}  # fmt: skip
        elif kind == "upload":
            files = rng.sample(FILES, rng.randrange(1, 3))
            rec |= {"count": len(files), "total_bytes": sum(s for _, s in files),
                    "files": [{"name": f, "size": s, "content": "never kept"} for f, s in files]}  # fmt: skip
        else:
            rec |= {"count": rng.randrange(1, 6), "total_chars": rng.randrange(20, 4000),
                    "text": "never kept"}  # fmt: skip
        (record,) = parse(json.dumps({"records": [rec]}).encode()).records
        client = f"192.0.2.{10 + n}"
        text = line(record, client, f"5b1f0c2e-0000-4000-8000-{n + 1:012d}").decode().rstrip("\n")
        out.append(text)
        row: dict[str, object] = {
            "parse_status": "ok",
            "class_uid": 6003,
            "message": f"browser.{kind}",
            "activity_id": ACTIVITY[kind],
            "dst_endpoint_hostname": record.host,
            "src_endpoint_ip": client,
        }
        if record.account:
            row |= {"actor_user_name": record.account, "device_hostname": device}
        expected.append(row)
    FIX.mkdir(parents=True, exist_ok=True)
    (FIX / "sample.log").write_text("\n".join(out) + "\n")
    (FIX / "expected.jsonl").write_text(
        "\n".join(json.dumps(e, sort_keys=True) for e in expected[:10]) + "\n"
    )
    head = '{"event":"browser.visit","time":"'
    bad = [
        head
        + '2026-11-23T09:00:00Z","host":"'
        + "a" * 9000
        + '.example.com","account":"'
        + "b" * 3000
        + '"}',
        head + 'not a time","host":"claude.ai","active_seconds":"many"}',
        head + '2026-11-23T09:00:00Z","host":["a","list"],"account":{"an":"object"},"files":7}',
        '{"event":"browser.upload","time":"2026-11-23T09:00:00Z","files":[{"name":null,"size":-1}]}',
        '{"event":"browser.paste","time":null,"host":null}',
        "\x00\xff garbage " * 1200,
        head + '2026-11-23T09:00:00Z","host":"chatgpt.',
    ]
    (FIX / "pathological.log").write_text("\n".join(bad) + "\n")


if __name__ == "__main__":
    main()
