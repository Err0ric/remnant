"""Stored Monthly reports (ADR-0058 decision rows 4, 12, 13, 19, and 20): generate one,
keep its figures, and list and read them by the read rule.

Generating reads the month once (`report.monthly`), compares each figure with the stored
report of the month before (`month_before`), and stores the figures as JSON, in their own
order, with the SHA-256 of that text; opening a report reads its row only, so a number
never moves once shown. Nothing updates or deletes a row. One report is generated at a
time per install, and only when the month can be made (`why_off`); on any failure nothing
is stored. A report is read by an Admin, or by anyone who may read every source it read;
any other is not listed (`restricted`, a flag and never a count) and is not found. No
model is called (decision row 18).
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import TypeAdapter

from app.ai.rollup import AiRollup
from app.auth.users import User
from app.core import clock
from app.core.errors import (
    AppError,
    NotFoundError,
    ReportBusyError,
    ReportNoSourceError,
    ReportNotOpenError,
    ReportNotWholeError,
    ReportZoneError,
)
from app.engine.views import permitted_sources
from app.ingest.retention import kept_from
from app.meta.db import MetaDB
from app.search.report import (
    Deps,
    Figures,
    NotWhole,
    month,
    monthly,
    opens_at,
    report_sources,
    risk_figures,
    top_risks,
    whole,
)
from app.search.report_text import COMPARED, VERSION, AddedInMonth, Comparison, NotCompared

FIGURES: TypeAdapter[Figures] = TypeAdapter(Figures)
# The figures compared with the month before: the funnel's four (`COMPARED`) and the levels
# of top risk check 5, each with the group of figures that read it and its field there.
COMPARE = {
    "events": ("health", "events"),
    "matched": ("detections", "events"),
    "alerts": ("alerts", "opened"),
    "still_open": ("alerts", "opened_open"),
    "by_top_level": ("detections", "by_top_level"),
}
_JSON = ("sources_in_scope", "figure_sources", "retention_marks", "compared_with")
_INSERT = (
    "INSERT INTO reports (report_id, month, timezone, author_id, generated_at, sources_in_scope,"
    " figure_sources, retention_marks, compared_with, template_version, figures, sha256)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SELECT = (
    "SELECT r.report_id, r.month, r.timezone, r.author_id, r.generated_at, r.sources_in_scope,"
    " r.figure_sources, r.retention_marks, r.compared_with, r.template_version, r.figures,"
    " r.sha256, u.username FROM reports r LEFT JOIN users u ON u.user_id = r.author_id"
)
_NEWEST = " ORDER BY r.month DESC, r.generated_at DESC, r.report_id DESC"
BUSY = "A report is being generated"
RECALCULATING = "The AI usage numbers are being recalculated; generate the report when that ends"


@dataclass(frozen=True, slots=True)
class Stored:
    """One stored report as its row holds it; `figures` is the text `sha256` is of."""

    report_id: str
    month: str  # YYYY-MM in `timezone`
    timezone: str
    author_id: str
    generated_at: str
    sources_in_scope: list[str]
    figure_sources: dict[str, list[str]]  # compared figure key to the sources it read
    retention_marks: dict[str, str | None]  # source to the kept-from day it was checked with
    compared_with: dict[str, dict[str, Any]]  # figure key to its month before (`month_before`)
    template_version: int
    figures: str
    sha256: str
    author: str | None = field(default=None, kw_only=True)  # the author's user name, when read

    def parsed(self) -> Figures:
        return FIGURES.validate_json(self.figures)


_COLUMNS = [x.name for x in fields(Stored) if x.name != "author"]  # the table's, in order


def canonical(f: Figures) -> str:
    """The figures as compact JSON in their own order: a session's flags and the levels keep
    the order they are said in, so the stored report reads as it did when made."""
    return json.dumps(
        FIGURES.dump_python(f, mode="json"), separators=(",", ":"), ensure_ascii=False
    )


def figure_sources(f: Figures) -> dict[str, list[str]]:
    """Per compared figure, the sources it was counted over: the report's own, as in every
    stored report. Never the sources a section's note names (`DetectionFigures.sources`, the
    matched rules'): a month whose matches fell on fewer sources is still compared."""
    return {key: list(f.sources) for key in COMPARE}


def _may_read(allowed: list[str] | None, sources: list[str]) -> bool:
    """The read rule (decision row 12): an Admin (`allowed` None), or every source read."""
    return allowed is None or set(sources) <= set(allowed)


class ReportStore:
    def __init__(self, meta: MetaDB) -> None:
        self.meta = meta
        self.lock = threading.Lock()  # one generation at a time per install (row 20)

    def put(
        self,
        f: Figures,
        author_id: str,
        marks: dict[str, str | None],
        compared: dict[str, dict[str, Any]],
    ) -> Stored:
        text = canonical(f)
        row = Stored(
            str(uuid.uuid4()), f"{f.start:%Y-%m}", f.timezone, author_id,
            f.generated_at.isoformat(), list(f.sources), figure_sources(f), marks, compared,
            VERSION, text, hashlib.sha256(text.encode()).hexdigest(),
        )  # fmt: skip
        values = [json.dumps(getattr(row, k)) if k in _JSON else getattr(row, k) for k in _COLUMNS]
        with self.meta.connect() as con:
            con.execute(_INSERT, values)
        return row

    def readable(self, user: User) -> tuple[list[Stored], bool]:
        """The reports `user` may read, newest month first, and whether any other exists."""
        every = self._rows(_SELECT + _NEWEST)
        allowed = permitted_sources(self.meta, user)
        mine = [r for r in every if _may_read(allowed, r.sources_in_scope)]
        return mine, len(mine) < len(every)

    def get(self, report_id: str, user: User) -> Stored:
        """The report, or NotFoundError when there is none or `user` may not read it."""
        rows = self._rows(_SELECT + " WHERE r.report_id = ?", (report_id,))
        if not rows or not _may_read(permitted_sources(self.meta, user), rows[0].sources_in_scope):
            raise NotFoundError("No such report")
        return rows[0]

    def made(self, name: str, tz: str, author_id: str) -> str | None:
        """The newest report of month `name` in zone `tz` by `author_id`: its id, or None."""
        with self.meta.connect() as con:
            row = con.execute(
                "SELECT report_id FROM reports WHERE month = ? AND timezone = ? AND author_id = ?"
                " ORDER BY generated_at DESC LIMIT 1",
                (name, tz, author_id),
            ).fetchone()
        return None if row is None else str(row[0])

    def _rows(self, sql: str, args: tuple[str, ...] = ()) -> list[Stored]:
        with self.meta.connect() as con:
            rows = con.execute(sql, args).fetchall()
        return [
            Stored(
                *(json.loads(v) if k in _JSON else v for k, v in zip(_COLUMNS, r, strict=False)),
                author=r[-1],
            )
            for r in rows
        ]


# --- the month before (decision row 4, numbers row 15) -------------------------------------


def month_before(store: ReportStore, author: User, f: Figures) -> dict[str, dict[str, Any]]:
    """Per figure of COMPARE, the newest stored report of the calendar month before, in the
    same zone, that read the same sources for that figure and that `author` may read: its
    id and the figure as stored (no query, no recount). Else why not: a source the figure
    reads was added in the month, a report of that month read other sources, or none."""
    first = f.start.astimezone(clock.zone(f.timezone)).date()
    name = f"{first - timedelta(days=1):%Y-%m}"
    mine, _ = store.readable(author)
    candidates = [r for r in mine if r.month == name and r.timezone == f.timezone]
    parsed = {r.report_id: r.parsed() for r in candidates}
    out: dict[str, dict[str, Any]] = {}
    for key, sources in figure_sources(f).items():
        same = (r for r in candidates if sorted(r.figure_sources.get(key, [])) == sorted(sources))
        if (r := next(same, None)) is not None:
            group, attr = COMPARE[key]
            out[key] = {"report_id": r.report_id,
                        "value": getattr(getattr(parsed[r.report_id], group), attr)}  # fmt: skip
        elif added := sorted(s for s in sources if s in f.health.added):
            out[key] = {"added": added[0]}
        else:
            out[key] = {"why": "other_sources" if candidates else "no_report"}
    return out


def comparison(compared: dict[str, dict[str, Any]]) -> Comparison:
    """The funnel's comparison for the sentences (`report_text.render`) from what
    `month_before` stored."""
    out: dict[str, int | NotCompared | AddedInMonth] = {}
    for key in COMPARED:
        c = compared.get(key, {"why": "no_report"})
        out[key] = (
            c["value"] if "value" in c
            else AddedInMonth(c["added"]) if "added" in c
            else NotCompared(c["why"])
        )  # fmt: skip
    return out


# --- generating (decision rows 3, 19, 20; question 18) --------------------------------------

Reason = Literal["zone", "not_open", "busy", "recalculating", "no_source", "not_whole"]
ERRORS: dict[Reason, type[AppError]] = {
    "zone": ReportZoneError,
    "not_open": ReportNotOpenError,
    "busy": ReportBusyError,
    "recalculating": ReportBusyError,
    "no_source": ReportNoSourceError,
    "not_whole": ReportNotWholeError,
}


@dataclass(frozen=True, slots=True)
class Off:
    """Why a month's report cannot be generated now, for the list and the refusal."""

    reason: Reason
    detail: str
    opens_at: datetime | None = None
    not_whole: list[NotWhole] = field(default_factory=list)


def last_month(tz: str, now: datetime) -> str:
    """The month before `now`'s in the install's zone, YYYY-MM: the one Generate offers."""
    first = now.astimezone(clock.zone(tz)).date().replace(day=1)
    return f"{first - timedelta(days=1):%Y-%m}"


def why_off(
    deps: Deps, rollup: AiRollup, author: User, name: str, now: datetime, busy: bool
) -> Off | None:
    """Why `author` cannot generate month `name` (YYYY-MM) now, the first that holds: a zone
    off the hour, before 40 hours after the month, a report being generated (`busy`), the
    AI rollup recalculating, no source of the author's view set up before the month ended,
    or a source of it that no longer keeps the whole month. None: it can be generated."""
    try:
        m = month(deps.tz, int(name[:4]), int(name[5:]))
    except ReportZoneError as e:
        return Off("zone", str(e))
    opens = opens_at(m)
    if now < opens:
        when = f"{opens:%B} {opens.day} at {opens:%H:%M}"
        return Off(
            "not_open", f"The report for {m.start:%B %Y} can be generated from {when}", opens
        )
    if busy:
        return Off("busy", BUSY, opens)
    if rollup.rebuilding():
        return Off("recalculating", RECALCULATING, opens)
    read = report_sources(permitted_sources(deps.meta, author), deps.sources, m)
    if not read:
        return Off("no_source", f"No source you can read was set up before the end of "
                   f"{m.start:%B %Y}", opens)  # fmt: skip
    if short := whole(deps.meta, read, deps.sources, m):
        names = ", ".join(s.source_id for s in short)
        return Off("not_whole", f"These sources no longer keep all of {m.start:%B %Y}: {names}",
                   opens, short)  # fmt: skip
    return None


def generate(
    deps: Deps, store: ReportStore, rollup: AiRollup, author: User, name: str, now: datetime
) -> Stored:
    """Make and store `author`'s report of month `name` (YYYY-MM) over their view now. A
    refusal raises the typed error of `why_off`'s reason, and a read that fails its own;
    either way nothing is stored."""
    if not store.lock.acquire(blocking=False):
        raise ReportBusyError(BUSY)
    try:
        if off := why_off(deps, rollup, author, name, now, busy=False):
            raise ERRORS[off.reason](off.detail)
        m = month(deps.tz, int(name[:4]), int(name[5:]))
        f = monthly(deps, author, permitted_sources(deps.meta, author), m, now)
        compared = month_before(store, author, f)
        before = compared["by_top_level"].get("value")
        f = replace(f, risks=top_risks(risk_figures(f, before)))
        marks = {s: None if (d := kept_from(deps.meta, s)) is None else d.isoformat()
                 for s in f.sources}  # fmt: skip
        return store.put(f, author.user_id, marks, compared)
    finally:
        store.lock.release()
