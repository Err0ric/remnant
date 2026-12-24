"""Retention records what it has removed (ADR-0058 numbers row 14, decision row 3, T102)."""

from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest

from app.core import clock
from app.ingest.integrity import IntegrityLedger
from app.ingest.maintenance import LakeMaintenance
from app.ingest.retention import RetentionJob, kept_from, record
from app.ingest.sources import SourceConfig, SourceStore
from app.meta.db import MetaDB


def _store(tmp_path: Path, **days: int) -> SourceStore:
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    store = SourceStore(MetaDB(tmp_path / "meta.sqlite"), [logs])
    for source_id, keep in days.items():
        (logs / f"{source_id}.log").touch()
        store.add(
            SourceConfig(
                source_id=source_id,
                format="json",
                path=str(logs / f"{source_id}.log"),
                retention_days=keep,
            )
        )
        # A fixed day after every run these tests make (`add` stamps the real clock), so the
        # added-day bound applies only where a test sets `created_at` itself (_added_at).
        _added_at(store, source_id, "2026-12-31T00:00:00+00:00")
    return store


def _days(lake: Path, source_id: str, first: date, last: date) -> None:
    day = first
    while day <= last:
        folder = lake / f"source={source_id}" / f"day={day.isoformat()}"
        folder.mkdir(parents=True)
        (folder / "part-0.parquet").write_bytes(b"x")
        day += timedelta(days=1)


def _kept(lake: Path, source_id: str) -> list[date]:
    return sorted(date.fromisoformat(p.name[4:]) for p in (lake / f"source={source_id}").iterdir())


def _run(store: SourceStore, lake: Path, today: date) -> None:
    meta = store._meta
    RetentionJob(
        lake,
        store.retention_days(),
        today=lambda: today,
        mark=partial(record, meta),
    ).run()


def test_the_mark_equals_what_the_job_deleted(tmp_path: Path) -> None:
    store = _store(tmp_path, app=30, idle=45)
    lake = tmp_path / "lake"
    _days(lake, "app", date(2026, 9, 20), date(2026, 11, 10))
    clock.pin(datetime(2026, 11, 10, 3, tzinfo=UTC))
    m = LakeMaintenance(lake, store, 30, 3600.0, 86_400.0)
    m.mark = partial(record, store._meta)
    m.apply_retention()
    mark = kept_from(store._meta, "app")
    assert mark == date(2026, 10, 11)
    assert _kept(lake, "app")[0] == mark  # every day before the mark is gone, the mark's day is not
    # A configured source with nothing in the lake holds no day before today.
    assert kept_from(store._meta, "idle") == date(2026, 11, 10)


def test_the_mark_never_moves_back_when_retention_is_raised(tmp_path: Path) -> None:
    store = _store(tmp_path, app=30)
    lake = tmp_path / "lake"
    _days(lake, "app", date(2026, 9, 1), date(2026, 11, 10))
    _run(store, lake, date(2026, 11, 10))
    assert kept_from(store._meta, "app") == date(2026, 10, 11)
    store.set_retention("app", 60)
    _run(store, lake, date(2026, 11, 11))
    assert kept_from(store._meta, "app") == date(2026, 10, 11)
    store.set_retention("app", 30)
    _run(store, lake, date(2026, 11, 20))
    assert kept_from(store._meta, "app") == date(2026, 10, 21)


@pytest.mark.parametrize(
    ("keep", "held_from", "today"),
    [
        # Raised from 30 to 38 days on November 3, before the upgrade: October 1 to 3 gone.
        (38, date(2026, 10, 4), date(2026, 11, 10)),
        # Went from 1 to 90 days on November 30, deleted, added again December 1 with 60.
        (60, date(2026, 11, 29), date(2026, 12, 1)),
        # Kept 90 days, deleted November 1, aged out on the 30-day default until added
        # again on November 5; the update ships December 5.
        (90, date(2026, 10, 6), date(2026, 12, 5)),
        # Added October 1 with 7 days, deleted November 20, added again that day with 90.
        (90, date(2026, 11, 13), date(2026, 12, 5)),
    ],
)
def test_the_first_mark_after_an_upgrade_is_the_oldest_day_still_held(
    tmp_path: Path, keep: int, held_from: date, today: date
) -> None:
    store = _store(tmp_path, fw=keep)
    lake = tmp_path / "lake"
    _days(lake, "fw", held_from, today)
    _run(store, lake, today)
    assert kept_from(store._meta, "fw") == held_from == _kept(lake, "fw")[0]
    _run(store, lake, today + timedelta(days=keep + 2))  # then the newest cutoff applied
    assert kept_from(store._meta, "fw") == today + timedelta(days=2)


@pytest.mark.parametrize(
    ("old", "expected"),
    [
        # fw kept 7 days (October 1 to November 12 removed), was raised to 90 days on
        # November 20, and events dated September 15 arrived on November 25.
        ((date(2026, 9, 15), date(2026, 9, 15)), date(2026, 11, 13)),
        # No backfill: October 10 to 20 held, then quiet days with no data until November
        # 13. The mark is later than the truth, the safe side.
        ((date(2026, 10, 10), date(2026, 10, 20)), date(2026, 11, 13)),
    ],
)
def test_a_first_mark_starts_after_the_last_gap_in_the_days_held(
    tmp_path: Path, old: tuple[date, date], expected: date
) -> None:
    store = _store(tmp_path, fw=90)
    lake = tmp_path / "lake"
    _days(lake, "fw", *old)
    _days(lake, "fw", date(2026, 11, 13), date(2026, 12, 5))
    _run(store, lake, date(2026, 12, 5))
    assert kept_from(store._meta, "fw") == expected


@pytest.mark.parametrize(
    "held",
    [
        # Collector stopped October 25, folder emptied, raised to 90 days on November 20,
        # then events dated September 15 arrived on November 25.
        [(date(2026, 9, 15), date(2026, 9, 15))],
        # One old day the integrity ledger kept, nothing since.
        [(date(2026, 10, 1), date(2026, 10, 1))],
        # Held up to three days ago only.
        [(date(2026, 11, 1), date(2026, 12, 2))],
    ],
)
def test_held_days_that_do_not_reach_the_run_give_the_runs_day(
    tmp_path: Path, held: list[tuple[date, date]]
) -> None:
    store = _store(tmp_path, fw=90)
    lake = tmp_path / "lake"
    for first, last in held:
        _days(lake, "fw", first, last)
    _run(store, lake, date(2026, 12, 5))
    assert kept_from(store._meta, "fw") == date(2026, 12, 5)


def test_a_future_day_never_sets_a_mark(tmp_path: Path) -> None:
    store = _store(tmp_path, fw=90)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 10, 1), date(2026, 12, 4))
    _days(lake, "fw", date(2099, 1, 1), date(2099, 1, 1))
    _run(store, lake, date(2026, 12, 5))
    assert kept_from(store._meta, "fw") == date(2026, 10, 1)


def test_a_first_mark_is_after_the_newest_day_the_ledger_saw_retention_remove(
    tmp_path: Path,
) -> None:
    # fw kept 7 days, so retention removed November 12 on November 20; raised to 90 days
    # that day; late events dated November 12 arrived on November 25; the update ships
    # December 5, so the held days run unbroken from November 12.
    store = _store(tmp_path, fw=90)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 11, 12), date(2026, 12, 5))
    ledger = IntegrityLedger(store._meta, lake)
    ledger.removed(
        [lake / "source=fw/day=2026-11-12/part-0.parquet"], "retention: older than 7 days"
    )
    ledger.removed([lake / "source=fw/day=2026-11-20/part-0.parquet"], "compaction: merged")
    _run(store, lake, date(2026, 12, 5))
    assert kept_from(store._meta, "fw") == date(2026, 11, 13)


def _added_at(store: SourceStore, source_id: str, at: str) -> None:
    with store._meta.connect() as con:
        con.execute("UPDATE sources SET created_at = ? WHERE source_id = ?", (at, source_id))


@pytest.mark.parametrize(
    ("added", "expected"),
    [
        # Added at 23:30 UTC on December 5, first event at 00:10 on December 6.
        ("2026-12-05T23:30:00+00:00", date(2026, 12, 5)),
        # The same instant in a zone west of UTC still gives the UTC day.
        ("2026-12-05T18:30:00-05:00", date(2026, 12, 5)),
        # Added December 1, quiet until December 6.
        ("2026-12-01T09:00:00+00:00", date(2026, 12, 1)),
        # Added before what the setting keeps: the cutoff still bounds the mark.
        ("2026-08-01T09:00:00+00:00", date(2026, 9, 7)),
        # No time kept: the held days alone, as before.
        ("", date(2026, 12, 6)),
    ],
)
def test_a_first_mark_is_no_later_than_the_day_the_source_was_added(
    tmp_path: Path, added: str, expected: date
) -> None:
    store = _store(tmp_path, fw=90)
    _added_at(store, "fw", added)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 12, 6), date(2026, 12, 6))
    _run(store, lake, date(2026, 12, 6))
    assert kept_from(store._meta, "fw") == expected


def test_the_added_day_never_overrides_a_day_held_before_a_gap(tmp_path: Path) -> None:
    # A day before a gap may be what a shorter setting left, so the held run alone counts.
    store = _store(tmp_path, fw=90)
    _added_at(store, "fw", "2026-11-01T09:00:00+00:00")
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 11, 20), date(2026, 11, 20))
    _days(lake, "fw", date(2026, 12, 3), date(2026, 12, 6))
    _run(store, lake, date(2026, 12, 6))
    assert kept_from(store._meta, "fw") == date(2026, 12, 3)


def test_the_added_day_never_overrides_a_removal_the_ledger_saw(tmp_path: Path) -> None:
    # fw added October 1 with 7 days removed November 12 on November 20, then was raised
    # to 90 days; the held days run from November 13.
    store = _store(tmp_path, fw=90)
    _added_at(store, "fw", "2026-10-01T09:00:00+00:00")
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 11, 13), date(2026, 12, 5))
    IntegrityLedger(store._meta, lake).removed(
        [lake / "source=fw/day=2026-11-12/part-0.parquet"], "retention: older than 7 days"
    )
    _run(store, lake, date(2026, 12, 5))
    assert kept_from(store._meta, "fw") == date(2026, 11, 13)


def test_an_emptied_folder_holds_no_day_before_the_first_run(tmp_path: Path) -> None:
    # fw added October 1 with 7 days, sent nothing after October 25, so its folder was
    # emptied (the ledger saw each removal) and removed by November 2; raised to 90 days
    # on November 20; the update ships December 5.
    store = _store(tmp_path, fw=90)
    _added_at(store, "fw", "2026-10-01T09:00:00+00:00")
    lake = tmp_path / "lake"
    IntegrityLedger(store._meta, lake).removed(
        [lake / f"source=fw/day=2026-10-{day:02d}/part-0.parquet" for day in range(19, 26)],
        "retention: older than 7 days",
    )
    _run(store, lake, date(2026, 12, 5))
    assert kept_from(store._meta, "fw") == date(2026, 12, 5)  # no October or November day


def test_removals_before_the_ledger_existed_can_give_an_earlier_first_mark(
    tmp_path: Path,
) -> None:
    # The known exception (D298 amended): the same source on an install whose removals
    # predate the integrity ledger (2026-10-17) leaves no remove row, so the first mark is
    # the day it was added, earlier than the truth.
    store = _store(tmp_path, fw=90)
    _added_at(store, "fw", "2026-09-10T09:00:00+00:00")
    _run(store, tmp_path / "lake", date(2026, 12, 5))
    assert kept_from(store._meta, "fw") == date(2026, 9, 10)


def test_a_source_with_no_run_yet_has_no_mark(tmp_path: Path) -> None:
    store = _store(tmp_path, app=30)
    assert kept_from(store._meta, "app") is None
    assert kept_from(store._meta, "nothing") is None


def test_a_source_deleted_and_added_again_keeps_what_it_lost_while_deleted(
    tmp_path: Path,
) -> None:
    # fw keeps 90 days, is deleted on November 1, and its folder ages out on the default
    # 30 days until it is added again on November 5 with 90 days: September is gone.
    store = _store(tmp_path, fw=90)
    lake = tmp_path / "lake"
    _days(lake, "fw", date(2026, 8, 1), date(2026, 11, 1))
    _run(store, lake, date(2026, 11, 1))
    assert store.delete("fw")
    for day in range(1, 6):
        _run(store, lake, date(2026, 11, day))
    assert kept_from(store._meta, "fw") == date(2026, 10, 6) == _kept(lake, "fw")[0]
    _store(tmp_path, fw=90)
    _run(store, lake, date(2026, 11, 5))
    mark = kept_from(store._meta, "fw")
    assert mark == date(2026, 10, 6) and mark > date(2026, 8, 31)  # September is not whole


def test_the_running_server_records_marks_on_its_daily_retention(tmp_path: Path) -> None:
    from app.core.config import load_config
    from app.main import create_app

    data = tmp_path / "data"
    config = load_config(Path("missing.yaml"), {"APP__PATHS__DATA_DIR": str(data)})
    app = create_app(config)
    _days(data / "lake", "gone", date(2026, 10, 1), date(2026, 11, 10))
    clock.pin(datetime(2026, 11, 10, 3, tzinfo=UTC))
    app.state.maintenance.apply_retention()
    assert kept_from(MetaDB(data / "meta.sqlite"), "gone") == date(2026, 10, 11)
