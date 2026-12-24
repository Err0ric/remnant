"""Delete whole day partitions older than each source's retention (SPEC 3.3).

Only folders shaped exactly like `source=<id>/day=YYYY-MM-DD` directly under the
lake are considered. Symlinks are never followed or removed, so a link planted in
the lake cannot point the job at data outside it.

Each run records, for every configured source and every `source=` folder in the lake
(a removed source's at the default), the first day it keeps (`retention_marks`): the
newest cutoff ever applied, so a monthly report is judged by what was really removed and
never by the setting as it is now (ADR-0058 numbers row 14, decision row 3).
"""

import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from app.core import clock
from app.core.times import utc
from app.ingest.integrity import LakeEvents, NoEvents
from app.meta.db import MetaDB

_SOURCE = re.compile(r"source=([a-z0-9][a-z0-9_]{0,63})")
_DAY = re.compile(r"day=(\d{4}-\d{2}-\d{2})")
# How the integrity ledger's remove rows of this job begin (`lake_ledger.reason`).
REMOVED = "retention:"


@dataclass(slots=True)
class RetentionReport:
    partitions_deleted: int = 0
    sources: list[str] = field(default_factory=list)


class RetentionJob:
    def __init__(
        self,
        lake_dir: Path,
        retention_days: Mapping[str, int],
        default_days: int = 30,
        today: Callable[[], date] = lambda: clock.now().date(),
        events: LakeEvents | None = None,
        mark: Callable[[str, date, date, bool], None] | None = None,
    ) -> None:
        self._lake = lake_dir
        self._mark = mark
        self._events = events or NoEvents()
        self._days = dict(retention_days)
        self._default = default_days
        self._today = today

    def run(self) -> RetentionReport:
        report = RetentionReport()
        today = self._today()
        folders: dict[str, tuple[Path, list[tuple[date, Path]]]] = {}
        if self._lake.is_dir() and not self._lake.is_symlink():
            for source_dir in sorted(self._lake.iterdir()):
                src = _SOURCE.fullmatch(source_dir.name)
                if src is not None and not source_dir.is_symlink() and source_dir.is_dir():
                    folders[src.group(1)] = (source_dir, _day_dirs(source_dir))
        if self._mark is not None:  # before deleting: a mark never says less than was removed
            # Every configured source, and every folder at the cutoff really applied to it
            # (the default for a removed source, whose mark a source added again keeps),
            # with where the folder's days held are unbroken for a first mark (_held_from),
            # and whether that run holds every day of the folder (none before it).
            for source_id in sorted(self._days.keys() | folders.keys()):
                days = self._days.get(source_id, self._default)
                held = folders[source_id][1] if source_id in folders else []
                start = _held_from(held, today)
                all_held = not held or held[0][0] >= start
                self._mark(source_id, today - timedelta(days=days), start, all_held)
        for source_id, (source_dir, day_dirs) in folders.items():
            cutoff = today - timedelta(days=self._days.get(source_id, self._default))
            deleted = 0
            for day, day_dir in day_dirs:
                if day < cutoff:
                    files = [p for p in day_dir.glob("part-*.parquet") if p.is_file()]
                    days_kept = self._days.get(source_id, self._default)
                    ok = self._events.removed(files, f"{REMOVED} older than {days_kept} days")
                    if len(ok) == len(files):
                        shutil.rmtree(day_dir)
                    else:  # a changed file stays for verification to report
                        for path in ok:
                            path.unlink(missing_ok=True)
                    deleted += 1
            if deleted:
                report.partitions_deleted += deleted
                report.sources.append(source_id)
            if not any(source_dir.iterdir()):
                source_dir.rmdir()
        return report


def _day_dirs(source_dir: Path) -> list[tuple[date, Path]]:
    """The `day=YYYY-MM-DD` folders of one source folder, oldest first; links never."""
    out: list[tuple[date, Path]] = []
    for day_dir in sorted(source_dir.iterdir()):
        m = _DAY.fullmatch(day_dir.name)
        if m is None or day_dir.is_symlink() or not day_dir.is_dir():
            continue
        try:
            out.append((date.fromisoformat(m.group(1)), day_dir))
        except ValueError:
            continue
    return out


def _held_from(held: list[tuple[date, Path]], today: date) -> date:
    """The start of the unbroken run of held days that reaches today (or the day before),
    else today; days after today are ignored. Never earlier than the truth: a day before
    a gap, or a run that stops short, may be a late backfill or a day retention could
    not remove, so it never counts, and an empty folder may have been emptied by
    retention. Quiet days with no data make this later than the truth: the safe side."""
    days = [day for day, _ in held if day <= today]
    if not days or days[-1] < today - timedelta(days=1):
        return today
    start = days[-1]
    for day in reversed(days[:-1]):
        if day != start - timedelta(days=1):
            break
        start = day
    return start


def record(
    meta: MetaDB, source_id: str, cutoff: date, oldest: date, all_held: bool = False
) -> None:
    """Keep the newest cutoff ever applied to the source; a mark may be later than the
    truth, and is earlier only for removals made before the integrity ledger existed
    (2026-10-17). A first mark (no mark yet, as after the upgrade) is the later of the
    cutoff, `oldest` (`_held_from`), and the day after the newest day the ledger records
    this job removing a file of (a removed day written again by late data, or kept in
    part, can start the held run). When the ledger records no removal and the held run
    is every day the folder holds (`all_held`), it is instead no later than the UTC day
    the source was added (still no earlier than the cutoff): quiet days after it, as for
    a source added late in a day, are not taken as removed (D298). Only there can a
    removal before the ledger make it earlier than the truth."""
    with meta.connect() as con:
        had = con.execute(
            "SELECT 1 FROM retention_marks WHERE source_id = ?", (source_id,)
        ).fetchone()
        first = cutoff
        if had is None:
            prefix = f"source={source_id}/day="
            (removed,) = con.execute(
                "SELECT max(substr(path, ?, 10)) FROM lake_ledger WHERE path BETWEEN ? AND ?"
                " AND op = 'remove' AND substr(reason, 1, ?) = ?",
                (len(prefix) + 1, prefix, prefix + "9", len(REMOVED), REMOVED),
            ).fetchone()
            after = date.fromisoformat(removed) + timedelta(days=1) if removed else oldest
            first = max(cutoff, oldest, after)
            row = con.execute(
                "SELECT created_at FROM sources WHERE source_id = ?", (source_id,)
            ).fetchone()
            if all_held and not removed and row and row[0]:
                first = max(cutoff, min(first, utc(datetime.fromisoformat(row[0])).date()))
        con.execute(
            "INSERT INTO retention_marks (source_id, kept_from, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT (source_id) DO UPDATE SET"
            " kept_from = max(kept_from, excluded.kept_from), updated_at = excluded.updated_at",
            (source_id, first.isoformat(), clock.now().isoformat()),
        )


def kept_from(meta: MetaDB, source_id: str) -> date | None:
    """The first day retention has kept for the source, or None before its first run."""
    with meta.connect() as con:
        row = con.execute(
            "SELECT kept_from FROM retention_marks WHERE source_id = ?", (source_id,)
        ).fetchone()
    return date.fromisoformat(row[0]) if row else None
