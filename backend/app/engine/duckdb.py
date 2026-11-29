"""Read-only query engine over the Parquet lake (SPEC 5.1, CLAUDE.md rules 7 and 13).

Every query gets a fresh in-memory DuckDB connection whose `events` view covers
only the sources in scope and the requested time range. The connection is then
locked (ADR-0047): it may open only the exact files its views read, so no new file can
be written anywhere; external access, extension loading, and persistent secrets are
off; the configuration is locked. The guard runs before any of this, and DuckDB's own
parser must then see one SELECT statement, so a COPY that would overwrite a listed file
never runs either.
"""

import atexit
import glob
import json
import os
import re
import shutil
import threading
import time
import weakref
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import structlog

from app.core import lake_files, timing
from app.core.errors import (
    QueryBlockedError,
    QueryBusyError,
    QueryFailedError,
    QueryMemoryError,
    QueryRejectedError,
    QueryTimeoutError,
)
from app.core.schema import COLUMN_NAMES, COLUMNS_BY_NAME, duckdb_create_table_sql
from app.core.times import utc
from app.engine import admin_changes, ai_hosts, persons, signin_classes
from app.engine.guard import DEFAULT_LIMIT, MAX_LIMIT, guard
from app.engine.lookups import Lookups, register
from app.engine.memory import Grant, MemoryLedger
from app.engine.narrow import pinned_reads, pinned_sources

ALLOWED_TABLES = frozenset({"events"})
LAKE_FILES = "day=*/part-*.parquet"  # under each source=<id> folder
DAY_FILES = "part-*.parquet"  # under each day=<date> folder
VANISHED = "A file the query needed is gone; run it again"
NO_TIME = datetime.min.replace(tzinfo=UTC)  # `_time_max` of a file with no time at all
# Threat intel lists (ADR-0023 row 7) are readable in SQL, but never by a model: Ask's
# previews and the MCP server run with intel=False, so feed text cannot reach a prompt.
INTEL_TABLES = ALLOWED_TABLES | {"threat_intel"}
# The daily AI rollup (ADR-0035 Part 1): server-built queries only. Users, saved searches,
# Ask, and MCP never see this table; `run(..., rollup=True)` is not reachable from them.
ROLLUP_TABLES = ALLOWED_TABLES | {
    "ai_rollup", "ai_ident", "ai_today", "ai_mcp", "m365_rollup", "auth_rollup"
}  # fmt: skip
# The AI rollup's today so far (D136): rollup/ai/today/source=<id>/part-<n>.parquet and
# ident-<n>.parquet, one pair per build, each row labeled with its build.
TODAY_DIR = "today"
TODAY_FILES = "part-*.parquet"
TODAY_IDENT_FILES = "ident-*.parquet"
ROLLUP_FILES = "day=*/part-*.parquet"  # under rollup/ai/source=<id> and rollup/m365/source=<id>
# Who or which machine had an address, per closed day (`app.search.addresses.IDENT_RAW`,
# reduced): the address lookup reads closed days from here, never from events.
IDENT_FILE = "ident.parquet"
# MCP servers per closed day (D151): one row per server, source, session, person,
# machine, and client, with calls and first and last seen, from telemetry, the MCP
# inventory, and hook records.
MCP_FILE = "mcp.parquet"
MCP_COLUMNS = (
    "name VARCHAR, src VARCHAR, session VARCHAR, who VARCHAR, machine VARCHAR,"
    " client VARCHAR, calls BIGINT, first_t TIMESTAMPTZ, last_t TIMESTAMPTZ,"
    " source_id VARCHAR, classification VARCHAR, day VARCHAR"
)
IDENT_COLUMNS = (
    "kind VARCHAR, ip VARCHAR, t TIMESTAMPTZ, who VARCHAR, host VARCHAR, mac VARCHAR,"
    " fin BOOLEAN, src VARCHAR, dev VARCHAR, day VARCHAR"
)
ROLLUP_COLUMNS = (
    "source_id VARCHAR, classification VARCHAR, service_id VARCHAR, who0 VARCHAR,"
    " shost VARCHAR, ip VARCHAR, dev VARCHAR, t TIMESTAMPTZ, n BIGINT,"
    " first_t TIMESTAMPTZ, last_t TIMESTAMPTZ"
)
# The daily Microsoft 365 rollup (ADR-0041): the Overview's facts per closed day.
M365_ROLLUP_COLUMNS = (
    "kind VARCHAR, source_id VARCHAR, t TIMESTAMPTZ, outcome VARCHAR, risky BOOLEAN,"
    " who VARCHAR, app VARCHAR, ip VARCHAR, reason VARCHAR, code INTEGER, op VARCHAR,"
    " k VARCHAR, sub VARCHAR, status INTEGER, n BIGINT, last_t TIMESTAMPTZ, day VARCHAR"
)
AUTH_ROLLUP_COLUMNS = (
    "kind VARCHAR, source_id VARCHAR, t TIMESTAMPTZ, ip VARCHAR, host VARCHAR, n BIGINT,"
    " day VARCHAR"
)
INTEL_COLUMNS = (
    "indicator VARCHAR, type VARCHAR, feed VARCHAR, threat VARCHAR,"
    " first_seen VARCHAR, last_seen VARCHAR"
)


log = structlog.get_logger()
INTERRUPT_EVERY_S = 0.1  # shutdown re-sends the interrupt this often until queries stop


class UnsafeSpillDirError(RuntimeError):
    """The overflow folder resolves outside the data folder; nothing is deleted."""


def _size(path: Path) -> tuple[int, int]:
    """Files and bytes under `path`, not following links."""
    if path.is_symlink() or not path.is_dir():
        return 1, path.lstat().st_size
    files = size = 0
    for root, dirs, names in os.walk(path, followlinks=False):
        for name in names + [d for d in dirs if (Path(root) / d).is_symlink()]:
            files += 1
            size += (Path(root) / name).lstat().st_size
    return files, size


def spill_dir(data_dir: Path) -> Path:
    """The folder queries spill to, under the data folder (always writable), emptied at
    start: spill files from a stopped server are never read again (F46).

    Its real path must be exactly <data>/tmp/duckdb with links resolved, or the server
    refuses to start and deletes nothing (a symlink or a bad value could point
    it elsewhere). Only the folder's contents are removed, links without following them,
    and the count and size are logged."""
    base = Path(os.path.realpath(data_dir))
    path = data_dir / "tmp" / "duckdb"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    real = Path(os.path.realpath(path))
    # Exactly <data>/tmp/duckdb once links are resolved: a link to a folder elsewhere, or
    # to the data folder or tmp above it, is refused.
    if real != base / "tmp" / "duckdb":
        log.error("spill.refused", path=str(path), resolves_to=str(real))
        raise UnsafeSpillDirError(
            f"The query overflow folder {path} resolves to {real}, not {base / 'tmp' / 'duckdb'}."
            f" Nothing was deleted. Remove the link or fix paths.data_dir"
        )
    files = size = 0
    for leftover in real.iterdir():
        n, b = _size(leftover)
        if leftover.is_dir() and not leftover.is_symlink():
            shutil.rmtree(leftover, ignore_errors=True)
        else:
            leftover.unlink(missing_ok=True)
        files, size = files + n, size + b
    # Every start, 0 files included, so the journal shows the check ran (owner, 2026-11-01).
    log.info("spill.cleared", path=str(real), files=files, mb=round(size / (1 << 20), 1))
    return real


# Profiling that reports a query's peak memory and disk overflow (DuckDB 1.1 and later).
_PEAKS = (
    '{"SYSTEM_PEAK_BUFFER_MEMORY": "true", "SYSTEM_PEAK_TEMP_DIR_SIZE": "true",'
    ' "CUMULATIVE_ROWS_SCANNED": "true"}'
)
# With query tracing on: also per-operator time, rows, and details (files read, filters).
_TRACE = (
    '{"SYSTEM_PEAK_BUFFER_MEMORY": "true", "SYSTEM_PEAK_TEMP_DIR_SIZE": "true",'
    ' "CUMULATIVE_ROWS_SCANNED": "true", "OPERATOR_TIMING": "true",'
    ' "OPERATOR_CARDINALITY": "true", "OPERATOR_ROWS_SCANNED": "true",'
    ' "EXTRA_INFO": "true"}'
)
_TRACE_INFO = ("Function", "Table", "Filters", "Total Files Read", "Aggregates", "Join Type")


_SEP = "\x1f"  # unit separator: never in an address, key, or id the pages pass
FAST_LIST_MIN = 64


def _fast_lists(sql: str, params: Mapping[str, Any] | None) -> tuple[str, Mapping[str, Any] | None]:
    """Long lists of strings bound as one joined string and split in SQL. DuckDB's Python
    binding converts a list parameter element by element: 10,000 addresses took 0.6 s to
    bind and 4 ms to split (owner timings, 2026-11-01). Same values, same SQL meaning."""
    if not params:
        return sql, params
    out = dict(params)
    for name, value in params.items():
        if (
            isinstance(value, list | tuple)
            and len(value) >= FAST_LIST_MIN
            and all(isinstance(v, str) and _SEP not in v for v in value)
        ):
            out[name] = _SEP.join(value)
            sql = re.sub(rf"\${name}\b", f"string_split(${name}, chr(31))", sql)
    return sql, out


def _operators(node: dict[str, Any], out: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every operator in a DuckDB profile, flattened."""
    for child in node.get("children") or []:
        extra = child.get("extra_info") or {}
        out.append({
            "op": child.get("operator_name") or child.get("operator_type"),
            "ms": round(float(child.get("operator_timing") or 0) * 1000, 1),
            "rows": child.get("operator_cardinality"),
            "scanned": child.get("operator_rows_scanned") or None,
            **{
                k.lower().replace(" ", "_"): str(v)[:200]
                for k, v in extra.items()
                if k in _TRACE_INFO
            },
        })  # fmt: skip
        _operators(child, out)
    return out


MB = 1 << 20


# (["source|day", ...], cutoff): days read from events before the cutoff only (`run`).
Head = tuple[list[str], datetime]


@dataclass(frozen=True, slots=True)
class QueryScope:
    """Computed server-side. `sources=None` means every source in the lake."""

    sources: list[str] | None
    start: datetime | None = None
    end: datetime | None = None
    # Of the lake files the scope reads, only these (`newest_files` listed them once):
    # a narrower read, never a wider one. A newest-first search reads them a few at a time.
    files: frozenset[str] | None = None

    def __post_init__(self) -> None:
        # Start and end in UTC, a time without a zone taken as UTC (`core.times`): the day
        # folders, rollup days, and row filter all derive from these, so they agree.
        for name in ("start", "end"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, utc(value))


@dataclass(slots=True)
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: int
    executed_sql: str
    sources: list[str] = field(default_factory=list)
    rows_read: int | None = None  # rows DuckDB scanned, for the rollup log lines (D193)


class QueryEngine:
    def __init__(
        self,
        lake_dir: Path,
        default_limit: int = DEFAULT_LIMIT,
        max_limit: int = MAX_LIMIT,
        timeout_s: float = 30.0,
        memory_mb: int | None = None,
        threads: int | None = None,
        intel_file: Path | None = None,
        max_concurrent: int = 0,
        temp_dir: Path | None = None,
        page_mb: int = 0,
        rollup_dir: Path | None = None,
        m365_rollup_dir: Path | None = None,
        memory_budget_mb: int | None = None,
        spill_limit_mb: int | None = None,
    ) -> None:
        self._lake = lake_dir
        self._rollup = rollup_dir
        # Fact rollups by table (ADR-0041): folder and columns, server-built queries only.
        self._facts: dict[str, tuple[Path | None, str]] = {
            "m365_rollup": (m365_rollup_dir, M365_ROLLUP_COLUMNS)
        }
        self._columns_cache: dict[tuple[str, int], frozenset[str]] = {}
        # Per lake file and column (template_id, class_uid): its version and the column's
        # ranges per row group (None: unknown).
        self._tpl_cache: dict[tuple[Path, str], tuple[int, list[tuple[Any, Any]] | None]] = {}
        self._time_cache: dict[Path, tuple[int, datetime | None]] = {}
        self._tmax_cache: dict[Path, tuple[int, datetime | None]] = {}
        self._rows_cache: dict[str, tuple[int, int | None]] = {}
        # Where a query spills when it needs more than its memory share (F46). DuckDB's
        # default is ".tmp" in the working directory, which a read-only container or a
        # sandboxed service cannot write: the query then fails instead of spilling.
        self._temp_dir = temp_dir
        self._intel = intel_file
        # Per query: DuckDB spills or fails past this, instead of growing without bound.
        self._memory_mb = memory_mb
        # With a budget, limits come from the ledger instead: page sections get a share,
        # searches and exports what is free (D58, D80 updated 2026-11-01).
        self._ledger = (
            MemoryLedger(memory_budget_mb, max_concurrent or 4, page_mb)
            if memory_budget_mb
            else None
        )
        if self._ledger is not None:
            self._memory_mb = self._ledger.page
        self._budget_mb = memory_budget_mb
        # Disk overflow for all queries together; each instance gets its part by memory.
        self._spill_mb = spill_limit_mb
        self._threads = threads
        # At most this many DuckDB connections at once, each with `threads` threads, so a
        # burst of page loads cannot multiply threads past a container's pids limit (D79).
        # Others wait for a slot, up to the query timeout. 0: no limit.
        self._slots = threading.BoundedSemaphore(max_concurrent) if max_concurrent else None
        self._at_once = max_concurrent
        self._bg = threading.BoundedSemaphore(1)  # rollup builds, apart from page queries
        self._default_limit = default_limit
        self._max_limit = max_limit
        self._timeout_s = timeout_s
        self._lookups: Lookups | None = None
        # Log every page query's plan, sources, files, and timings (`server.trace_queries`).
        self.trace = False
        # Page-section queries reuse one kept DuckDB instance per slot, with Parquet footers
        # cached between queries (`server.query_pool`, D146, proposed). Off: a new instance
        # per query, readable folders limited to the caller's sources.
        self.pool = False
        self._idle: list[tuple[tuple[Any, ...], duckdb.DuckDBPyConnection, Callable[[], None]]] = []
        self._pool_lock = threading.Lock()
        # Connections with a query running, so shutdown can stop them and wait: a thread
        # still closing a DuckDB connection while the interpreter exits makes the C++
        # runtime abort the process (owner, 2026-11-10; seen after an out-of-memory query
        # whose sibling queries were still running).
        self._running: set[duckdb.DuckDBPyConnection] = set()
        self._running_cv = threading.Condition()
        self._closing = False
        atexit.register(_shutdown_at_exit, weakref.ref(self))

    def set_lookups(self, lookups: Lookups) -> None:
        """The local lookups behind ip_country, ip_asn, ip_org, and is_internal (ADR-0039)."""
        self._lookups = lookups

    def run(
        self,
        sql: str,
        scope: QueryScope,
        params: Mapping[str, Any] | None = None,
        row_cap: int | None = None,
        timeout_s: float | None = None,
        intel: bool = True,
        rollup: bool = False,
        skip_days: Collection[str] = (),
        name: str = "query",
        after: tuple[Collection[str], datetime] | None = None,
        upto: datetime | None = None,
        background: bool = False,
        large: bool = False,
        page: bool = False,
        head: Head | None = None,
    ) -> QueryResult:
        """Run guarded SQL. `params` are bound by the driver ($name), never formatted in.
        `row_cap` lowers both the implicit and the maximum LIMIT (Ask previews use 5), and
        `timeout_s` can only shorten the configured timeout. `skip_days` ("source|day")
        leaves those day folders out of `events` (the AI rollup has them, F63); `name` is
        what a memory error reports, for the log. `after` (sources, cutoff): of those
        sources, `events` keeps only rows observed after the cutoff (today's earlier rows are
        in a fact rollup's partial day, D135); `upto`: only rows observed by then (building
        that partial day). `background` (rollup builds): one DuckDB thread, half a memory
        share, and its own single slot, so a build never takes a page query's slot. `large`
        (Search, export, saved and scheduled searches): the free query memory, leaving two
        shares for page sections; one share when others hold it. `page`: the app's own
        fixed page-section SQL, which may use a kept instance when `server.query_pool` is
        on; never set for user, saved, scheduled, exported, or model-written SQL (D146).
        `head` (days, cutoff): of those "source|day" folders, also in `skip_days`, `events`
        keeps the rows before the cutoff, and `ai_ident` only their identities from it on:
        the rest of each day comes from the AI rollup's whole hours (a range starting inside
        a closed day, `AiRollup.head`)."""
        limit_s = min(self._timeout_s, timeout_s) if timeout_s else self._timeout_s
        default = min(self._default_limit, row_cap) if row_cap else self._default_limit
        cap = min(self._max_limit, row_cap) if row_cap else self._max_limit
        # Ask for one extra row so truncation is detectable, then trim it.
        tables = INTEL_TABLES if intel else ALLOWED_TABLES
        if rollup:
            tables = tables | ROLLUP_TABLES
        sql, params = _fast_lists(sql, params)
        guarded = guard(sql, tables, default + 1, cap + 1)
        scope = self._narrowed(guarded.sql, scope, params, skip_days)
        started = time.monotonic()
        with self._background_slot(limit_s) if background else self._slot(limit_s):
            grant = self._grant(background, large, limit_s - (time.monotonic() - started))
            waited = time.monotonic() - started
            try:
                for attempt in (1, 2):
                    try:
                        return self._execute(
                            guarded, scope, params, intel, limit_s, cap, rollup,
                            frozenset(skip_days), name, after, upto, background, grant,
                            waited, page and not large, head,
                        )  # fmt: skip
                    except (QueryFailedError, FileNotFoundError, duckdb.IOException) as exc:
                        # A file listed when the views were made was swapped out before
                        # it was read (a rollup build; a retired lake file past its grace
                        # period, D183): its replacement is already in place, so the views
                        # are made again, once (owner, 2026-11-03: a page failed 0.3 s
                        # after the today build). Lake reads, rollups, pages, and
                        # background checks all come through here.
                        # The views themselves can fail to bind when a listed file is gone
                        # (DuckDB's own IOException, before any query error is mapped).
                        gone = isinstance(exc, FileNotFoundError) or _vanished(exc)
                        if attempt == 2 or not gone:
                            if isinstance(exc, QueryFailedError):
                                raise
                            if not gone:
                                raise QueryFailedError(str(exc)) from exc
                            failed = QueryFailedError(VANISHED)
                            failed.engine_error = type(exc).__name__
                            raise failed from exc
                        log.info("query.retry_vanished_file", query=name)
                raise AssertionError("unreachable")  # pragma: no cover
            finally:
                if grant is not None and self._ledger is not None and not background:
                    self._ledger.give(grant)
                t = timing.current()
                if t is not None and not background:
                    t.query(waited, time.monotonic() - started - waited)

    @property
    def default_limit(self) -> int:
        return self._default_limit

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    def _narrowed(
        self, sql: str, scope: QueryScope, params: Mapping[str, Any] | None, skip: Collection[str]
    ) -> QueryScope:
        pinned = pinned_sources(sql, params)
        if pinned is not None:  # read only the sources the query can use; never widen
            keep = pinned if scope.sources is None else pinned & set(scope.sources)
            scope = replace(scope, sources=sorted(keep))
        reads = pinned_reads(sql, params)
        if reads is not None:  # and only sources whose files can hold those templates or classes
            try:
                held = self._holding(scope, reads, skip)
            except FileNotFoundError:  # a file went while its footer was read: once more
                held = self._holding(scope, reads, skip)
            scope = replace(scope, sources=held)
        return scope

    def newest_files(
        self, sql: str, scope: QueryScope, params: Mapping[str, Any] | None = None
    ) -> list[tuple[str, datetime | None]]:
        """The lake files a run of `sql` in `scope` would read, listed once, each with the
        latest `coalesce(time, time_observed)` it can hold, from its Parquet statistics
        (cached per file version; None: unknown). Lists and footers only, no rows."""
        sql, params = _fast_lists(sql, params)
        guarded = guard(sql, INTEL_TABLES, self._default_limit + 1, self._max_limit + 1)
        scope = self._narrowed(guarded.sql, scope, params, ())
        files = self._lake_globs(self._source_dirs(scope), scope, frozenset())
        return [(f, self._time_max(Path(f))) for f in files]

    def shown_sql(self, sql: str) -> str:
        """What a run of `sql` reports as executed: its guarded text, with its LIMIT."""
        return _shown(guard(_fast_lists(sql, None)[0], INTEL_TABLES, self._default_limit + 1,
                            self._max_limit + 1))  # fmt: skip

    def _busy(self) -> dict[str, int | None]:
        """Queries running and memory reserved now, for traces (a wait with nothing
        else running means something else holds a slot)."""
        slots = self._slots
        running = None if slots is None else self._at_once - slots._value
        held = None if self._ledger is None else self._ledger.used
        return {"queries": running, "memory_mb": held}

    def _grant(self, background: bool, large: bool, wait_s: float) -> Grant | None:
        if self._ledger is None:
            return None
        if background:  # half a share, from the share kept for the server
            return Grant(max(128, self._ledger.share // 2), False, False)
        return self._ledger.take(large, max(0.0, wait_s))

    def _spill_for(self, mb: int) -> int | None:
        """This instance's part of the disk overflow limit, by its part of the budget."""
        if not self._spill_mb:
            return None
        whole = self._budget_mb or mb
        return max(1, self._spill_mb * mb // max(whole, mb))

    def _execute(
        self,
        guarded: Any,
        scope: QueryScope,
        params: Mapping[str, Any] | None,
        intel: bool,
        limit_s: float,
        cap: int,
        rollup: bool = False,
        skip: frozenset[str] = frozenset(),
        name: str = "query",
        after: tuple[Collection[str], datetime] | None = None,
        upto: datetime | None = None,
        background: bool = False,
        grant: Grant | None = None,
        waited: float = 0.0,
        page: bool = False,
        head: Head | None = None,
    ) -> QueryResult:
        limit_mb = grant.mb if grant is not None else self._memory_mb
        spill_mb = self._spill_for(limit_mb) if limit_mb else None
        kind = "background" if background else "large" if grant and grant.large else "page"
        # Only the app's own page-section SQL may use a kept instance (D146, owner
        # 2026-11-01): Search, saved and scheduled searches, exports, Ask and every other
        # model-written query keep a new instance limited to the caller's source folders
        # (ATLAS AML.T0051.001, AML.T0057).
        pooled = self.pool and page and not background and not (grant is not None and grant.large)
        kept: tuple[tuple[Any, ...], duckdb.DuckDBPyConnection, Callable[[], None]] | None = None
        if pooled:
            kept = self._take_kept()
            con = kept[1]
            kept[2]()  # lookups: fresh caches and the Internal list in force now
            _drop_temp(con)
            self._define(con, scope, intel, rollup, skip, after, upto, temp=True, head=head)
        else:
            con = self._connect(
                scope, intel=intel, rollup=rollup, skip=skip, after=after, upto=upto,
                background=background, memory_mb=limit_mb, spill_mb=spill_mb, head=head,
            )  # fmt: skip
        if not self._track(con):  # shutting down: no new query starts
            if kept is not None:
                self._give_kept(kept, False)
            else:
                con.close()
            raise QueryBusyError("The server is shutting down")
        timer = threading.Timer(limit_s, con.interrupt)
        started = time.perf_counter()
        healthy = False
        try:
            _select_only(con, guarded.sql)  # before the timer: a refusal closes the connection
            # Inside the try: if no thread can start, the connection is still closed.
            timer.start()
            cursor = con.execute(guarded.sql, dict(params)) if params else con.execute(guarded.sql)
            rows = cursor.fetchall()
            columns = [d[0] for d in cursor.description or []]
            healthy = True
        except duckdb.InterruptException as exc:
            raise QueryTimeoutError(f"Query exceeded {limit_s:g}s and was stopped") from exc
        except (duckdb.OutOfMemoryException, MemoryError) as exc:
            disk = "max_temp_directory_size" in str(exc)
            log.warning(
                "query.memory", query=name, kind=kind, outcome="failed",
                reason="disk" if disk else "memory", limit_mb=limit_mb, spill_limit_mb=spill_mb,
                fell_back=bool(grant and grant.fell_back),
            )  # fmt: skip
            if disk:
                raise QueryMemoryError(
                    f"Out of disk overflow space: this query filled the {spill_mb} MB it may "
                    "write to disk. Try a shorter time range or fewer sources",
                    query=name,
                ) from exc
            raise QueryMemoryError(
                "Out of memory: this query needed more than the "
                f"{limit_mb or 'available'} MB it can use on this server. Try a shorter time "
                "range or fewer sources, or count and group instead of returning every row",
                query=name,
            ) from exc
        except duckdb.Error as exc:
            healthy = True  # an ordinary SQL error leaves the instance as it was
            failed = QueryFailedError(self._scrub(str(exc).splitlines()[0])[:300])
            failed.engine_error = type(exc).__name__
            raise failed from exc
        finally:
            timer.cancel()
            rows_read = _rows_read(con)
            if not background:
                self._report(con, name, kind, limit_mb, spill_mb, grant)
                if self.trace:
                    self._trace(con, name, kind, scope, skip, after, started, waited, grant)
            try:
                if kept is not None:
                    # A kept instance goes back only after a clean run: one stopped for time
                    # or memory, or that failed, is closed (a fresh one replaces it).
                    self._give_kept(kept, healthy and not self._closing)
                else:
                    con.close()
            finally:
                self._untrack(con)

        truncated = False
        if guarded.applied_limit is not None and len(rows) >= guarded.applied_limit:
            rows = rows[: guarded.applied_limit - 1]
            truncated = True
        if len(rows) > cap:  # a literal LIMIT just above the cap is left alone by the guard
            rows = rows[:cap]
            truncated = True
        return QueryResult(
            columns=columns,
            rows=[[_json_safe(v) for v in row] for row in rows],
            truncated=truncated,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            executed_sql=_shown(guarded),
            sources=[d.name.removeprefix("source=") for d in self._source_dirs(scope)],
            rows_read=rows_read,
        )

    def _report(
        self, con: duckdb.DuckDBPyConnection, name: str, kind: str, limit_mb: int | None,
        spill_mb: int | None, grant: Grant | None,
    ) -> None:  # fmt: skip
        """Log a query that fell back to one share or wrote overflow to disk, with its
        peak memory, so the journal shows whether searches need more (owner, 2026-11-01)."""
        try:
            info = json.loads(con.get_profiling_information(format="json"))
        except (duckdb.Error, ValueError, TypeError):
            info = {}
        peak = int(info.get("system_peak_buffer_memory") or 0) // MB
        disk_b = int(info.get("system_peak_temp_dir_size") or 0)
        disk = -(-disk_b // MB)  # rounded up: any overflow shows as at least 1 MB
        fell_back = bool(grant and grant.fell_back)
        if disk_b or fell_back:
            log.info(
                "query.memory", query=name, kind=kind, outcome="spilled" if disk else "ok",
                limit_mb=limit_mb, peak_mb=peak, disk_mb=disk, spill_limit_mb=spill_mb,
                fell_back=fell_back,
            )  # fmt: skip

    def _trace(
        self, con: duckdb.DuckDBPyConnection, name: str, kind: str, scope: QueryScope,
        skip: frozenset[str], after: tuple[Collection[str], datetime] | None, started: float,
        waited: float = 0.0, grant: Grant | None = None,
    ) -> None:  # fmt: skip
        """One `query.trace` line per query (owner, 2026-11-01: timings on a real install
        need to say what a query read): sources, files, days read from a rollup instead,
        today-so-far cutoff, time in DuckDB, and the slowest operators with their files
        and filters. Plans and counts only, never rows or values."""
        try:
            info = json.loads(con.get_profiling_information(format="json"))
        except (duckdb.Error, ValueError, TypeError):
            info = {}
        dirs = self._source_dirs(scope)
        ops = sorted(_operators(info, []), key=lambda o: -float(o["ms"]))
        t = timing.current()
        log.info(
            "query.trace", query=name, kind=kind, path=t.path if t else None,
            ms=round((time.perf_counter() - started) * 1000, 1),
            # Waiting for a slot and memory, and what this server held when it started.
            wait_ms=round(waited * 1000, 1), limit_mb=grant.mb if grant else None,
            busy=self._busy(),
            sources=[d.name.removeprefix("source=") for d in dirs][:30],
            files=len(self._lake_globs(dirs, scope, skip)), rollup_days=len(skip),
            today_after=after[1].isoformat() if after else None,
            start=scope.start.isoformat() if scope.start else None,
            peak_mb=int(info.get("system_peak_buffer_memory") or 0) // MB,
            slowest=ops[:6],
        )  # fmt: skip

    @contextmanager
    def _slot(self, wait_s: float) -> Iterator[None]:
        if self._slots is None:
            yield
            return
        if not self._slots.acquire(timeout=wait_s):
            raise QueryBusyError(
                "The server is running as many queries as it allows; try again in a moment"
            )
        try:
            yield
        finally:
            self._slots.release()

    @contextmanager
    def _background_slot(self, wait_s: float) -> Iterator[None]:
        """One rollup build at a time, apart from the page queries' slots."""
        if not self._bg.acquire(timeout=wait_s):
            raise QueryBusyError("A rollup build is already running")
        try:
            yield
        finally:
            self._bg.release()

    def _scrub(self, message: str) -> str:
        """Server paths stay out of error text shown to analysts and models."""
        for path in {str(self._lake.resolve()), str(self._lake)}:
            message = message.replace(path, "<lake>")
        return message

    def sources_in(self, scope: QueryScope) -> list[str]:
        """Sources with data that a query in this scope would read. Lake truth, so a
        source removed from configuration but still holding data is included."""
        return [d.name.removeprefix("source=") for d in self._source_dirs(scope)]

    def local_only_sources(self, scope: QueryScope) -> list[str]:
        """Sources in scope holding any event not stamped cloud_allowed at ingest.

        Server-built SQL with no caller input, so it does not pass through the guard.
        """
        if not self._source_dirs(scope):
            return []
        with self._slot(self._timeout_s):
            return self._local_only(scope)

    def _local_only(self, scope: QueryScope) -> list[str]:
        con = self._connect(scope)
        try:
            rows = con.execute(
                "SELECT DISTINCT source_id FROM events"
                " WHERE classification IS DISTINCT FROM 'cloud_allowed' ORDER BY 1"
            ).fetchall()
        finally:
            con.close()
        return [str(r[0]) for r in rows]

    def _source_dirs(self, scope: QueryScope) -> list[Path]:
        if not self._lake.is_dir():
            return []
        dirs = sorted(d for d in self._lake.glob("source=*") if d.is_dir())
        if scope.sources is not None:
            wanted = set(scope.sources)
            dirs = [d for d in dirs if d.name.removeprefix("source=") in wanted]
        # Only files where the writer puts them: anything else under the lake is not read,
        # so a file dropped in another folder cannot add events (security review, D64).
        return [d for d in dirs if any(d.glob(LAKE_FILES))]

    def _holding(
        self,
        scope: QueryScope,
        reads: list[tuple[str, frozenset[str]]],
        skip: Collection[str],
    ) -> list[str]:
        """Sources in scope with a file in range that one read's pins allow (`source_id` by
        the source's name; `template_id` or `class_uid` by the file's statistics;
        `narrow.pinned_reads`), and sources with days in `skip` (a rollup answers for
        those). Read from Parquet footers, cached per file version; a file without
        statistics counts as holding them."""
        out = []
        rolled = {k.split("|", 1)[0] for k in skip}
        for d in self._source_dirs(scope):
            if d.name.removeprefix("source=") in rolled:
                # Its skipped days are read from a rollup instead: keep the source in scope,
                # or the rollup's rows for it would be left out too (D151).
                out.append(d.name.removeprefix("source="))
                continue
            name = d.name.removeprefix("source=")
            named = any(c == "source_id" and name in v for c, v in reads)
            by_stats = [(c, v) for c, v in reads if c != "source_id"]
            for pattern in self._lake_globs([d], scope, frozenset(skip)):
                files = glob.glob(pattern)
                if (named and files) or any(
                    self._may_hold(Path(f), c, v) for c, v in by_stats for f in files
                ):
                    out.append(name)
                    break
        return out

    def _may_hold(self, path: Path, column: str, values: Collection[str]) -> bool:
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return False
        hit = self._tpl_cache.get((path, column))
        if hit is None or hit[0] != stamp:
            ranges: list[tuple[Any, Any]] | None = None
            try:
                meta = pq.read_metadata(path)
                col = meta.schema.names.index(column)
                stats = [
                    meta.row_group(i).column(col).statistics for i in range(meta.num_row_groups)
                ]
                if all(st is not None and st.has_min_max for st in stats):
                    text = column != "class_uid"
                    ranges = [
                        (str(st.min), str(st.max)) if text else (st.min, st.max)
                        for st in stats
                        if st is not None
                    ]
            except (OSError, ValueError, pa.ArrowException):
                ranges = None
            if len(self._tpl_cache) > 50_000:
                self._tpl_cache.clear()
            self._tpl_cache[(path, column)] = hit = (stamp, ranges)
        if hit[1] is None:
            return True
        want = [int(v) for v in values] if column == "class_uid" else list(values)
        try:
            return any(lo <= t <= hi for lo, hi in hit[1] for t in want)
        except TypeError:  # statistics of another type than the column should have
            return True

    def first_times(self, scope: QueryScope) -> dict[str, datetime]:
        """Each source in scope -> when its data starts, from the Parquet statistics of its
        earliest day folder in range (no rows read), never before the scope's start. The
        lower of `time` and `time_observed` per row group, so it is never later than the
        first event."""
        out: dict[str, datetime] = {}
        for source, day in self.first_days(scope).items():
            folder = self._lake / f"source={source}" / f"day={day}"
            lows = [self._time_min(f) for f in lake_files.visible(folder)]
            if lows and all(t is not None for t in lows):
                first = min(t for t in lows if t is not None)
            else:
                # A file without min and max statistics: read that one day of that source
                # (owner, 2026-10-31), never report no start.
                found = self._first_by_scan(source, day, scope)
                if found is None:
                    continue
                first = found
            if scope.start is not None:
                first = max(first, scope.start.astimezone(UTC))
            out[source] = first
        return out

    def _first_by_scan(self, source: str, day: str, scope: QueryScope) -> datetime | None:
        begins = datetime.combine(date.fromisoformat(day), datetime.min.time(), UTC)
        lo = max(begins, scope.start.astimezone(UTC)) if scope.start else begins
        hi = begins + timedelta(days=1)
        if scope.end is not None:
            hi = min(hi, scope.end.astimezone(UTC))
        res = self.run(
            "SELECT min(coalesce(time, time_observed)) FROM events",
            QueryScope([source], lo, hi),
            name="first_event",
        )
        v = res.rows[0][0] if res.rows else None
        if v is None:
            return None
        t = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
        return t if t.tzinfo else t.replace(tzinfo=UTC)

    def _time_min(self, path: Path) -> datetime | None:
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return None
        hit = self._time_cache.get(path)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        low: datetime | None = None
        try:
            meta = pq.read_metadata(path)
            names = meta.schema.names
            for col in ("time", "time_observed"):
                if col not in names:
                    continue
                i = names.index(col)
                for g in range(meta.num_row_groups):
                    st = meta.row_group(g).column(i).statistics
                    if st is not None and st.has_min_max and isinstance(st.min, datetime):
                        v = st.min if st.min.tzinfo else st.min.replace(tzinfo=UTC)
                        low = v if low is None or v < low else low
        except (OSError, ValueError, pa.ArrowException):
            low = None
        if len(self._time_cache) > 50_000:
            self._time_cache.clear()
        self._time_cache[path] = (stamp, low)
        return low

    def _time_max(self, path: Path) -> datetime | None:
        """The latest `coalesce(time, time_observed)` a file can hold, over its row groups.
        In a row group whose `time` has no NULL, every row sorts by its `time`, so the
        maximum of `time` bounds it alone (old events ingested today do not count as new);
        otherwise some rows sort by `time_observed` and the higher of both maxima bounds it.
        None: unknown (no statistics). NO_TIME: the file holds no time at all."""
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return None
        hit = self._tmax_cache.get(path)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        high: datetime | None = NO_TIME
        try:
            meta = pq.read_metadata(path)
            names = meta.schema.names
            cols = [names.index(c) for c in ("time", "time_observed") if c in names]
            best = NO_TIME
            for g in range(meta.num_row_groups):
                group = meta.row_group(g)
                st = group.column(cols[0]).statistics if "time" in names else None
                timed = st is not None and st.has_min_max and st.null_count == 0
                for i in cols[:1] if timed else cols:
                    st = group.column(i).statistics
                    if st is not None and st.has_min_max and isinstance(st.max, datetime):
                        best = max(best, st.max if st.max.tzinfo else st.max.replace(tzinfo=UTC))
                    elif st is None or st.null_count != group.num_rows:
                        raise ValueError("no statistics")
            high = best
        except (OSError, ValueError, pa.ArrowException):
            high = None
        if len(self._tmax_cache) > 50_000:
            self._tmax_cache.clear()
        self._tmax_cache[path] = (stamp, high)
        return high

    def file_rows(self, path: str) -> int | None:
        """Rows in one lake file, from its Parquet footer (cached per file version); None
        when it cannot be read."""
        try:
            stamp = os.stat(path).st_mtime_ns
        except OSError:
            return None
        hit = self._rows_cache.get(path)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        try:
            rows: int | None = pq.read_metadata(path).num_rows
        except (OSError, ValueError, pa.ArrowException):
            rows = None
        if len(self._rows_cache) > 50_000:
            self._rows_cache.clear()
        self._rows_cache[path] = (stamp, rows)
        return rows

    def first_days(self, scope: QueryScope) -> dict[str, str]:
        """Each source in scope -> its earliest day folder with files, inside the range."""
        first = scope.start.astimezone(UTC).date().isoformat() if scope.start else ""
        last = scope.end.astimezone(UTC).date().isoformat() if scope.end else "9999-12-31"
        out: dict[str, str] = {}
        for d in self._source_dirs(scope):
            days = sorted(
                x.name.removeprefix("day=")
                for x in d.glob("day=*")
                if first <= x.name.removeprefix("day=") <= last and any(x.glob(DAY_FILES))
            )
            if days:
                out[d.name.removeprefix("source=")] = days[0]
        return out

    def _today_dirs(self, scope: QueryScope) -> list[Path]:
        """The AI rollup's today-so-far folders of the sources in scope (rule 13)."""
        if self._rollup is None:
            return []
        root = self._rollup / TODAY_DIR
        if not root.is_dir():
            return []
        dirs = sorted(d for d in root.glob("source=*") if d.is_dir())
        if scope.sources is not None:
            wanted = set(scope.sources)
            dirs = [d for d in dirs if d.name.removeprefix("source=") in wanted]
        return dirs

    def add_rollup(self, table: str, folder: Path, columns: str) -> None:
        """A fact rollup readable as `table` by server-built queries (rollup=True)."""
        if table not in ROLLUP_TABLES:
            raise ValueError(f"not a rollup table: {table}")
        self._facts[table] = (folder, columns)

    def rollup_dirs(
        self, scope: QueryScope, m365: bool = False, table: str | None = None
    ) -> list[Path]:
        """Rollup folders of the sources in scope: the same scope as `events`, so the rollup
        never shows a source the caller may not read (ADR-0035 row 4). `table`: a fact
        rollup's (`m365`: the Microsoft 365 one) instead of the AI rollup's."""
        if m365:
            table = "m365_rollup"
        root = self._facts.get(table, (None, ""))[0] if table else self._rollup
        if root is None or not root.is_dir():
            return []
        dirs = sorted(d for d in root.glob("source=*") if d.is_dir())
        if scope.sources is not None:
            wanted = set(scope.sources)
            dirs = [d for d in dirs if d.name.removeprefix("source=") in wanted]
        return [d for d in dirs if any(d.glob(ROLLUP_FILES))]

    def _head_files(self, scope: QueryScope, head: Head | None) -> list[str]:
        """The lake files of `head`'s days, of the sources in scope only."""
        if head is None or not head[0]:
            return []
        out: list[str] = []
        for d in self._source_dirs(scope):
            source = d.name.removeprefix("source=")
            for key in head[0]:
                src, _, day = key.partition("|")
                if src == source:
                    out.extend(str(f) for f in lake_files.visible(d / f"day={day}"))
        return sorted(out)

    def _lake_globs(self, dirs: list[Path], scope: QueryScope, skip: frozenset[str]) -> list[str]:
        """Files for `events`, listed by name: only the day folders the time range touches
        (the writer files events by their UTC day), so a 7-day query never opens the other
        days' files; `skip` leaves out days the caller reads from the AI rollup (F63).
        Each folder's files are those a new read may use (`lake_files.visible`): files
        compaction retired stay on disk for reads already running but are not listed
        again (D183)."""
        first = scope.start.astimezone(UTC).date().isoformat() if scope.start else ""
        last = scope.end.astimezone(UTC).date().isoformat() if scope.end else "9999-12-31"
        out: list[str] = []
        if scope.files is not None:
            # Only listed files in the scope's own folders and days. One retired since it
            # was listed is still read (it stays on disk, D183); one deleted fails the read.
            roots = {str(d): d.name.removeprefix("source=") for d in dirs}
            for f in scope.files:
                p = Path(f)
                source, folder = roots.get(str(p.parent.parent)), p.parent.name
                day = folder.removeprefix("day=")
                if (
                    source is not None
                    and folder.startswith("day=")
                    and p.match(DAY_FILES)
                    and first <= day <= last
                    and f"{source}|{day}" not in skip
                ):
                    out.append(f)
            return sorted(out)
        for d in dirs:
            source = d.name.removeprefix("source=")
            for day_dir in d.glob("day=*"):
                day = day_dir.name.removeprefix("day=")
                if first <= day <= last and f"{source}|{day}" not in skip:
                    out.extend(str(f) for f in lake_files.visible(day_dir))
        return sorted(out)

    def _missing_columns(self, patterns: list[str]) -> list[str]:
        """Schema columns no file in scope has. The writer always writes every current
        column, so the newest file shows what all of them have; its footer is read once per
        file version and cached."""
        newest: Path | None = None
        newest_t = -1
        for pattern in patterns:
            for name in glob.glob(pattern):
                t = os.stat(name).st_mtime_ns
                if t > newest_t:
                    newest, newest_t = Path(name), t
        if newest is None:
            return []
        key = (str(newest), newest_t)
        cols = self._columns_cache.get(key)
        if cols is None:
            cols = frozenset(pq.read_schema(newest).names)
            self._columns_cache = {key: cols}  # one entry: the newest file changes as data comes
        return [c for c in COLUMN_NAMES if c not in cols]

    def _connect(
        self,
        scope: QueryScope,
        intel: bool = False,
        rollup: bool = False,
        skip: frozenset[str] = frozenset(),
        after: tuple[Collection[str], datetime] | None = None,
        upto: datetime | None = None,
        background: bool = False,
        memory_mb: int | None = None,
        spill_mb: int | None = None,
        head: Head | None = None,
    ) -> duckdb.DuckDBPyConnection:
        con = self._open(background, memory_mb, spill_mb)
        files = self._define(con, scope, intel, rollup, skip, after, upto, temp=False, head=head)
        if self._lookups is not None:
            register(con, self._lookups)
        self._lock(con, paths=files)
        return con

    def _kept_key(self) -> tuple[Any, ...]:
        """What a kept instance was built with; one built otherwise is not reused."""
        return (
            self.trace, str(self._lake), str(self._rollup), id(self._lookups), self._memory_mb,
            self._threads, str(self._intel), tuple(str(f) for f, _ in self._facts.values()),
            signin_classes.version(),
        )  # fmt: skip

    def _roots(self) -> list[Path]:
        """Folders a kept instance may read: the whole lake, the rollups, and the intel
        file's folder. The `events` view still reads only the caller's sources."""
        out = [self._lake.resolve()]
        if self._rollup is not None:
            out.append(self._rollup.resolve())
        out += [f.resolve() for f, _ in self._facts.values() if f is not None]
        if self._intel is not None:
            out.append(self._intel.parent.resolve())
        return out

    def _take_kept(
        self,
    ) -> tuple[tuple[Any, ...], duckdb.DuckDBPyConnection, Callable[[], None]]:
        key = self._kept_key()
        with self._pool_lock:
            while self._idle:
                found = self._idle.pop()
                if found[0] == key:
                    return found
                found[1].close()
        mb = self._memory_mb
        con = self._open(False, mb, self._spill_for(mb) if mb else None)
        # Footers and row group statistics are read once per file, not once per query.
        con.execute("SET parquet_metadata_cache = true")
        fresh: Callable[[], None] = (
            register(con, self._lookups) if self._lookups is not None else (lambda: None)
        )
        # The app's own page SQL only (D146): files change between queries, so the kept
        # instance may read the folders. The statement check still refuses anything but
        # one SELECT (ADR-0047).
        self._lock(con, dirs=self._roots())
        return key, con, fresh

    def _give_kept(
        self,
        kept: tuple[tuple[Any, ...], duckdb.DuckDBPyConnection, Callable[[], None]],
        reuse: bool,
    ) -> None:
        with self._pool_lock:
            if reuse and kept[0] == self._kept_key() and len(self._idle) < max(1, self._at_once):
                self._idle.append(kept)
                return
        kept[1].close()

    def _track(self, con: duckdb.DuckDBPyConnection) -> bool:
        """Count a connection as running; False once shutdown has begun (not counted)."""
        with self._running_cv:
            if self._closing:
                return False
            self._running.add(con)
            return True

    def _untrack(self, con: duckdb.DuckDBPyConnection) -> None:
        with self._running_cv:
            self._running.discard(con)
            self._running_cv.notify_all()

    def shutdown(self, wait_s: float = 10.0) -> int:
        """Stop running queries and wait until their threads have closed their
        connections, then close every kept instance. Run before the interpreter exits
        (app shutdown, and at exit). Returns how many were still running after `wait_s`."""
        with self._running_cv:
            self._closing = True
        deadline = time.monotonic() + wait_s
        with self._running_cv:
            while self._running and (left := deadline - time.monotonic()) > 0:
                # Interrupt again on every round: DuckDB clears the flag when a query
                # starts, so an interrupt sent between `_track` and `execute` is lost.
                for con in list(self._running):
                    try:
                        con.interrupt()
                    except duckdb.Error:
                        pass  # closed in the meantime
                self._running_cv.wait(min(left, INTERRUPT_EVERY_S))
            still = len(self._running)
        self.close_kept()
        if still:
            log.warning("engine.shutdown_wait", still_running=still, wait_s=wait_s)
        return still

    def close_kept(self) -> None:
        """Close every kept instance (shutdown, or settings changed)."""
        with self._pool_lock:
            idle, self._idle = self._idle, []
        for _k, con, _r in idle:
            con.close()

    def _open(
        self, background: bool, memory_mb: int | None, spill_mb: int | None
    ) -> duckdb.DuckDBPyConnection:
        # Threads and memory at creation: connecting with the defaults first starts one
        # thread per core the host reports (inside a container, the host's cores), then
        # SET threads starts more (D79).
        # No extension is installed or loaded on demand, none from the community, and no
        # secret is written to disk: a query can use only what is built in (ADR-0047).
        config: dict[str, str | bool | int | float | list[str]] = {
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "allow_community_extensions": False,
            "allow_persistent_secrets": False,
        }
        if background:
            config["threads"] = 1
        elif self._threads:
            config["threads"] = int(self._threads)
        mem = memory_mb or self._memory_mb
        if mem:
            if memory_mb is None and background:
                mem = max(128, mem // 2)
            config["memory_limit"] = f"{int(mem)}MB"
        if self._temp_dir is not None:
            # A folder of its own inside the overflow folder: DuckDB names its overflow
            # files the same in every instance, so instances sharing one folder wrote and
            # read each other's files ("Corrupt temporary file"). DuckDB makes the folder
            # on the first overflow and removes it at close; the start-up sweep takes any
            # left by a stopped server.
            config["temp_directory"] = str(self._temp_dir / uuid4().hex)
        con = duckdb.connect(":memory:", config=config)
        con.execute("SET TimeZone = 'UTC'")
        if spill_mb:  # SET, not config: DuckDB 1.5 ignores this one at connect (tested)
            con.execute(f"SET max_temp_directory_size = '{int(spill_mb)}MB'")
        if not background:
            con.execute("SET enable_profiling = 'no_output'")
            con.execute(f"SET custom_profiling_settings = '{_TRACE if self.trace else _PEAKS}'")
        return con

    def _lock(
        self,
        con: duckdb.DuckDBPyConnection,
        paths: Collection[str] = (),
        dirs: Collection[Path] = (),
    ) -> None:
        """`paths`: the exact files the views read. DuckDB has no read-only switch per path
        and a listed folder is writable, so a query connection lists files, never folders:
        a file not listed cannot be created, read, or listed (ADR-0047). `dirs`: kept page
        instances only."""
        if paths:
            con.execute(f"SET allowed_paths = [{', '.join(_sql_str(p) for p in paths)}]")
        if dirs:
            allowed = ", ".join(_sql_str(str(d)) for d in dirs)
            con.execute(f"SET allowed_directories = [{allowed}]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")

    def _define(
        self,
        con: duckdb.DuckDBPyConnection,
        scope: QueryScope,
        intel: bool,
        rollup: bool,
        skip: frozenset[str],
        after: tuple[Collection[str], datetime] | None,
        upto: datetime | None,
        temp: bool,
        head: Head | None = None,
    ) -> list[str]:
        """The query's views: `events` from the scope's files, and the rollup and intel
        tables. `temp` (a kept instance): connection-local objects, dropped before the next
        query defines its own. Returns the files they read, each listed by name (never a
        glob, which the connection lock could not allow without allowing its folder)."""
        dirs = self._source_dirs(scope)
        view = "CREATE TEMP VIEW" if temp else "CREATE VIEW"
        # How a failed Entra sign-in is counted, from the classes in force (D158).
        con.execute(signin_classes.macro_sql())
        # What counts as a Microsoft 365 admin change, one rule (owner, 2026-11-18).
        con.execute(admin_changes.macro_sql())
        # Which account names are people, one rule (owner, 2026-11-27, D292).
        con.execute(persons.macro_sql())
        # What a DNS record is when lookups are counted, and the host in `unmapped` (D294).
        con.execute(ai_hosts.macro_sql())

        def table(sql: str) -> str:
            return sql.replace("CREATE TABLE", "CREATE TEMP TABLE", 1) if temp else sql

        files = self._lake_globs(dirs, scope, skip)
        # Today's folder of a source whose earlier rows are in a partial rollup build is read
        # with a plain `time_observed` filter DuckDB pushes into the scan, so file statistics
        # skip everything up to the cutoff (owner re-time, 2026-11-01: 84,658 rows read to
        # keep a few minutes). The writer files a row by the UTC day of its time, so every
        # row in that folder is on the cutoff's day.
        cut_files: list[str] = []
        if after is not None and after[0]:
            files, cut_files = _split_today(files, after)
        # The first hours of a closed day whose later hours come from the AI rollup, by the
        # time the lake files and filters rows by (the folder is in `skip`, so not above).
        head_files = self._head_files(scope, head)
        if files or cut_files or head_files:
            globs = ", ".join(_sql_str(f) for f in files)
            # Every schema column exists in `events`, typed, even when no file in scope has
            # it yet: a column added later (additive migrations, CLAUDE.md rule 9) reads as
            # NULL in files written before it.
            missing = self._missing_columns(files + cut_files + head_files)
            extra = "".join(
                f", CAST(NULL AS {COLUMNS_BY_NAME[c].duckdb_type}) AS {c}" for c in missing
            )
            parts = []
            if files:
                parts.append(
                    f"SELECT *{extra} FROM "  # noqa: S608  # schema names and escaped server paths only
                    f"read_parquet([{globs}], hive_partitioning = false, union_by_name = true)"
                )
            if cut_files and after is not None:
                listed = ", ".join(_sql_str(f) for f in cut_files)
                parts.append(
                    f"SELECT *{extra} FROM "  # noqa: S608  # schema names, escaped server paths, datetime literal
                    f"read_parquet([{listed}], hive_partitioning = false, union_by_name = true)"
                    f" WHERE time_observed > {_ts(after[1])}"
                )
            if head_files and head is not None:
                listed = ", ".join(_sql_str(f) for f in head_files)
                parts.append(
                    f"SELECT *{extra} FROM "  # noqa: S608  # schema names, escaped server paths, datetime literal
                    f"read_parquet([{listed}], hive_partitioning = false, union_by_name = true)"
                    f" WHERE coalesce(time, time_observed) < {_ts(head[1])}"
                )
            base = "(" + " UNION ALL BY NAME ".join(parts) + ")"
        else:
            con.execute(table(duckdb_create_table_sql("_empty_events")))
            base = "_empty_events"
        where = _time_filter(scope)
        if upto is not None:
            cut = f"time_observed <= {_ts(upto)}"
            where = f"{where} AND {cut}" if where else f" WHERE {cut}"
        con.execute(f"{view} events AS SELECT * FROM {base}{where}")  # noqa: S608  # built from escaped server paths and datetime literals only
        readable = files + cut_files + head_files
        if rollup:
            rdirs = self.rollup_dirs(scope)
            rfiles = [str(f) for d in rdirs for f in sorted(d.glob(ROLLUP_FILES))]
            if rfiles:
                globs = ", ".join(_sql_str(f) for f in rfiles)
                hours = []
                if scope.start is not None:
                    hours.append(f"t >= date_trunc('hour', {_ts(scope.start)})")
                if scope.end is not None:
                    hours.append(f"t <= {_ts(scope.end)}")
                where = (" WHERE " + " AND ".join(hours)) if hours else ""
                con.execute(
                    f"{view} ai_rollup AS SELECT * FROM"  # noqa: S608  # escaped server paths and datetime literals only
                    f" read_parquet([{globs}], hive_partitioning = false){where}"
                )
                readable += rfiles
            else:
                con.execute(table(f"CREATE TABLE ai_rollup ({ROLLUP_COLUMNS})"))
            # Days in the range, and the one before (a span may start the day before).
            lo = (
                (scope.start - timedelta(days=1)).astimezone(UTC).date().isoformat()
                if scope.start is not None
                else ""
            )
            hi = scope.end.astimezone(UTC).date().isoformat() if scope.end is not None else "~"
            idents = [
                str(f)
                for d in rdirs
                for f in sorted(d.glob(f"day=*/{IDENT_FILE}"))
                if lo <= f.parent.name.removeprefix("day=") <= hi
            ]
            # Today so far (D136): use rows and identities per build, labeled by cutoff.
            tdirs = self._today_dirs(scope)
            idents += [str(f) for d in tdirs for f in sorted(d.glob(TODAY_IDENT_FILES))]
            today = [str(f) for d in tdirs for f in sorted(d.glob(TODAY_FILES))]
            if today:
                listed = ", ".join(_sql_str(f) for f in today)
                con.execute(
                    f"{view} ai_today AS SELECT * FROM"  # noqa: S608  # escaped server paths only
                    f" read_parquet([{listed}], hive_partitioning = false, union_by_name = true)"
                )
                readable += today
            else:
                con.execute(table(f"CREATE TABLE ai_today ({ROLLUP_COLUMNS}, label VARCHAR)"))
            mcps = [
                str(f)
                for d in rdirs
                for f in sorted(d.glob(f"day=*/{MCP_FILE}"))
                if lo <= f.parent.name.removeprefix("day=") <= hi
            ]
            if mcps:
                listed = ", ".join(_sql_str(f) for f in mcps)
                con.execute(
                    f"{view} ai_mcp AS SELECT * FROM"  # noqa: S608  # escaped server paths only
                    f" read_parquet([{listed}], hive_partitioning = false)"
                )
                readable += mcps
            else:
                con.execute(table(f"CREATE TABLE ai_mcp ({MCP_COLUMNS})"))
            if idents:
                listed = ", ".join(_sql_str(f) for f in idents)
                # A head day's identities before its cutoff are read from events instead.
                cut = (
                    f" WHERE NOT (list_contains([{', '.join(_sql_str(k) for k in head[0])}],"
                    f" src || '|' || day) AND t < {_ts(head[1])})"
                    if head is not None and head[0]
                    else ""
                )
                con.execute(
                    f"{view} ai_ident AS SELECT * FROM"  # noqa: S608  # escaped server paths, escaped keys, datetime literal
                    f" read_parquet([{listed}], hive_partitioning = false){cut}"
                )
                readable += idents
            else:
                con.execute(table(f"CREATE TABLE ai_ident ({IDENT_COLUMNS})"))
            for name, (_folder, columns) in self._facts.items():
                mdirs = self.rollup_dirs(scope, table=name)
                mfiles = [str(f) for d in mdirs for f in sorted(d.glob(ROLLUP_FILES))]
                if mfiles:
                    globs = ", ".join(_sql_str(f) for f in mfiles)
                    con.execute(
                        f"{view} {name} AS SELECT * FROM"  # noqa: S608  # fixed table names, escaped server paths
                        f" read_parquet([{globs}], hive_partitioning = false)"
                    )
                    readable += mfiles
                else:
                    con.execute(table(f"CREATE TABLE {name} ({columns})"))
        if intel:
            if self._intel is not None and self._intel.is_file():
                con.execute(
                    f"{view} threat_intel AS SELECT indicator, type, feed, threat,"  # noqa: S608  # escaped server path only
                    f" first_seen, last_seen FROM read_parquet({_sql_str(str(self._intel))})"
                )
                readable.append(str(self._intel))
            else:
                con.execute(table(f"CREATE TABLE threat_intel ({INTEL_COLUMNS})"))
        return readable


def _select_only(con: duckdb.DuckDBPyConnection, sql: str) -> None:
    """DuckDB's own parser must see exactly one SELECT (WITH, UNION, FROM-first, and
    DESCRIBE or SUMMARIZE of a query parse as SELECT). The guard already refused
    everything else with sqlglot; this is the check with the parser that runs the query,
    so a parser difference cannot carry a COPY, CREATE, ATTACH, SET, or PRAGMA through
    (T2, ADR-0047)."""
    try:
        statements = con.extract_statements(sql)
    except duckdb.Error as exc:
        raise QueryRejectedError("Could not parse SQL as a single SELECT statement") from exc
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise QueryBlockedError("Statement not allowed: only SELECT or WITH ... SELECT can run")


def _rows_read(con: duckdb.DuckDBPyConnection) -> int | None:
    """Rows the last query scanned, from its profile; None when it has none."""
    try:
        info = json.loads(con.get_profiling_information(format="json"))
        v = info.get("cumulative_rows_scanned")
        return int(v) if v is not None else None
    except (duckdb.Error, ValueError, TypeError):
        return None


def _vanished(exc: BaseException) -> bool:
    """A file the query was planned with is gone: DuckDB's IO error for a missing file."""
    text = str(exc)
    kind = exc.engine_error if isinstance(exc, QueryFailedError) else type(exc).__name__
    return kind == "IOException" and (
        "No files found" in text or "No such file" in text or "Cannot open file" in text
    )


def _drop_temp(con: duckdb.DuckDBPyConnection) -> None:
    """Remove the last query's views and tables from a kept instance."""
    for (name,) in con.execute(
        "SELECT view_name FROM duckdb_views() WHERE temporary AND NOT internal"
    ).fetchall():
        con.execute(f'DROP VIEW IF EXISTS temp."{name}"')
    for (name,) in con.execute("SELECT table_name FROM duckdb_tables() WHERE temporary").fetchall():
        con.execute(f'DROP TABLE IF EXISTS temp."{name}"')


def _time_filter(scope: QueryScope) -> str:
    clauses = []
    if scope.start is not None:
        clauses.append(f"coalesce(time, time_observed) >= {_ts(scope.start)}")
    if scope.end is not None:
        clauses.append(f"coalesce(time, time_observed) <= {_ts(scope.end)}")
    return (" WHERE " + " AND ".join(clauses)) if clauses else ""


def _split_today(
    files: list[str], after: tuple[Collection[str], datetime]
) -> tuple[list[str], list[str]]:
    """(the other patterns, the cutoff day's folder of each source in `after`). A whole
    source's pattern is opened into its day folders so that day can be read apart."""
    sources = set(after[0])
    day0 = after[1].astimezone(UTC).date().isoformat()
    rest: list[str] = []
    cut: list[str] = []
    for f in files:
        path = Path(f)
        if f.endswith(LAKE_FILES) and path.parent.parent.name.removeprefix("source=") in sources:
            src = path.parent.parent
            for day_dir in sorted(src.glob("day=*")):
                if not any(day_dir.glob(DAY_FILES)):
                    continue
                (cut if day_dir.name == f"day={day0}" else rest).append(str(day_dir / DAY_FILES))
            continue
        day_dir = path.parent
        source = day_dir.parent.name.removeprefix("source=")
        if source in sources and day_dir.name == f"day={day0}":
            cut.append(f)
        else:
            rest.append(f)
    return rest, cut


def _shown(guarded: Any) -> str:
    """The guarded SQL as a result reports it: with the LIMIT the caller sees."""
    if guarded.applied_limit is None:
        return str(guarded.sql)
    return str(guarded.sql).rsplit("LIMIT", 1)[0] + f"LIMIT {guarded.applied_limit - 1}"


def _ts(value: datetime) -> str:
    # Formatted from a datetime object, never from user text.
    return f"TIMESTAMPTZ '{utc(value).isoformat()}'"


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, bytes | bytearray):
        return value.hex()
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return value


def _shutdown_at_exit(ref: weakref.ReferenceType[QueryEngine]) -> None:
    """atexit: the same clean stop when the process ends without the app's shutdown (a
    script, a test process, a crash of the event loop). Python runs this before it
    finalizes threads."""
    engine = ref()
    if engine is not None:
        engine.shutdown(wait_s=5.0)
