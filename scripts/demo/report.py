#!/usr/bin/env python3
"""A stored Monthly report for the demo, the smoke test, and the speed check (ADR-0058 O8).

The demo and the bench lakes hold the last days only, so no whole month can be generated
there. This stores `report.json` (a row generated once on the demo, see its README) as one
row of a data folder's meta.sqlite, at the fixed id `REPORT_ID`, so `/reports/<REPORT_ID>`
opens, with the sources in scope it was truly generated with: as for any report, only an
Admin or a reader of every one of them may open it (ADR-0058 row 12). It tests rendering and
the meta.sqlite read, not numbers. The sources it read are dated back to its month's start
where the demo added them later. Development only; standard library only.

    python3 scripts/demo/report.py data/demo/state
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

REPORT_ID = "5e1f0000-0000-4000-8000-000000000001"
STORED = Path(__file__).resolve().parent / "report.json"
KEPT = ("sources_in_scope", "figure_sources", "retention_marks", "compared_with")
INSERT = (
    "INSERT OR IGNORE INTO reports (report_id, month, timezone, author_id, generated_at,"
    " sources_in_scope, figure_sources, retention_marks, compared_with, template_version,"
    " figures, sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def seed(data: Path) -> str:
    """Stores the report in `data`'s meta.sqlite (the server has made its tables) once."""
    stored = json.loads(STORED.read_text(encoding="utf-8"))
    f = stored["figures"]
    text = json.dumps(f, separators=(",", ":"), ensure_ascii=False)
    con = sqlite3.connect(data / "meta.sqlite")
    try:
        with con:
            admin = con.execute(
                "SELECT user_id FROM users WHERE role = 'admin' ORDER BY created_at LIMIT 1"
            ).fetchone()
            digest = hashlib.sha256(text.encode()).hexdigest()
            author = admin[0] if admin else ""
            when = f["generated_at"]
            kept = [json.dumps(stored[k]) for k in KEPT]
            row = (REPORT_ID, stored["month"], f["timezone"], author, when, *kept,
                   stored["template_version"], text, digest)  # fmt: skip
            con.execute(INSERT, row)
            # The demo adds its sources when it loads, after the stored month; the stored
            # report was generated where they were set up before it. Date them back to the
            # month's start, so Reports judges last month over the same sources the stored
            # report read (as a real install would have them), not "no source set up".
            ids = stored["sources_in_scope"]
            con.execute(
                f"UPDATE sources SET created_at = ? WHERE created_at > ?"
                f" AND source_id IN ({', '.join('?' * len(ids))})",
                (f["start"], f["start"], *ids),
            )
    finally:
        con.close()
    return REPORT_ID


if __name__ == "__main__":
    print(f"/reports/{seed(Path(sys.argv[1]))}")
