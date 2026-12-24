"""The SQL each Ask answer produced, held for a short while so it can run (ADR-0042 slice
1a). The client runs an answer by its id, never by sending SQL back: what runs is exactly
what the model wrote and the self-check passed, for the person who asked, while they may
still read every source they could when they asked."""

from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.core.errors import NotFoundError
from app.engine.views import covers
from app.search.ask_summary import Sample

KEEP_FOR = timedelta(minutes=30)
KEEP_AT_MOST = 500


@dataclass(frozen=True, slots=True)
class AskRun:
    ask_id: str
    user_id: str
    sql: str
    start: datetime | None
    end: datetime | None
    sources: list[str] | None  # the client's filter; the scope is rebuilt from grants
    call_ids: list[str]
    at: datetime
    held: list[str] | None  # the sources the asker could read when they asked (None: all)
    origin: str = "generated"  # or a library query, "<pack>/<id>@<version>" (slice 1b)
    question: str = field(default="", repr=False)
    params: dict[str, str | int | float | bool] = field(default_factory=dict)
    provider_id: str = ""  # the provider that answered; the summary uses the same one
    template: str | None = None  # a library query's headline template (`answer`)
    drill: Drill | None = None  # a library query with group keys: "Show events" per row
    tz: str | None = None  # the asker's time zone, for times in the headline
    # For the "What was counted" line (item 21): the library entry's words (what was
    # counted, one row, many rows) and the time the question named ("today"), if any.
    counted: tuple[str, str, str] | None = None
    window: str | None = None
    empty: str | None = None  # a library query's words for no rows (D274)


@dataclass(frozen=True, slots=True)
class Drill:
    """What "Show events" needs (D173): the library query's own SQL (not the filtered
    wrapper Ask ran), its group keys, and its parameter values."""

    sql: str
    keys: list[str]
    params: dict[str, str | int | float | bool]
    # Ask's own filters on the output (a person, an address), carried so a row's count is
    # the number of events it opens (D174): (output column, condition).
    filters: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Ran:
    """What the run returned, kept for the answer step (slice 1c): the rows a model may
    see, never sent back by the client, and the sources the query read."""

    sample: Sample | None
    sources: list[str]
    headline: str
    start: datetime | None = None  # the window the run read
    end: datetime | None = None


class AskRuns:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kept: OrderedDict[str, AskRun] = OrderedDict()
        self._ran: dict[str, Ran] = {}

    def keep(
        self,
        user_id: str,
        sql: str,
        start: datetime | None,
        end: datetime | None,
        sources: list[str] | None,
        call_ids: list[str],
        now: datetime,
        held: list[str] | None,
        question: str = "",
        origin: str = "generated",
        params: dict[str, str | int | float | bool] | None = None,
        provider_id: str = "",
        template: str | None = None,
        drill: Drill | None = None,
        tz: str | None = None,
        counted: tuple[str, str, str] | None = None,
        window: str | None = None,
        empty: str | None = None,
    ) -> AskRun:
        run = AskRun(
            str(uuid.uuid4()), user_id, sql, start, end, sources, list(call_ids), now, held,
            origin=origin, question=question, params=dict(params or {}),
            provider_id=provider_id, template=template, drill=drill, tz=tz,
            counted=counted, window=window, empty=empty,
        )  # fmt: skip
        with self._lock:
            self._kept[run.ask_id] = run
            while len(self._kept) > KEEP_AT_MOST:
                gone, _ = self._kept.popitem(last=False)
                self._ran.pop(gone, None)
        return run

    def ran(self, ask_id: str, result: Ran) -> None:
        with self._lock:
            if ask_id in self._kept:
                self._ran[ask_id] = result

    def result(
        self, ask_id: str, user_id: str, now: datetime, allowed: list[str] | None
    ) -> tuple[AskRun, Ran]:
        """The run and what it returned, for the person who asked, while fresh."""
        run = self.get(ask_id, user_id, now, allowed)
        with self._lock:
            got = self._ran.get(ask_id)
        if got is None:
            raise NotFoundError("Run the query first")
        return run, got

    def get(self, ask_id: str, user_id: str, now: datetime, allowed: list[str] | None) -> AskRun:
        """The answer, only for the person who asked, only while it is fresh, and only when
        `allowed`, the sources they may read now, cover those they could when they asked.
        Its query reads no others (`_run`), so its rows are covered too."""
        with self._lock:
            run = self._kept.get(ask_id)
        mine = run is not None and run.user_id == user_id and covers(allowed, run.held)
        if run is None or not mine or now - run.at > KEEP_FOR:
            raise NotFoundError("That answer has expired or your access changed. Ask again.")
        return run
