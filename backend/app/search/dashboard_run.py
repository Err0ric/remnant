"""How the Dashboard sections read events: fixed SQL on the caller's view (rule 13) through
the guard, with closed days from a fact rollup where one has them (ADR-0041, D135)."""

from __future__ import annotations

import re
import threading
from datetime import UTC, datetime
from typing import Any

from app.core import clock
from app.engine.duckdb import QueryEngine, QueryScope

TIMEOUT_S = 20.0


def fact_run(run: _Run, sources: list[str], rollup: Any) -> tuple[_Run, bool]:
    """A run over a fact rollup's days for `sources`: closed days wholly in range, and
    today's rows observed by its cutoff (D135); the rest from events. The flag says
    whether any rollup day is read."""
    scope = QueryScope(sources, run.scope.start, run.scope.end)
    covered = rollup.covered(scope) if rollup is not None else []
    part = rollup.today(scope) if rollup is not None else None
    keys = covered + (part[0] if part else [])
    lo = run.scope.start or datetime(1970, 1, 1, tzinfo=UTC)
    hi = run.scope.end or clock.now()
    params = {**run.params, "covered": keys, "fact_lo": lo, "fact_hi": hi}
    after = (part[1], part[2]) if part else None
    return _Run(run.engine, run.scope, params, covered, after), bool(keys)


class _Run:
    """Runs fixed SQL on one scope and remembers the sources read."""

    def __init__(
        self,
        engine: QueryEngine,
        scope: QueryScope,
        params: dict[str, Any],
        skip_days: list[str] | None = None,
        after: tuple[list[str], datetime] | None = None,
    ) -> None:
        self.engine, self.scope, self.params = engine, scope, params
        # Days read from a fact rollup (ADR-0041), left out of `events`; and sources whose
        # rows observed by a cutoff today come from the rollup too (D135).
        self.skip = skip_days or []
        self.after = after
        self.read: set[str] = set()
        self._lock = threading.Lock()  # runs may come from several threads

    def events(self, sql: str, sources: list[str]) -> list[list[Any]]:
        """Run on events for every day in scope, rollup days included."""
        return self._go(sql, sources, [], {}, fresh=True)

    def __call__(self, sql: str, sources: list[str], **extra: Any) -> list[list[Any]]:
        return self._go(sql, sources, self.skip, extra)

    def since(self, sql: str, sources: list[str], start: datetime, **extra: Any) -> list[list[Any]]:
        """Run on events from `start` (never before the scope's own start) to the scope's
        end: a narrower read of the same view, for lookups whose rows are known to be later."""
        return self._go(sql, sources, self.skip, extra, start=start)

    def _go(
        self,
        sql: str,
        sources: list[str],
        skip: list[str],
        extra: dict[str, Any],
        fresh: bool = False,
        start: datetime | None = None,
    ) -> list[list[Any]]:
        if not sources:
            return []
        lo = self.scope.start
        if start is not None:
            lo = start if lo is None else max(lo, start)
        scope = QueryScope(sources=sources, start=lo, end=self.scope.end)
        # DuckDB takes exactly the parameters a statement names.
        params = {k: v for k, v in {**self.params, **extra}.items() if re.search(rf"\${k}\b", sql)}
        res = self.engine.run(
            sql,
            scope,
            params,
            timeout_s=TIMEOUT_S,
            rollup=bool(skip) or (self.after is not None and not fresh),
            skip_days=skip,
            name="dashboard",
            after=None if fresh else self.after,
            page=True,
        )
        with self._lock:
            self.read |= set(res.sources)
        return res.rows


def first_events(run: _Run, sources: list[str]) -> dict[str, datetime]:
    """When each source's data starts in scope, from file statistics (no rows read):
    only "did it start inside the window before" depends on it."""
    scope = QueryScope(sources, run.scope.start, run.scope.end)
    found = run.engine.first_times(scope)
    with run._lock:
        run.read |= set(found)
    return found
