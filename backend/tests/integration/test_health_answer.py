"""Health's answer stays as it was when its hourly read moved to `app.search.volume`
(ADR-0058 PR 3): the volume, gaps, baseline, usual day, and each source's condition, as an
Admin and as an Analyst, equal what `origin/main` answered before the move.

`tests/fixtures/health/overview_answer.json` holds that answer (see its README). The lab
has a steady source with one 5-hour silence and one busy hour, one with two 5-hour silences
on one day (Health's share rule lists neither), one silent since 20:00, and one under a
day old."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.ingest.writer import LakeWriter
from tests.integration.test_schedules import _lake_rows, make_lab

ANSWER = Path(__file__).parent.parent / "fixtures" / "health" / "overview_answer.json"
KEYS = (
    "generated_at",
    "hours",
    "volume",
    "events_24h",
    "history_days",
    "events_compared_24h",
    "events_usual_24h",
    "new_sources",
    "source_summary",
)


def _hourly(source: str, first: datetime, hours: range, n: Any) -> list[dict[str, Any]]:
    """`n(h)` events in each hour `first + h` (none when it gives 0)."""
    at = [(first + timedelta(hours=h), n(h)) for h in hours]
    return [r for when, k in at if k for r in _lake_rows(source, "generic_syslog", when, k)]


def health_answer(tmp_path: Path) -> dict[str, Any]:
    lab = make_lab(tmp_path)
    app = lab["app"]
    app.state.overview._clock = lab["clock"]
    first = datetime.fromisoformat(lab["admin"].get("/api/overview").json()["hours"][0])
    week = range(-24 * 8, 23)  # every complete hour, and 8 days before for the baseline
    rows = (
        _hourly("fw_steady", first, week, lambda h: 0 if 9 <= h < 14 else 30 if h == 18 else 3)
        + _hourly("fw_twice", first, week, lambda h: 0 if 3 <= h < 8 or 12 <= h < 17 else 3)
        + _hourly("fw_stopped", first, week, lambda h: 3 if h < 20 else 0)
        + _hourly("fw_new", first, range(-6, 23), lambda h: 2)
    )
    LakeWriter(app.state.engine._lake).write(rows)
    out: dict[str, Any] = {}
    for who in ("admin", "ana"):
        app.state.overview._cache.clear()
        o = lab[who].get("/api/overview").json()
        out[who] = {k: o[k] for k in KEYS} | {
            "conditions": [
                [s["source_id"], s["condition"], s["problem"], s["idle"]] for s in o["sources"]
            ]
        }
    return out


def test_health_answers_as_before_the_hourly_read_moved(tmp_path: Path) -> None:
    assert health_answer(tmp_path) == json.loads(ANSWER.read_text())
