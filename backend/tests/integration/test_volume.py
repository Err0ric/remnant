"""Events per source and hour (ADR-0058 numbers row 1): the read behind Health's 24 hours
and 7-day baseline, for any range, whole or an error."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.errors import QueryFailedError
from app.core.times import utc_of
from app.engine.duckdb import QueryEngine
from app.ingest.writer import LakeWriter
from app.search.volume import hourly
from tests.integration.test_schedules import _lake_rows, make_lab

START = datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture
def lab(tmp_path: Path) -> dict[str, Any]:
    out = make_lab(tmp_path)
    out["app"].state.overview._clock = out["clock"]
    return out


def _rows(source: str, at: datetime, n: int) -> list[dict[str, Any]]:
    return _lake_rows(source, "generic_syslog", at, n)  # n events from `at`, a minute apart


def test_hourly_equals_the_health_numbers_it_replaces(lab: dict[str, Any]) -> None:
    """Health's 24 hours are the shared read's hours, and every hour of the read is a plain
    count of the caller's events in that hour."""
    first = datetime.fromisoformat(lab["admin"].get("/api/overview").json()["hours"][0])
    steady = [r for h in range(-24 * 8, 23) for r in _rows("fw", first + timedelta(hours=h), 3)]
    LakeWriter(lab["app"].state.engine._lake).write(steady)
    lab["app"].state.overview._cache.clear()
    o = lab["admin"].get("/api/overview").json()
    now = datetime.fromisoformat(o["generated_at"])
    early = first - timedelta(days=7)
    rows, read = hourly(lab["app"].state.engine, None, early, now)
    assert read == ["fw", "lin_auth", "win_dc"]
    for v in o["volume"]:
        mine = {at: n for source, at, n in rows if source == v["source_id"]}
        assert [mine.get(first + timedelta(hours=i), 0) for i in range(24)] == v["counts"]
    sql = (
        "SELECT source_id, date_trunc('hour', coalesce(time, time_observed)) AS hour,"
        " count(*) FROM events GROUP BY 1, 2 ORDER BY 1, 2"
    )
    body = {"sql": sql, "start": early.isoformat(), "end": now.isoformat()}
    direct = lab["admin"].post("/api/query", json=body, headers=lab["h"]).json()["rows"]
    assert rows == [(r[0], utc_of(r[1]), r[2]) for r in direct]
    assert sum(n for source, _, n in rows if source == "fw") == 3 * (24 * 7 + 23)


def test_sources_times_hours_past_the_row_limit_lose_no_source(tmp_path: Path) -> None:
    """A row is one source with its hours, so a month of hours never meets the row limit:
    12 sources times 48 hours is 576 hours against a limit of 50 rows."""
    lake = tmp_path / "lake"
    sources = [f"src_{s:02d}" for s in range(12)]
    LakeWriter(lake).write(
        [r for s in sources for h in range(48) for r in _rows(s, START + timedelta(hours=h), 2)]
    )
    engine = QueryEngine(lake, default_limit=50, max_limit=50)
    rows, read = hourly(engine, None, START, START + timedelta(hours=48))
    assert len(rows) == 12 * 48 and read == sources
    assert rows == [(s, START + timedelta(hours=h), 2) for s in sources for h in range(48)]


def test_more_sources_than_the_default_row_limit_are_all_read(tmp_path: Path) -> None:
    """The read's LIMIT is the number of sources its scope reads, so the engine's default
    row limit (2 here, 10,000 on an install) never leaves the sources sorted last out. An
    answer still cut, past the engine's maximum, is an error, never part of the sources."""
    lake = tmp_path / "lake"
    LakeWriter(lake).write([r for s in ("a", "b", "c") for r in _rows(s, START, 1)])
    end = START + timedelta(hours=1)
    rows, read = hourly(QueryEngine(lake, default_limit=2), None, START, end)
    assert rows == [(s, START, 1) for s in ("a", "b", "c")] and read == ["a", "b", "c"]
    with pytest.raises(QueryFailedError):
        hourly(QueryEngine(lake, default_limit=2, max_limit=2), None, START, end)


def test_hours_run_from_start_up_to_next_on_the_callers_sources(tmp_path: Path) -> None:
    """`start <= hour < next`: an event at `next` belongs to the range after; a caller reads
    only the sources it is given."""
    lake = tmp_path / "lake"
    times = (
        START - timedelta(minutes=1),
        START,
        START + timedelta(hours=1, minutes=59),
        START + timedelta(hours=2),
    )
    LakeWriter(lake).write([r for at in times for r in _rows("fw", at, 1)])
    LakeWriter(lake).write(_rows("dns", START, 4))
    engine = QueryEngine(lake)
    end = START + timedelta(hours=2)
    rows, read = hourly(engine, ["fw"], START, end)
    assert rows == [("fw", START, 1), ("fw", START + timedelta(hours=1), 1)] and read == ["fw"]
    assert hourly(engine, ["dns"], START, end) == ([("dns", START, 4)], ["dns"])
    assert hourly(engine, [], START, end) == ([], [])
