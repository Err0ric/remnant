"""Blind sources over a month (ADR-0058 numbers row 13, Tests "Blind sources"): one lake
with one source per case, read once through `volume.hourly` as the report reads it, and
each silence judged on the hours around it, clipped to the month."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.schema import COLUMN_NAMES
from app.core.times import utc
from app.engine.duckdb import QueryEngine, QueryScope
from app.ingest.sources import SourceConfig, SourceStore
from app.ingest.writer import LakeWriter
from app.meta.db import MetaDB
from app.search.report import Silence, blind_spans, month
from app.search.volume import hourly

OCT = month("UTC", 2026, 10)
H = timedelta(hours=1)
DAY = timedelta(days=1)


def at(day: int, hour: int = 0, mon: int = 10) -> datetime:
    return datetime(2026, mon, day, hour, tzinfo=UTC)


def _off(*spans: tuple[datetime, timedelta]) -> Callable[[datetime], bool]:
    """Sends every hour except inside the spans (start, length)."""
    return lambda h: not any(s <= h < s + n for s, n in spans)


def _whole(span: tuple[datetime, datetime]) -> Callable[[datetime], bool]:
    return lambda h: span[0] <= h < span[1]


# source id: (kind, quiet_ok_days, added, sends in hour h)
SOURCES: dict[str, tuple[str, int | None, datetime, Callable[[datetime], bool]]] = {
    "silent26": ("file", None, at(1, mon=6), _off((at(10), 26 * H))),
    "three90": (
        "file",
        None,
        at(1, mon=6),
        _off((at(3), 90 * H), (at(12), 90 * H), (at(22), 90 * H)),
    ),
    "two5": ("file", None, at(1, mon=6), _off((at(15, 2), 5 * H), (at(15, 12), 5 * H))),
    "ninety4ninety": ("file", None, at(1, mon=6), _off((at(5), 90 * H), (at(8, 22), 90 * H))),
    "late_start": ("file", None, at(1, mon=6), _off((at(28, mon=9), at(20) - at(28, mon=9)))),
    "none_in_month": ("file", None, at(1, mon=6), _off((OCT.start, OCT.next - OCT.start))),
    "nothing_at_all": ("file", None, at(1, mon=6), lambda h: False),
    "unjudged": ("file", None, at(31, 18), _whole((at(31, 18), at(31, 21)))),
    "server_events": ("otlp", None, at(1, mon=6), lambda h: False),
    "half": ("file", None, at(1, mon=6), lambda h: 8 <= h.hour < 20),
    "added_oct14": ("file", None, at(14, 10), lambda h: h >= at(14, 10)),
    # Added on October 14 with events from October 3 (a connector's backfill, a log file).
    "backfilled": ("file", None, at(14, 10), lambda h: h >= at(3)),
    "last_hours": ("file", None, at(1, mon=6), _off((at(31, 22), 2 * H))),
    "quiet3": ("otlp", 3, at(1, mon=6), _off((at(5), 2 * DAY), (at(15), 4 * DAY))),
}

CASES: dict[str, dict[str, Any]] = {
    # A fixture source silent for 26 hours (and a top risk: test_report_risks).
    "silent26": {"silences": [(at(10), at(11, 2), 26, True)], "events": 744 - 26},
    "three90": {
        "silences": [
            (at(3), at(6, 18), 90, True),
            (at(12), at(15, 18), 90, True),
            (at(22), at(25, 18), 90, True),
        ],
        "events": 744 - 270,
    },
    "two5": {
        "silences": [(at(15, 2), at(15, 7), 5, True), (at(15, 12), at(15, 17), 5, True)],
        "events": 734,
    },
    "ninety4ninety": {
        "silences": [(at(5), at(8, 18), 90, True), (at(8, 22), at(12, 16), 90, True)],
        "events": 744 - 180,
    },
    # Silent from September 28 to October 20: "sent nothing from the start of October".
    "late_start": {"silences": [(OCT.start, at(20), 19 * 24, True)], "events": 12 * 24},
    "none_in_month": {
        "silences": [(OCT.start, OCT.next, 744, True)],
        "events": 0,
        "sent_nothing": True,
    },
    # Nothing on either side to judge on: listed, said as the plain fact.
    "nothing_at_all": {
        "silences": [(OCT.start, OCT.next, 744, False)],
        "events": 0,
        "sent_nothing": True,
        "hours_with_events": 0,
    },
    "unjudged": {
        "silences": [(at(31, 21), OCT.next, 3, False)],
        "events": 3,
        "hours_with_events": 3,
        "added_in_month": True,
    },
    "server_events": {"silences": [], "events": 0, "quiet_is_normal": True},
    "half": {"silences": [], "events": 31 * 12},
    "added_oct14": {"silences": [], "events": 14 + 17 * 24, "added_in_month": True},
    # Every event of the month is counted, as Health counts it; silences are judged only
    # from the hour it was added, so the empty days before October 3 are no gap.
    "backfilled": {"silences": [], "events": 29 * 24, "added_in_month": True},
    # The month's last hour is a complete hour of silence.
    "last_hours": {"silences": [(at(31, 22), OCT.next, 2, True)], "events": 742},
    # Quiet is normal for 3 days: the 2-day silence is not a gap, the 4-day one is.
    "quiet3": {
        "silences": [(at(15), at(19), 96, True)],
        "events": 744 - 48 - 96,
        "quiet_ok_days": 3,  # stored, so the row can say shorter silences are not judged
    },
}


def _row(source: str, n: int, t: datetime) -> dict[str, Any]:
    row: dict[str, Any] = dict.fromkeys(COLUMN_NAMES)
    row.update(
        event_id=f"{source}-{n:05d}", source_id=source, template_id="generic_syslog",
        template_version="1", time=t, time_observed=t, raw="x", raw_bytes_invalid=False,
        parse_status="ok", classification="local_only", owner_id="system",
    )  # fmt: skip
    return row


@pytest.fixture(scope="module")
def spans(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    tmp: Path = tmp_path_factory.mktemp("blind")
    logs = tmp / "logs"
    logs.mkdir()
    store = SourceStore(MetaDB(tmp / "meta.sqlite"), [logs])
    rows = []
    for source_id, (kind, quiet_days, added, sends) in SOURCES.items():
        if kind == "file":
            (logs / f"{source_id}.log").touch()
            path = str(logs / f"{source_id}.log")
            config = SourceConfig(source_id=source_id, format="json", path=path)
        else:
            template = source_id if source_id == "server_events" else None
            config = SourceConfig(
                source_id=source_id, kind="otlp", format="json",
                template_id=template, quiet_ok_days=quiet_days,
            )  # fmt: skip
        store.add(config)
        with store._meta.connect() as con:
            con.execute(
                "UPDATE sources SET created_at = ? WHERE source_id = ?",
                (added.isoformat(), source_id),
            )
        h = at(25, mon=9)
        while h < at(5, mon=11):
            if sends(h):
                rows.append(_row(source_id, len(rows), h + timedelta(minutes=30)))
            h += H
    lake = tmp / "lake"
    LakeWriter(lake).write(rows)
    engine = QueryEngine(lake)
    result = blind_spans(engine, sorted(SOURCES), store, OCT)
    assert [s.source_id for s in result] == sorted(SOURCES)
    return {"engine": engine, **{s.source_id: s for s in result}}


@pytest.mark.parametrize("source_id", list(CASES))
def test_blind_sources_over_october(spans: dict[str, Any], source_id: str) -> None:
    want = CASES[source_id]
    got = spans[source_id]
    assert got.silences == [Silence(s, e, n, judged) for s, e, n, judged in want["silences"]]
    assert got.events == want["events"]
    assert got.sent_nothing == want.get("sent_nothing", False)
    assert got.hours_with_events == want.get("hours_with_events")
    assert got.added_in_month == want.get("added_in_month", False)
    assert got.quiet_is_normal == want.get("quiet_is_normal", False)
    assert got.quiet_ok_days == want.get("quiet_ok_days")


def test_every_source_has_a_case() -> None:
    assert set(CASES) == set(SOURCES)


def test_the_months_events_are_what_health_and_logs_count(spans: dict[str, Any]) -> None:
    """Events dated before the source was added are the month's too: the count is
    Health's hourly read and a plain count of the month on the caller's view (Logs)."""
    engine: QueryEngine = spans["engine"]
    for source_id in ("backfilled", "added_oct14", "silent26", "late_start"):
        rows, _ = hourly(engine, [source_id], utc(OCT.start), utc(OCT.next))
        scope = QueryScope([source_id], OCT.start, OCT.end)
        (logs,) = engine.run("SELECT count(*) FROM events", scope).rows[0]
        assert spans[source_id].events == sum(n for _, _, n in rows) == logs
