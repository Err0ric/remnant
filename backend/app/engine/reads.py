"""What a query reads: its scope (sources and time range, computed server-side, CLAUDE.md
rule 13), the lake and rollup files of that scope with what their Parquet footers say (no
rows read), and the views, tables, and SQL macros a query connection gets over them."""

import glob
import os
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from app.core import lake_files
from app.core.schema import COLUMN_NAMES, COLUMNS_BY_NAME, duckdb_create_table_sql
from app.core.times import utc
from app.engine import admin_changes, ai_hosts, persons, signin_classes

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


LAKE_FILES = "day=*/part-*.parquet"  # under each source=<id> folder
DAY_FILES = "part-*.parquet"  # under each day=<date> folder
NO_TIME = datetime.min.replace(tzinfo=UTC)  # `_time_max` of a file with no time at all
# The AI rollup's today so far (D136): rollup/ai/today/source=<id>/part-<n>.parquet and
# ident-<n>.parquet, one pair per build, each row labeled with its build.
TODAY_DIR = "today"
TODAY_FILES = "part-*.parquet"
TODAY_IDENT_FILES = "ident-*.parquet"
ROLLUP_FILES = "day=*/part-*.parquet"  # under rollup/ai/source=<id> and rollup/m365/source=<id>
# Who or which machine had an address, per closed day (`app.ai.addresses.IDENT_RAW`,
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


def _scoped(root: Path, scope: QueryScope) -> list[Path]:
    """The `source=<id>` folders under `root` that the scope may read (rule 13)."""
    dirs = sorted(d for d in root.glob("source=*") if d.is_dir())
    if scope.sources is not None:
        wanted = set(scope.sources)
        dirs = [d for d in dirs if d.name.removeprefix("source=") in wanted]
    return dirs


def _day_range(scope: QueryScope) -> tuple[str, str]:
    """The first and last day folder (UTC) a scope's time range touches."""
    first = scope.start.astimezone(UTC).date().isoformat() if scope.start else ""
    last = scope.end.astimezone(UTC).date().isoformat() if scope.end else "9999-12-31"
    return first, last


def _footer[K, T](
    cache: dict[K, tuple[int, T | None]], key: K, path: str | Path, read: Callable[[], T | None]
) -> tuple[int, T | None] | None:
    """What `read` finds in a Parquet footer, kept in `cache` per file version (its
    modification time) as (version, value); the value is None when the footer cannot be
    read. None when the file is gone."""
    try:
        stamp = os.stat(path).st_mtime_ns
    except OSError:
        return None
    hit = cache.get(key)
    if hit is None or hit[0] != stamp:
        try:
            value = read()
        except (OSError, ValueError, pa.ArrowException):
            value = None
        if len(cache) > 50_000:
            cache.clear()
        cache[key] = hit = (stamp, value)
    return hit


class QueryReads:
    """The file lists, footer facts, and views of `QueryEngine`, which sets these attributes."""

    _lake: Path
    _rollup: Path | None
    _facts: dict[str, tuple[Path | None, str]]
    _columns_cache: dict[tuple[str, int], frozenset[str]]
    _tpl_cache: dict[tuple[Path, str], tuple[int, list[tuple[Any, Any]] | None]]
    _time_cache: dict[Path, tuple[int, datetime | None]]
    _tmax_cache: dict[Path, tuple[int, datetime | None]]
    _rows_cache: dict[str, tuple[int, int | None]]
    _intel: Path | None

    def sources_in(self, scope: QueryScope) -> list[str]:
        """Sources with data that a query in this scope would read. Lake truth, so a
        source removed from configuration but still holding data is included."""
        return [d.name.removeprefix("source=") for d in self._source_dirs(scope)]

    def _source_dirs(self, scope: QueryScope) -> list[Path]:
        if not self._lake.is_dir():
            return []
        dirs = _scoped(self._lake, scope)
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
        def read() -> list[tuple[Any, Any]] | None:
            meta = pq.read_metadata(path)
            col = meta.schema.names.index(column)
            stats = [meta.row_group(i).column(col).statistics for i in range(meta.num_row_groups)]
            if not all(st is not None and st.has_min_max for st in stats):
                return None
            text = column != "class_uid"
            return [
                (str(st.min), str(st.max)) if text else (st.min, st.max)
                for st in stats
                if st is not None
            ]

        hit = _footer(self._tpl_cache, (path, column), path, read)
        if hit is None:
            return False
        if hit[1] is None:
            return True
        want = [int(v) for v in values] if column == "class_uid" else list(values)
        try:
            return any(lo <= t <= hi for lo, hi in hit[1] for t in want)
        except TypeError:  # statistics of another type than the column should have
            return True

    def _time_min(self, path: Path) -> datetime | None:
        def read() -> datetime | None:
            low: datetime | None = None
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
            return low

        hit = _footer(self._time_cache, path, path, read)
        return hit[1] if hit else None

    def _time_max(self, path: Path) -> datetime | None:
        """The latest `coalesce(time, time_observed)` a file can hold, over its row groups.
        In a row group whose `time` has no NULL, every row sorts by its `time`, so the
        maximum of `time` bounds it alone (old events ingested today do not count as new);
        otherwise some rows sort by `time_observed` and the higher of both maxima bounds it.
        None: unknown (no statistics). NO_TIME: the file holds no time at all."""

        def read() -> datetime | None:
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
            return best

        hit = _footer(self._tmax_cache, path, path, read)
        return hit[1] if hit else None

    def file_rows(self, path: str) -> int | None:
        """Rows in one lake file, from its Parquet footer (cached per file version); None
        when it cannot be read."""
        hit = _footer(self._rows_cache, path, path, lambda: pq.read_metadata(path).num_rows)
        return hit[1] if hit else None

    def first_days(self, scope: QueryScope) -> dict[str, str]:
        """Each source in scope -> its earliest day folder with files, inside the range."""
        first, last = _day_range(scope)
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
        return _scoped(root, scope)

    def rollup_dirs(self, scope: QueryScope, table: str | None = None) -> list[Path]:
        """Rollup folders of the sources in scope: the same scope as `events`, so the rollup
        never shows a source the caller may not read (ADR-0035 row 4). `table`: a fact
        rollup's instead of the AI rollup's."""
        root = self._facts.get(table, (None, ""))[0] if table else self._rollup
        if root is None or not root.is_dir():
            return []
        return [d for d in _scoped(root, scope) if any(d.glob(ROLLUP_FILES))]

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
        first, last = _day_range(scope)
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


def _time_filter(scope: QueryScope) -> str:
    clauses = []
    if scope.start is not None:
        clauses.append(f"coalesce(time, time_observed) >= {_ts(scope.start)}")
    if scope.end is not None:
        clauses.append(f"coalesce(time, time_observed) <= {_ts(scope.end)}")
    return (" WHERE " + " AND ".join(clauses)) if clauses else ""


def _ts(value: datetime) -> str:
    # Formatted from a datetime object, never from user text.
    return f"TIMESTAMPTZ '{utc(value).isoformat()}'"


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
