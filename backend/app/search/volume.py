"""Events per source and hour on the caller's `events` view (ADR-0058 numbers row 1), and
reads of one row per source with room for every source.

Health's 24 hours and 7-day baseline read it (`OverviewService._volume`), and the Monthly
report reads its month the same way. Each row is one source with its hours and counts as
two lists, so the row count is the number of sources, never sources times hours (a row
limit on hours dropped the last sources' newest hours with no sign, #813), and a month of
hours needs no reading in parts. Its LIMIT is the number of sources the scope reads, so the
engine's default row limit never leaves sources out.
"""

from dataclasses import replace
from datetime import datetime
from typing import Any

from app.core.errors import QueryFailedError
from app.core.times import utc_of
from app.engine.duckdb import QueryEngine, QueryResult, QueryScope

VOLUME_SQL = (
    "SELECT source_id, list(hour ORDER BY hour), list(n ORDER BY hour) FROM ("
    "SELECT source_id, date_trunc('hour', coalesce(time, time_observed)) AS hour,"
    " count(*) AS n FROM events GROUP BY 1, 2) GROUP BY 1 ORDER BY 1 LIMIT $rows"
)


def hourly(
    engine: QueryEngine, allowed: list[str] | None, start: datetime, next: datetime
) -> tuple[list[tuple[str, datetime, int]], list[str]]:
    """(source, hour in UTC, events) for each hour with events, `start <= hour < next`,
    by source then hour, on the sources `allowed` (None: every source); and the sources the
    read covered. Health passes its `now` as `next`, so its current hour is in."""
    scope = QueryScope(sources=allowed, start=start, end=next)
    result = per_source(engine, VOLUME_SQL, scope, page=True)
    rows = [
        (str(r[0]), at, int(n))
        for r in result.rows
        for at, n in ((utc_of(h), n) for h, n in zip(r[1], r[2], strict=True))
        if start <= at < next
    ]
    return rows, list(result.sources)


def per_source(
    engine: QueryEngine,
    sql: str,
    scope: QueryScope,
    params: dict[str, Any] | None = None,
    **options: Any,
) -> QueryResult:
    """Run `sql`, at most one row per source and ending in `LIMIT $rows`, on the sources
    `scope` holds data for, listed first, with a row of room for each: every source is
    read, however many. An answer still cut (past the engine's maximum) or with more rows
    than sources is a bug, raised, never part of the sources. `options` go to `run`."""
    sources = engine.sources_in(scope)
    values = (params or {}) | {"rows": len(sources) + 1}
    result = engine.run(sql, replace(scope, sources=sources), values, **options)
    if result.truncated or len(result.rows) > len(sources):
        raise QueryFailedError("A read of one row per source gave more rows than sources.")
    return result
