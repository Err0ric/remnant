"""The daily AI rollup (ADR-0035 Part 1, accepted with the owner's condition on access).

For each source and each closed day (UTC), the rows AI usage reduces events to (one per
service, person, machine, address, and hour) are stored as Parquet under
`<data>/rollup/ai/source=<id>/day=<date>/part-0.parquet`, outside the lake, so they are
never read as events and never enter the integrity ledger (row 7: derived, rebuildable).

A day is rebuilt when its event files change (late events, compaction) or the catalog's
domains change (rows 5 and 6); it is removed when its source day is removed (retention).

Each day's manifest also records when every service, MCP server, and agent was first seen
that day: the first-seen index, so "New in 24 hours" never scans 30 days of events (F63).
Service and MCP server times are also kept in the first-seen record (`app.ai.first_seen`),
which outlives the lake day (ADR-0058 decision row 3, ADR-0035 row 7 as amended).
Reads go through the engine's `ai_rollup` view, built per query from the caller's sources
exactly like `events` (row 4), and carry each source's classification as the events had it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import structlog

from app.ai.addresses import FIRST_LAST, IDENT_RAW, LOOK_BACK, REDUCE
from app.ai.agents import ITEMS_SQL
from app.ai.catalog import Catalog
from app.ai.first_seen import FirstSeenRecord
from app.ai.usage import MCP_DAY_SQL, MCP_SQL, first_services_sql, rollup_build_sql
from app.core import clock, lake_files
from app.core.times import aware, start_day
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.reads import IDENT_FILE, MCP_FILE, TODAY_DIR

log = structlog.get_logger(__name__)

MANIFEST = "_built.json"
# The first-seen index's version: 2 adds MCP servers seen only in hook records (D151);
# days indexed before are indexed again (no rebuild).
FIRST_VERSION = 2
# The build's version, part of every day's key (`catalog_key`): 2 counts a DNS lookup once
# (D294). Days built before stay readable while their corrected copies are built (STAGE).
BUILD_VERSION = 2
# Corrected days of a new build version, built out of the readers' sight and swapped in when
# every kept day has one (owner, 2026-11-27 (3), D294): kept days stay readable meanwhile.
STAGE = ".next"
MCP_SCHEMA = pa.schema(
    [
        ("name", pa.string()),
        ("src", pa.string()),
        ("session", pa.string()),
        ("who", pa.string()),
        ("machine", pa.string()),
        ("client", pa.string()),
        ("calls", pa.int64()),
        ("first_t", pa.timestamp("us", tz="UTC")),
        ("last_t", pa.timestamp("us", tz="UTC")),
        ("source_id", pa.string()),
        ("classification", pa.string()),
        ("day", pa.string()),
    ]
)
TODAY_MARK = "_today.json"  # the current today-so-far build
TODAY_EVERY_S = 300.0
TODAY_MARGIN_S = 60
PART = "part-0.parquet"
MAX_ROWS = 200_000  # a closed day with more grouped rows than this is read live instead
SCHEMA = pa.schema(
    [
        ("source_id", pa.string()),
        ("classification", pa.string()),
        ("service_id", pa.string()),
        ("who0", pa.string()),
        ("shost", pa.string()),
        ("ip", pa.string()),
        ("dev", pa.string()),
        ("t", pa.timestamp("us", tz="UTC")),
        ("n", pa.int64()),
        ("first_t", pa.timestamp("us", tz="UTC")),
        ("last_t", pa.timestamp("us", tz="UTC")),
    ]
)


@dataclass(slots=True)
class RollupReport:
    built: int = 0
    removed: int = 0
    pending: int = 0  # stale days left for the next run
    skipped: int = 0  # days too large for the rollup; read live
    indexed: int = 0  # days given their first-seen entries without a rebuild


# Who or which machine had an address on the day (logons, User-ID, VPN, DHCP, sign-ins on
# a machine), reduced to the first and last observation of each mapping per hour
# (`addresses.REDUCE`, which reads live events the same way): what lies between the two is
# not kept, and the address-to-person rule names nobody on its strength (rule O3). A few
# thousand rows a day where the events are hundreds of thousands (owner, 2026-10-29).
IDENT_SQL = f"""WITH r AS ({IDENT_RAW}
)
{FIRST_LAST} ({REDUCE.format(src="r")}
)"""  # fixed text

IDENT_SCHEMA = pa.schema(
    [
        ("kind", pa.string()),
        ("ip", pa.string()),
        ("t", pa.timestamp("us", "UTC")),
        ("who", pa.string()),
        ("host", pa.string()),
        ("mac", pa.string()),
        ("fin", pa.bool_()),
        ("src", pa.string()),
        ("dev", pa.string()),
        ("day", pa.string()),
    ]
)


def _iso(v: Any) -> str:
    t = aware(v)
    return t.isoformat() if t is not None else str(v)


def _max_observed(day_dir: Path) -> datetime | None:
    """The newest `time_observed` in a lake day's files, from the Parquet statistics; None
    when any file has none (then nothing is assumed)."""
    newest: datetime | None = None
    for f in day_dir.glob("part-*.parquet"):
        meta = pq.ParquetFile(f).metadata
        names = [meta.schema.column(i).name for i in range(meta.num_columns)]
        if "time_observed" not in names:
            return None
        col = names.index("time_observed")
        for g in range(meta.num_row_groups):
            st = meta.row_group(g).column(col).statistics
            if st is None or not st.has_min_max:
                return None
            v = st.max
            if not isinstance(v, datetime):
                return None
            v = v if v.tzinfo else v.replace(tzinfo=UTC)
            newest = v if newest is None or v > newest else newest
    return newest


def _first_services(table: pa.Table) -> dict[str, str]:
    """First seen per service in a day's rollup rows."""
    out: dict[str, datetime] = {}
    for sid, t in zip(
        table.column("service_id").to_pylist(), table.column("first_t").to_pylist(), strict=True
    ):
        if sid is not None and t is not None and (sid not in out or t < out[sid]):
            out[sid] = t
    return {f"service:{k}": _iso(v) for k, v in out.items()}


class AiRollup:
    def __init__(
        self,
        engine: QueryEngine,
        catalog: Catalog,
        lake_dir: Path,
        rollup_dir: Path,
        clock: Callable[[], datetime] = lambda: clock.now(),
        max_days_per_run: int = 60,
        first_record: FirstSeenRecord | None = None,
    ) -> None:
        self._engine = engine
        self._record = first_record
        self._catalog = catalog
        self._lake = lake_dir
        self._dir = rollup_dir
        self._clock = clock
        self._max = max_days_per_run
        self._first_cache: dict[Path, tuple[int, dict[str, datetime]]] = {}
        self._recheck_total = 0  # days the running re-check started with
        # Bumped whenever the rollup's files change, so answers kept from it (AI usage
        # and the inventory share them for 60 s) are never older than the files.
        self.generation = 0
        self.rows_read = 0  # rows read by the current run, for its log line
        self._rebuilding: tuple[int, tuple[int, int] | None] | None = None

    # --- freshness ----------------------------------------------------------------------

    def catalog_key(self) -> str:
        pairs = sorted(self._catalog.domain_table())
        return hashlib.sha256(json.dumps([BUILD_VERSION, pairs]).encode()).hexdigest()[:16]

    def _domains_key(self) -> str:
        """The catalog alone: what version 1 recorded as its key."""
        pairs = sorted(self._catalog.domain_table())
        return hashlib.sha256(json.dumps(pairs).encode()).hexdigest()[:16]

    def _inputs(self, lake_day: Path) -> list[list[Any]]:
        # The files a read uses: a retired file going later is not a change (D183).
        return sorted([p.name, p.stat().st_size] for p in lake_files.visible(lake_day))

    def _fresh(
        self, source: str, day: str, key: str, readable: bool = True, root: Path | None = None
    ) -> bool:
        """Built from the day's current files and catalog. `readable`: and has rows to read
        (a day too large for the rollup is current but read live; it is not rebuilt until
        its files or the catalog change), or is a kept day of the build version before
        (`_kept`) until its corrected copy is swapped in. `root`: the staging folder."""
        built = (root or self._dir) / f"source={source}" / f"day={day}"
        lake_day = self._lake / f"source={source}" / f"day={day}"
        try:
            m = json.loads((built / MANIFEST).read_text())
        except (OSError, ValueError):
            return False
        same = m.get("inputs") == self._inputs(lake_day)
        current = same and m.get("catalog") == key
        if not readable:
            return bool(current)
        kept = same and root is None and m.get("catalog") == self._domains_key()
        return bool((current or kept) and (built / PART).is_file() and not m.get("skipped"))

    def _kept(self, source: str, day: str, key: str) -> bool:
        """A day of the build version before, current but for the version: readable."""
        return not self._fresh(source, day, key, False) and self._fresh(source, day, key)

    def recalculating(self) -> tuple[int, int] | None:
        """(kept days of the version before still served, how many of them have their
        corrected copy built), or None when none is served: the note on AI pages and the
        Page rollups row. Checked again after each run."""
        if self._rebuilding is None or self._rebuilding[0] != self.generation:
            key, stage = self.catalog_key(), self._dir / STAGE
            days = self._closed_days() if self._lake.is_dir() else []
            kept = [(s, d) for s, d in days if self._kept(s, d, key)]
            done = sum(1 for s, d in kept if self._fresh(s, d, key, False, stage))
            self._rebuilding = (self.generation, (len(kept), done) if kept else None)
        return self._rebuilding[1]

    def rebuilding(self) -> bool:
        return self.recalculating() is not None

    def _closed_days(self) -> list[tuple[str, str]]:
        """(source, day) for every closed day in the lake, newest first."""
        today = self._clock().astimezone(UTC).date().isoformat()
        found = []
        for src in self._lake.glob("source=*"):
            for d in src.glob("day=*"):
                day = d.name.removeprefix("day=")
                if day < today and any(d.glob("part-*.parquet")):
                    found.append((src.name.removeprefix("source="), day))
        return sorted(found, key=lambda p: (p[1], p[0]), reverse=True)

    # --- the job ------------------------------------------------------------------------

    def _query(self, *args: Any, **kwargs: Any) -> Any:
        """The engine, counting rows read for the run's log line (D193)."""
        result = self._engine.run(*args, **kwargs)
        self.rows_read += result.rows_read or 0
        return result

    def _begin(self) -> tuple[str, float]:
        self.rows_read = 0
        return clock.now().isoformat(), monotonic()

    def run(self) -> RollupReport:
        """Remove days whose source day is gone, then build stale closed days, newest first,
        at most `max_days_per_run` per call so the job stays bounded (a catalog change
        rebuilds the window over several runs, oldest last: ADR-0035 row 5)."""
        report = RollupReport()
        started, t0 = self._begin()
        if self._record is not None:  # before any day is built again
            self._record.match_with(self._catalog.domain_table())
            if self._record.began() is None:  # its first fill
                today = self._clock().astimezone(UTC).date()
                self._record.start(self._all_first(self.catalog_key()), today)
        stage = self._dir / STAGE
        if self._dir.is_dir():
            for built in [*self._dir.glob("source=*/day=*"), *stage.glob("source=*/day=*")]:
                lake_day = self._lake / built.parent.name / built.name
                if not lake_day.is_dir():
                    shutil.rmtree(built, ignore_errors=True)
                    report.removed += 1
        if not self._lake.is_dir():
            self.generation += 1
            return report
        key = self.catalog_key()
        closed = self._closed_days()
        stale = [(s, d) for s, d in closed if not self._fresh(s, d, key, readable=False)]
        kept = [(s, d) for s, d in stale if self._kept(s, d, key)]
        other = [p for p in stale if p not in kept]  # not readable: still to build
        todo = other + [(s, d) for s, d in kept if not self._fresh(s, d, key, False, stage)]
        for source, day in todo[: self._max]:
            if self._build(source, day, key, stage if (source, day) in kept else None):
                report.built += 1
            else:
                report.skipped += 1
        if kept and len(todo) <= self._max:
            self._swap(kept, key)
        elif not kept and stage.is_dir():
            shutil.rmtree(stage, ignore_errors=True)  # left over: a catalog change, a swap
        # Days built before the first-seen index existed get it without a rebuild, so
        # they stay readable from the rollup meanwhile (F63).
        left = self._max - min(len(todo), self._max)
        done = set(stale)
        unindexed = [
            (s, d)
            for s, d in closed
            if (s, d) not in done
            and (
                not self._indexed(s, d)
                or not (self._dir / f"source={s}" / f"day={d}" / MCP_FILE).is_file()
            )
        ]
        for source, day in unindexed[:left]:
            self._index_only(source, day)
            report.indexed += 1
        report.pending = max(0, len(other) - self._max) + max(0, len(unindexed) - left)
        if report.built or report.removed or report.indexed:
            log.info(
                "ai_rollup.run",
                started=started,
                duration_s=round(monotonic() - t0, 2),
                rows_read=self.rows_read,
                built=report.built,
                removed=report.removed,
                indexed=report.indexed,
                pending=report.pending,
                skipped=report.skipped,
            )
        self.generation += 1
        return report

    def _swap(self, kept: list[tuple[str, str]], key: str) -> None:
        """Every kept day has its corrected copy: move them in, file by file and each day's
        manifest last, so a reader never finds a day missing (one that has the new rows but
        the old manifest is read as a kept day); then remove the staging folder. When a copy
        went stale meanwhile nothing moves, and it is built again on the next run."""
        stage = self._dir / STAGE
        for source, day in kept:
            if not self._fresh(source, day, key, False, stage):
                return
        for source, day in kept:
            new = stage / f"source={source}" / f"day={day}"
            out = self._dir / f"source={source}" / f"day={day}"
            # By the staged manifest, not a missing file: after a stop between a day's part
            # file and its manifest, the part file is already in place.
            if json.loads((new / MANIFEST).read_text()).get("skipped"):
                (out / PART).unlink(missing_ok=True)  # the corrected day is read live
            for f in sorted(new.iterdir(), key=lambda f: f.name == MANIFEST):
                os.replace(f, out / f.name)
        shutil.rmtree(stage, ignore_errors=True)
        log.info("ai_rollup.swapped", days=len(kept))

    def _build(self, source: str, day: str, key: str, root: Path | None = None) -> bool:
        lake_day = self._lake / f"source={source}" / f"day={day}"
        inputs = self._inputs(lake_day)
        start = datetime.combine(date.fromisoformat(day), time(0), UTC)
        scope = QueryScope([source], start, start + timedelta(days=1) - timedelta(microseconds=1))
        out = (root or self._dir) / f"source={source}" / f"day={day}"
        out.mkdir(parents=True, exist_ok=True)
        self._write_ident(out, scope, day)
        self._write_mcp(out, scope, day)
        result = self._query(
            rollup_build_sql(self._catalog.domain_table()),
            scope,
            row_cap=MAX_ROWS,
            timeout_s=120,
            intel=False,
            background=True,
            name="ai_rollup.build",
        )
        if result.truncated:
            # Too many rows to be worth it: that day is read live, and marked so.
            (out / PART).unlink(missing_ok=True)
            svc = self._query(
                first_services_sql(self._catalog.domain_table()), scope, timeout_s=120,
                intel=False, background=True, name="ai_rollup.first",
            ).rows  # fmt: skip
            first = self._first_other(scope) | {f"service:{s}": _iso(t) for s, t in svc}
            self._manifest(out, key, inputs, skipped=True, first=first)
            return False
        table = self._table(result.rows)
        tmp = out / f".{PART}.tmp"
        pq.write_table(table, tmp)
        os.replace(tmp, out / PART)
        self._manifest(out, key, inputs, first=self._first_other(scope) | _first_services(table))
        return True

    @staticmethod
    def _table(rows: list[list[Any]]) -> pa.Table:
        cols = list(zip(*rows, strict=True)) if rows else [()] * len(SCHEMA)
        arrays = []
        for kind, values in zip([f.type for f in SCHEMA], cols, strict=True):
            if pa.types.is_timestamp(kind):
                arrays.append(pa.array([aware(v) for v in values], type=kind))
            elif pa.types.is_integer(kind):
                arrays.append(pa.array([int(v or 0) for v in values], type=kind))
            else:
                arrays.append(pa.array([None if v is None else str(v) for v in values], type=kind))
        return pa.Table.from_arrays(arrays, schema=SCHEMA)

    def _write_mcp(self, out: Path, scope: QueryScope, day: str) -> None:
        """The day's MCP rows (MCP_DAY_SQL), so MCP pages read closed days from here."""
        rows = self._query(
            MCP_DAY_SQL, scope, timeout_s=120, intel=False, background=True,
            name="ai_rollup.mcp",
        ).rows  # fmt: skip
        cols = list(zip(*rows, strict=True)) if rows else [()] * 11
        arrays = [
            *(pa.array([None if v is None else str(v) for v in cols[i]], pa.string())
              for i in range(6)),
            pa.array([int(v or 0) for v in cols[6]], pa.int64()),
            pa.array([aware(v) for v in cols[7]], pa.timestamp("us", "UTC")),
            pa.array([aware(v) for v in cols[8]], pa.timestamp("us", "UTC")),
            pa.array([None if v is None else str(v) for v in cols[9]], pa.string()),
            pa.array([None if v is None else str(v) for v in cols[10]], pa.string()),
            pa.array([day] * len(rows), pa.string()),
        ]  # fmt: skip
        tmp = out / f".{MCP_FILE}.tmp"
        pq.write_table(pa.Table.from_arrays(arrays, schema=MCP_SCHEMA), tmp)
        os.replace(tmp, out / MCP_FILE)

    def mcp_covered(self, scope: QueryScope) -> list[str]:
        """Covered days ("source|day") whose MCP rows are built: MCP pages read those from
        the rollup and the rest from events."""
        return [
            c
            for c in self.covered(scope)
            if (
                self._dir / f"source={c.split('|')[0]}" / f"day={c.split('|')[1]}" / MCP_FILE
            ).is_file()
        ]

    def _write_ident(
        self,
        out: Path,
        scope: QueryScope,
        day: str,
        upto: datetime | None = None,
        name: str = IDENT_FILE,
    ) -> int:
        """The day's identity observations (IDENT_SQL), with the day they belong to (a
        today-so-far build: its label, and only rows observed by `upto`)."""
        rows = self._query(
            IDENT_SQL, scope, timeout_s=120, intel=False, background=True,
            name="ai_rollup.ident", upto=upto,
        ).rows  # fmt: skip
        cols = list(zip(*rows, strict=True)) if rows else [()] * 9
        arrays = [
            pa.array(list(cols[0]), pa.string()),
            pa.array(list(cols[1]), pa.string()),
            pa.array([aware(v) for v in cols[2]], pa.timestamp("us", "UTC")),
            *(pa.array(list(cols[i]), pa.string()) for i in (3, 4, 5)),
            pa.array([bool(v) for v in cols[6]], pa.bool_()),
            *(pa.array(list(cols[i]), pa.string()) for i in (7, 8)),
            pa.array([day] * len(rows), pa.string()),
        ]
        tmp = out / f".{name}.tmp"
        pq.write_table(pa.Table.from_arrays(arrays, schema=IDENT_SCHEMA), tmp)
        os.replace(tmp, out / name)
        return len(rows)

    def _manifest(
        self,
        out: Path,
        key: str,
        inputs: list[list[Any]],
        skipped: bool = False,
        *,
        first: dict[str, str],
    ) -> None:
        if self._record is not None:  # a day indexed is in the record, with or without keys
            self._record.add(
                out.parent.name.removeprefix("source="),
                date.fromisoformat(out.name.removeprefix("day=")),
                {k: t for k, v in first.items() if (t := aware(v)) is not None},
            )
        tmp = out / f".{MANIFEST}.tmp"
        body: dict[str, Any] = {
            "catalog": key, "inputs": inputs, "skipped": skipped, "first": first,
            "first_v": FIRST_VERSION,
        }  # fmt: skip
        tmp.write_text(json.dumps(body))
        os.replace(tmp, out / MANIFEST)

    # --- who had an address on closed days (owner, 2026-10-29) ------------------------

    def _no_ident(self) -> list[tuple[str, str]]:
        """Built days with no identity file yet, newest first (built before it existed)."""
        out = []
        for built in self._dir.glob("source=*/day=*") if self._dir.is_dir() else []:
            if (built / MANIFEST).is_file() and not (built / IDENT_FILE).is_file():
                out.append(
                    (built.parent.name.removeprefix("source="), built.name.removeprefix("day="))
                )
        return sorted(out, key=lambda p: (p[1], p[0]), reverse=True)

    def recheck(self, budget_s: float = 20.0) -> int:
        """Write the identity file for days built before it existed, newest first, for at
        most `budget_s` per call (each maintenance tick), logged as `rollup.recheck`: start,
        each day, and finish. Until a day has it, AI pages show its use without people
        and say how many days are left; they never read that day's events instead."""
        todo = self._no_ident()
        if not todo:
            if self._recheck_total:
                log.info("rollup.recheck.finished", days=self._recheck_total)
                self._recheck_total = 0
            return 0
        if not self._recheck_total:
            self._recheck_total = len(todo)
            log.info("rollup.recheck.started", days=len(todo))
        done = 0
        started = monotonic()
        for source, day in todo:
            if done and monotonic() - started >= budget_s:
                break
            out = self._dir / f"source={source}" / f"day={day}"
            start = datetime.combine(date.fromisoformat(day), time(0), UTC)
            scope = QueryScope(
                [source], start, start + timedelta(days=1) - timedelta(microseconds=1)
            )
            rows = self._write_ident(out, scope, day)
            done += 1
            log.info(
                "rollup.recheck.day", source=source, day=day, rows=rows,
                left=len(todo) - done,
            )  # fmt: skip
        if done == len(todo):
            log.info("rollup.recheck.finished", days=self._recheck_total)
            self._recheck_total = 0
        self.generation += 1
        return done

    def pending(self, covered: list[str]) -> int:
        """Covered days ("source|day") whose identity file is not written yet."""
        return sum(
            1
            for c in covered
            if not (
                self._dir / f"source={c.split('|')[0]}" / f"day={c.split('|')[1]}" / IDENT_FILE
            ).is_file()
        )

    # --- the first-seen index (F63) -----------------------------------------------------

    def _first_other(self, scope: QueryScope) -> dict[str, str]:
        """MCP servers and agents first seen in a source's day (telemetry, inventory, and
        usage reports; a day of other events matches none of their templates)."""
        out: dict[str, str] = {}
        for row in self._query(
            MCP_SQL, scope, timeout_s=120, intel=False, background=True, name="ai_rollup.first"
        ).rows:
            out[f"mcp:{row[0]}"] = _iso(row[6])
        for row in self._query(
            ITEMS_SQL, scope, {"recent": scope.end or self._clock()}, timeout_s=120,
            intel=False, background=True,
            name="ai_rollup.first",
        ).rows:  # fmt: skip
            out[f"agent:{row[1]}"] = _iso(row[5])
        return out

    def _indexed(self, source: str, day: str) -> bool:
        try:
            m = json.loads((self._dir / f"source={source}" / f"day={day}" / MANIFEST).read_text())
        except (OSError, ValueError):
            return False
        return "first" in m and int(m.get("first_v", 1)) >= FIRST_VERSION

    def _index_only(self, source: str, day: str) -> None:
        out = self._dir / f"source={source}" / f"day={day}"
        m = json.loads((out / MANIFEST).read_text())
        start = datetime.combine(date.fromisoformat(day), time(0), UTC)
        scope = QueryScope([source], start, start + timedelta(days=1) - timedelta(microseconds=1))
        first = self._first_other(scope)
        if not (out / MCP_FILE).is_file():
            self._write_mcp(out, scope, day)  # built before MCP rows were kept (D151)
        if (out / PART).is_file():
            first |= _first_services(pq.read_table(out / PART))
        self._manifest(out, m.get("catalog", ""), m.get("inputs", []), bool(m.get("skipped")),
                       first=first)  # fmt: skip

    def _all_first(self, key: str) -> list[tuple[str, date, dict[str, datetime]]]:
        """(source, day, first times) of every day indexed with this catalog key; a day
        built with another is stale, and is written to the record when built again."""
        out = []
        for p in sorted(self._dir.glob(f"source=*/day=*/{MANIFEST}")):
            try:
                built_with = json.loads(p.read_text()).get("catalog")
            except (OSError, ValueError):
                continue
            if built_with == key:
                source = p.parent.parent.name.removeprefix("source=")
                day = date.fromisoformat(p.parent.name.removeprefix("day="))
                out.append((source, day, self._day_first(p)))
        return out

    def first_seen(self, sources: list[str] | None) -> dict[str, datetime]:
        """ "service:<id>", "mcp:<name>", or "agent:<key>" -> when first seen: the earliest
        of the first-seen record (service and MCP server keys, kept past the lake day) and
        any closed day of these sources (None: all) that the rollup has indexed, read from
        the day manifests, cached per file, so a dashboard load reads no events for it."""
        out: dict[str, datetime] = {} if self._record is None else self._record.read(sources)
        if not self._dir.is_dir():
            return out
        wanted = None if sources is None else set(sources)
        for src in self._dir.glob("source=*"):
            if wanted is not None and src.name.removeprefix("source=") not in wanted:
                continue
            for path in src.glob(f"day=*/{MANIFEST}"):
                for k, t in self._day_first(path).items():
                    if k not in out or t < out[k]:
                        out[k] = t
        return out

    def _day_first(self, path: Path) -> dict[str, datetime]:
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return {}
        hit = self._first_cache.get(path)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        try:
            raw = json.loads(path.read_text()).get("first") or {}
        except (OSError, ValueError):
            raw = {}
        parsed = {str(k): t for k, v in raw.items() if (t := aware(v)) is not None}
        self._first_cache[path] = (stamp, parsed)
        return parsed

    def record_began(self) -> date | None:
        """The first day the first-seen record holds (the monthly report's note); None
        without it or before its first fill."""
        return None if self._record is None else self._record.began()

    # --- today so far (D136; owner 2026-10-31: today's DNS dominated AI pages) ---------

    def refresh_today(self, max_age_s: float = TODAY_EVERY_S) -> int:
        """Today's use rows and identities up to a cutoff a minute back, for every source
        with events today, at most every `max_age_s`; rows observed later are read live.
        Each build has its own files and label, so a query reads exactly the build it
        planned with; the build before stays until the next one, then goes."""
        now = self._clock().astimezone(UTC)
        day = now.date().isoformat()
        root = self._dir / TODAY_DIR
        started, t0 = self._begin()
        mark = self._today_mark()
        key = self.catalog_key()
        built_at = mark.get("built_at")
        if (
            mark.get("day") == day
            and mark.get("catalog") == key
            and built_at
            and (now - datetime.fromisoformat(built_at)).total_seconds() < max_age_s
        ):
            return 0
        cutoff = now - timedelta(seconds=TODAY_MARGIN_S)
        stamp = str(int(cutoff.timestamp() * 1000))
        label = f"{day}@{stamp}"
        start = datetime.combine(date.fromisoformat(day), time(0), UTC)
        done = []
        inputs: dict[str, list[list[Any]]] = {}
        reused = 0
        for src in sorted(self._lake.glob("source=*")) if self._lake.is_dir() else []:
            source = src.name.removeprefix("source=")
            if not any((src / f"day={day}").glob("part-*.parquet")):
                continue
            inputs[source] = self._inputs(src / f"day={day}")
            if self._reuse(mark, day, key, source, inputs[source], stamp, label):
                done.append(source)
                reused += 1
                continue
            # The whole day's folder (a row stamped ahead of the clock included); rows
            # observed after the cutoff are read live.
            scope = QueryScope(
                [source], start, start + timedelta(days=1) - timedelta(microseconds=1)
            )
            out = root / f"source={source}"
            out.mkdir(parents=True, exist_ok=True)
            result = self._query(
                rollup_build_sql(self._catalog.domain_table()), scope, row_cap=MAX_ROWS,
                timeout_s=120, intel=False, background=True, name="ai_rollup.today",
                upto=cutoff,
            )  # fmt: skip
            if result.truncated:
                continue  # too many rows: today is read live for this source
            self._write_ident(out, scope, label, upto=cutoff, name=f"ident-{stamp}.parquet")
            table = self._table(result.rows)
            table = table.append_column("label", pa.array([label] * table.num_rows, pa.string()))
            tmp = out / f".part-{stamp}.tmp"
            pq.write_table(table, tmp)
            os.replace(tmp, out / f"part-{stamp}.parquet")
            done.append(source)
        root.mkdir(parents=True, exist_ok=True)
        body = {
            "day": day, "cutoff": cutoff.isoformat(), "label": label, "stamp": stamp,
            "catalog": key, "sources": done, "built_at": now.isoformat(),
            "previous": str(mark.get("stamp", "")),
            # Each built source's lake files then, so the next build can skip it (D178).
            "inputs": {s: inputs[s] for s in done},
        }  # fmt: skip
        tmp = root / f".{TODAY_MARK}.tmp"
        tmp.write_text(json.dumps(body))
        os.replace(tmp, root / TODAY_MARK)
        # Keep this build and the two before: a query may still be reading the one before,
        # and one planned just before the swap may have listed the one before that (a
        # reader also retries once if a file it listed is gone, owner 2026-11-03).
        keep = {stamp, str(mark.get("stamp", "")), str(mark.get("previous", ""))}
        for f in root.glob("source=*/*.parquet"):
            if f.stem.split("-", 1)[-1] not in keep:
                f.unlink(missing_ok=True)
        if done:
            log.info(
                "ai_rollup.today", started=started, duration_s=round(monotonic() - t0, 2),
                rows_read=self.rows_read, sources=len(done), reused=reused,
                cutoff=cutoff.isoformat(),
            )  # fmt: skip
        self.generation += 1
        return len(done)

    def _reuse(
        self,
        mark: dict[str, Any],
        day: str,
        key: str,
        source: str,
        inputs: list[list[Any]],
        stamp: str,
        label: str,
    ) -> bool:
        """Carry a source's last build over to this one when nothing it reads changed (owner,
        2026-11-03: the build took 64 s every 5 minutes, rebuilding quiet sources too).

        Only when the result would be identical: the same day and catalog, the source's lake
        files for the day exactly as they were (names and sizes), and no row in them
        observed after the last build's cutoff, so the rows up to the new cutoff are exactly
        the rows the last build counted. Anything unsure (no statistics, a missing file)
        builds as before. The carried rows get this build's label; nothing else changes."""
        last = str(mark.get("stamp", ""))
        if not last or mark.get("day") != day or mark.get("catalog") != key:
            return False
        if source not in (mark.get("sources") or []):
            return False
        if (mark.get("inputs") or {}).get(source) != inputs:
            return False
        try:
            before = datetime.fromisoformat(str(mark["cutoff"]))
        except (KeyError, ValueError):
            return False
        newest = _max_observed(self._lake / f"source={source}" / f"day={day}")
        if newest is None or newest > before:
            return False
        out = self._dir / TODAY_DIR / f"source={source}"
        part, ident = out / f"part-{last}.parquet", out / f"ident-{last}.parquet"
        if not part.is_file() or not ident.is_file():
            return False
        for old, new, column in (
            (part, out / f"part-{stamp}.parquet", "label"),
            (ident, out / f"ident-{stamp}.parquet", "day"),
        ):
            table = pq.read_table(old)
            at = table.schema.get_field_index(column)
            table = table.set_column(at, column, pa.array([label] * table.num_rows, pa.string()))
            tmp = out / f".{new.name}.tmp"
            pq.write_table(table, tmp)
            os.replace(tmp, new)
        return True

    @property
    def folder(self) -> Path:
        return self._dir

    def today_mark(self) -> dict[str, Any]:
        return self._today_mark()

    def _today_mark(self) -> dict[str, Any]:
        try:
            body = json.loads((self._dir / TODAY_DIR / TODAY_MARK).read_text())
        except (OSError, ValueError):
            return {}
        return body if isinstance(body, dict) else {}

    def today(self, scope: QueryScope) -> tuple[list[str], list[str], datetime] | None:
        """(keys "source|day@stamp", sources, cutoff) for today's build of the sources in
        scope, or None. Their rows observed by the cutoff come from the build."""
        mark = self._today_mark()
        now = self._clock().astimezone(UTC)
        if mark.get("day") != now.date().isoformat() or mark.get("catalog") != self.catalog_key():
            return None
        cutoff = datetime.fromisoformat(str(mark["cutoff"]))
        if start_day(scope.start) == now.date().isoformat():
            return None  # a start inside an hour of today: today from events
        if scope.end is not None and scope.end < cutoff:
            return None
        if scope.start is not None and scope.start >= cutoff:
            return None
        sources = [
            s for s in mark.get("sources", []) if scope.sources is None or s in scope.sources
        ]
        if not sources:
            return None
        label = str(mark["label"])
        return [f"{s}|{label}" for s in sources], sources, cutoff

    def plan(
        self, scope: QueryScope
    ) -> tuple[list[str], list[str], tuple[list[str], datetime] | None]:
        """(closed days to leave out of `events`, every key the rollup answers for, and the
        sources and cutoff after which today's rows come from events)."""
        covered = self.covered(scope)
        part = self.today(scope)
        keys = covered + (part[0] if part else [])
        if keys:
            prior = self.before(scope)
            covered, keys = covered + prior, keys + prior
        return covered, keys, ((part[1], part[2]) if part else None)

    # --- reading ------------------------------------------------------------------------

    def head(self, scope: QueryScope) -> list[str]:
        """ "source|YYYY-MM-DD" of the day a range starts in, inside an hour (`covered`
        leaves that day out), for each source whose closed day is fresh with its identity
        file written: its whole hours after the start can come from the rollup, and only
        the rest of the start's hour from events (`Usage._run_use`). A day still pending,
        stale, or not built, and today, are read from events as before."""
        partial = start_day(scope.start)
        if partial is None or scope.end is None:
            return []
        if partial >= self._clock().astimezone(UTC).date().isoformat():
            return []
        if scope.end.astimezone(UTC).date().isoformat() < partial:
            return []
        key = self.catalog_key()
        out = []
        for d in self._engine.rollup_dirs(scope):
            source = d.name.removeprefix("source=")
            day = d / f"day={partial}"
            if (day / IDENT_FILE).is_file() and self._fresh(source, partial, key):
                out.append(f"{source}|{partial}")
        return sorted(out)

    def before(self, scope: QueryScope) -> list[str]:
        """ "source|YYYY-MM-DD" of the closed day before the range's first day where its
        look-back starts (`addresses.match_scope`), for each source whose day is fresh with
        its identity file written: who had an address then comes from that file, and the
        day's events are never opened. For a range that reads the rollup (`plan`)."""
        if scope.start is None:
            return []
        start = scope.start.astimezone(UTC)
        day = (start - LOOK_BACK).date().isoformat()
        if day >= start.date().isoformat():
            return []
        key = self.catalog_key()
        out = []
        for d in self._engine.rollup_dirs(scope):
            source = d.name.removeprefix("source=")
            if (d / f"day={day}" / IDENT_FILE).is_file() and self._fresh(source, day, key):
                out.append(f"{source}|{day}")
        return sorted(out)

    def covered(self, scope: QueryScope) -> list[str]:
        """ "source|YYYY-MM-DD" for every fresh rollup day in scope: those are read from the
        rollup, the rest of the range from events. Who had an address on those days comes
        from each day's identity file; a day without one yet (`pending`) has no people."""
        if scope.start is None or scope.end is None:
            return []
        first = scope.start.astimezone(UTC).date().isoformat()
        last = scope.end.astimezone(UTC).date().isoformat()
        partial = start_day(scope.start)
        key = self.catalog_key()
        out = []
        for d in self._engine.rollup_dirs(scope):
            source = d.name.removeprefix("source=")
            for built in d.glob("day=*"):
                day = built.name.removeprefix("day=")
                if first <= day <= last and day != partial and self._fresh(source, day, key):
                    out.append(f"{source}|{day}")
        return sorted(out)
