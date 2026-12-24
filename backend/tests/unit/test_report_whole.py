"""Whole months only, judged by what retention really removed (ADR-0058 decision row 3,
numbers row 14, open point O6): every source's mark no later than the UTC day that holds
24 hours before the month (or the day it was added, when later), and the reason a month
is not whole, for the notice."""

import json
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path

from app.core import clock
from app.ingest.retention import RetentionJob, record
from app.ingest.sources import SourceConfig, SourceStore
from app.meta.db import MetaDB
from app.search.report import MIN_DAYS, NotWhole, keeps_too_few, month, whole


def _store(tmp_path: Path, **days: int) -> SourceStore:
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    store = SourceStore(MetaDB(tmp_path / "meta.sqlite"), [logs])
    for source_id, keep in days.items():
        (logs / f"{source_id}.log").touch()
        path = str(logs / f"{source_id}.log")
        store.add(SourceConfig(source_id=source_id, format="json", path=path, retention_days=keep))
    _added(store, "2026-06-01T00:00:00+00:00", *days)
    return store


def _added(store: SourceStore, at: str, *source_ids: str) -> None:
    with store._meta.connect() as con:
        for source_id in source_ids:
            con.execute("UPDATE sources SET created_at = ? WHERE source_id = ?", (at, source_id))


def _days(lake: Path, source_id: str, first: date, last: date) -> None:
    day = first
    while day <= last:
        folder = lake / f"source={source_id}" / f"day={day.isoformat()}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "part-0.parquet").write_bytes(b"x")
        day += timedelta(days=1)


def _runs(store: SourceStore, lake: Path, first: date, last: date) -> None:
    """The daily retention job on each day from `first` to `last`, at that day's settings."""
    day = first
    while day <= last:
        RetentionJob(
            lake, store.retention_days(), today=lambda d=day: d, mark=partial(record, store._meta)
        ).run()
        day += timedelta(days=1)


def _raised(meta: MetaDB, source_id: str, at: datetime, before: int, after: int) -> None:
    """The audit row the Sources page writes for a retention change, at `at`."""
    detail = json.dumps({"source_id": source_id, "from": before, "to": after})
    with meta.connect() as con:
        con.execute(
            "INSERT INTO audit_log (ts, user_id, action, outcome, detail)"
            " VALUES (?, 'u-admin', 'source.retention_change', 'success', ?)",
            (at.isoformat(), detail),
        )


def test_thirty_days_never_keep_a_31_day_month_and_the_source_is_named(tmp_path: Path) -> None:
    store = _store(tmp_path, fw=30, dc=40)
    lake = tmp_path / "lake"
    for source_id in ("fw", "dc"):
        _days(lake, source_id, date(2026, 9, 1), date(2026, 11, 2))
    _runs(store, lake, date(2026, 10, 25), date(2026, 11, 2))
    clock.pin(datetime(2026, 11, 2, 16, tzinfo=UTC))
    assert whole(store._meta, ["dc", "fw"], store, month("UTC", 2026, 10)) == [
        NotWhole("fw", "keeps_fewer", days=30, kept_from=date(2026, 10, 3))
    ]
    assert keeps_too_few({"fw": 30, "dc": 40, "lin": MIN_DAYS}) == ["fw"]
    assert MIN_DAYS == 38


def test_raised_to_38_on_november_3_is_refused_for_october_and_allowed_for_november(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, fw=30)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 9, 1), date(2026, 12, 2))
    _runs(store, lake, date(2026, 10, 25), date(2026, 11, 3))  # October 1 to 3 removed
    raised = datetime(2026, 11, 3, 10, 15, tzinfo=UTC)
    store.set_retention("fw", 38)
    _raised(store._meta, "fw", raised, 30, 38)
    _runs(store, lake, date(2026, 11, 4), date(2026, 11, 4))
    clock.pin(datetime(2026, 11, 4, 9, tzinfo=UTC))
    october = month("UTC", 2026, 10)
    assert whole(store._meta, ["fw"], store, october) == [
        NotWhole("fw", "raised_late", days=38, kept_from=date(2026, 10, 4), raised_on=raised)
    ]
    _runs(store, lake, date(2026, 11, 5), date(2026, 12, 2))
    clock.pin(datetime(2026, 12, 2, 16, tzinfo=UTC))
    assert whole(store._meta, ["fw"], store, month("UTC", 2026, 11)) == []
    # Still the 30 days that removed it, however long ago: the raise is the reason.
    assert whole(store._meta, ["fw"], store, october) == [
        NotWhole("fw", "raised_late", days=38, kept_from=date(2026, 10, 25), raised_on=raised)
    ]


def test_the_raise_named_is_the_one_after_the_removal_not_the_newest(tmp_path: Path) -> None:
    store = _store(tmp_path, fw=20)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 8, 1), date(2026, 11, 12))
    _raised(store._meta, "fw", datetime(2026, 9, 1, 8, tzinfo=UTC), 10, 20)  # long before
    _runs(store, lake, date(2026, 10, 20), date(2026, 10, 25))  # September 30 gone on the 21st
    store.set_retention("fw", 40)
    matters = datetime(2026, 10, 25, 11, tzinfo=UTC)
    _raised(store._meta, "fw", matters, 20, 40)
    _runs(store, lake, date(2026, 10, 26), date(2026, 11, 9))
    store.set_retention("fw", 50)
    _raised(store._meta, "fw", datetime(2026, 11, 10, 9, tzinfo=UTC), 40, 50)  # the newest
    _runs(store, lake, date(2026, 11, 10), date(2026, 11, 12))
    clock.pin(datetime(2026, 11, 12, 9, tzinfo=UTC))
    assert whole(store._meta, ["fw"], store, month("UTC", 2026, 10)) == [
        NotWhole("fw", "raised_late", days=50, kept_from=date(2026, 10, 5), raised_on=matters)
    ]


def test_a_mark_no_shorter_setting_explains_has_the_plain_reason(tmp_path: Path) -> None:
    """D298: a first mark after the upgrade starts at the held days, so a day with no folder
    makes it later than the truth. Nothing shorter removed October's first days, so the
    notice names no raise, though the source was raised once, long before."""
    store = _store(tmp_path, fw=60)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 9, 1), date(2026, 10, 4))
    _days(lake, "fw", date(2026, 10, 6), date(2026, 11, 2))  # nothing on October 5
    _raised(store._meta, "fw", datetime(2026, 8, 1, tzinfo=UTC), 30, 60)
    _runs(store, lake, date(2026, 11, 2), date(2026, 11, 2))
    clock.pin(datetime(2026, 11, 2, 16, tzinfo=UTC))
    assert whole(store._meta, ["fw"], store, month("UTC", 2026, 10)) == [
        NotWhole("fw", "not_kept", days=60, kept_from=date(2026, 10, 6))
    ]


def test_a_source_with_no_mark_yet_is_not_whole(tmp_path: Path) -> None:
    """Between the upgrade and the first retention run nothing says what was removed:
    fail closed, checked again after the next cleanup run (O6)."""
    store = _store(tmp_path, fw=60)
    clock.pin(datetime(2026, 11, 2, 16, tzinfo=UTC))
    assert whole(store._meta, ["fw"], store, month("UTC", 2026, 10)) == [
        NotWhole("fw", "no_mark", days=60)
    ]


def test_the_mark_passing_the_needed_day_refuses_from_that_day(tmp_path: Path) -> None:
    """At +02:00 October starts at 22:00 UTC on September 30, so the check needs September
    29 (the UTC day of 24 hours before): at 38 days that is kept until November 6."""
    store = _store(tmp_path, fw=38)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 9, 1), date(2026, 11, 7))
    october = month("Etc/GMT-2", 2026, 10)
    for day, refused in [(2, []), (6, []), (7, ["not_kept"])]:
        _runs(store, lake, date(2026, 11, day), date(2026, 11, day))
        clock.pin(datetime(2026, 11, day, 16, tzinfo=UTC))
        assert [n.reason for n in whole(store._meta, ["fw"], store, october)] == refused


def test_a_source_added_in_the_month_is_judged_from_the_day_it_was_added(tmp_path: Path) -> None:
    store = _store(tmp_path, fw=38, new=38)
    _added(store, "2026-10-14T09:30:00+00:00", "new")
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 9, 1), date(2026, 11, 2))
    _days(lake, "new", date(2026, 10, 14), date(2026, 11, 2))
    _runs(store, lake, date(2026, 11, 2), date(2026, 11, 2))
    clock.pin(datetime(2026, 11, 2, 16, tzinfo=UTC))
    assert whole(store._meta, ["fw", "new"], store, month("UTC", 2026, 10)) == []


def test_a_source_added_late_in_a_day_is_whole_from_that_day(tmp_path: Path) -> None:
    """D298 amended: added at 23:30 UTC on November 30, first event at 00:10 on December 1,
    so December is whole although the folder holds no November day."""
    store = _store(tmp_path, fw=60)
    _added(store, "2026-11-30T23:30:00+00:00", "fw")
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 12, 1), date(2026, 12, 31))
    _runs(store, lake, date(2026, 12, 1), date(2026, 12, 31))
    clock.pin(datetime(2027, 1, 1, 16, tzinfo=UTC))
    assert whole(store._meta, ["fw"], store, month("UTC", 2026, 12)) == []
