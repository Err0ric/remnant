"""/api/reports: the Monthly report (ADR-0058), stored when generated and read from its
stored row only (decision rows 12, 13, 16, 20). Router only.

Admins and Analysts generate over their own view; an Auditor reads only (D220). A report
is listed and opened for an Admin, or for anyone who may read every source it read; any
other is left out of the list (`restricted`, never a count) and answers 404. No route
changes or deletes a stored report. Generating writes `report.generate`, opening one
`report.view`, and each print `report.print` (posted from the page's `beforeprint`). The
request names a month only: no source list comes from the client.
"""

import json
from dataclasses import asdict
from datetime import date
from typing import Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.ai import flags
from app.api.access import AdminUser, AnalystUser, CurrentUser, audit
from app.api.ai_watch import FailingOut, failing_out
from app.auth.users import User
from app.core import clock
from app.core.errors import AppError
from app.engine.views import permitted_sources
from app.search.report import Deps, keeps_too_few
from app.search.report_run import MonthlyRun, RunState, owner, set_owner
from app.search.report_store import Off, Stored, comparison, generate, last_month, why_off
from app.search.report_text import render

router = APIRouter(tags=["reports"])


class GenerateIn(BaseModel):
    month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")  # YYYY-MM in the install's zone


class ReportRow(BaseModel):
    report_id: str
    month: str
    timezone: str
    author: str | None
    generated_at: str
    sources: list[str]
    template_version: int


class NotWholeOut(BaseModel):
    source_id: str
    reason: str
    days: int
    kept_from: str | None
    raised_on: str | None


class OffOut(BaseModel):
    reason: str  # zone, not_open, busy, recalculating, no_source, not_whole (`why_off`)
    detail: str
    opens_at: str | None
    not_whole: list[NotWholeOut]


class GenerateState(BaseModel):
    month: str  # last month, the one Generate offers
    allowed: bool  # the caller's role generates (Admin, Analyst: as `AnalystUser`)
    off: OffOut | None  # None: it can be generated now


class MonthlyRunOut(BaseModel):
    """ "Make the report each month" (decision row 19): who it runs as and how last month's
    run stands. `failure` is the record Health's "Background checks failing" shows."""

    owner: str | None  # the Admin it runs as; None: off
    month: str
    state: str  # off | waiting | made | failing
    detail: str | None  # waiting: why, in `why_off`'s words
    report_id: str | None  # made
    # Health's record, built by the same `failing_out`; `extra` has the month, the reason
    # code, and whether the run stopped trying.
    failure: FailingOut | None
    opens_at: str | None  # when the run makes last month's report, in the install's zone
    timezone: str  # the install's zone


class MonthlyRunIn(BaseModel):
    on: bool


class ReportList(BaseModel):
    reports: list[ReportRow]
    restricted: bool  # a report read a source the caller may not read (D243: never a count)
    keeps_fewer: list[str]  # the caller's sources that keep fewer than 38 days (decision row 3)
    # The caller's sources set up now, which `keeps_fewer` is judged over ("None of your 3
    # sources") and a report covering all of them is "All 3 sources".
    sources: list[str]
    generate: GenerateState
    monthly_run: MonthlyRunOut | None  # Admins only


class ReportOut(ReportRow):
    figure_sources: dict[str, list[str]]
    retention_marks: dict[str, str | None]
    compared_with: dict[str, dict[str, Any]]
    figures: dict[str, Any]
    text: dict[str, Any]  # the sentences, in the stored report's own wording version
    sha256: str
    hash_prefix: str  # the foot line's first 12 characters of `sha256`
    # The fewest days a source it read keeps now, so a link says until when a day of the month
    # is kept (decision row 3); None when none of them is set up now. Read when opened.
    keep_days: int | None
    flag_labels: dict[str, str]  # each scored flag's name, as AI usage shows it


def _iso(t: date | None) -> str | None:
    return None if t is None else t.isoformat()


def _row(r: Stored) -> ReportRow:
    return ReportRow(report_id=r.report_id, month=r.month, timezone=r.timezone, author=r.author,
                     generated_at=r.generated_at, sources=r.sources_in_scope,
                     template_version=r.template_version)  # fmt: skip


def _off(off: Off) -> OffOut:
    short = [NotWholeOut(source_id=w.source_id, reason=w.reason, days=w.days,
                         kept_from=_iso(w.kept_from), raised_on=_iso(w.raised_on))
             for w in off.not_whole]  # fmt: skip
    return OffOut(reason=off.reason, detail=off.detail, opens_at=_iso(off.opens_at),
                  not_whole=short)  # fmt: skip


@router.post("/reports", status_code=201)
async def generate_report(request: Request, body: GenerateIn, user: AnalystUser) -> ReportRow:
    """Generate and store the caller's report of one whole month over their own view. 409
    with the reason when it cannot be made now; a read that fails answers its own error.
    Nothing is stored on any failure."""
    state = request.app.state
    try:
        r = await run_in_threadpool(generate, Deps.of(state), state.reports, state.ai_rollup,
                                    user, body.month, clock.now())  # fmt: skip
    except AppError as e:
        code = state.error_codes.get(type(e))
        await audit(request, user, "report.generate", {"month": body.month, "error": code},
                    "failure")  # fmt: skip
        raise
    await audit(request, user, "report.generate", {
        "report_id": r.report_id, "month": r.month, "timezone": r.timezone,
        "sources": r.sources_in_scope, "template_version": r.template_version, "sha256": r.sha256,
    })  # fmt: skip
    return _row(r)


def _run(s: RunState) -> MonthlyRunOut:
    failure = failing_out([s.failure], admin=True)[0] if s.failure else None
    return MonthlyRunOut(owner=s.owner, month=s.month, state=s.state, detail=s.detail,
                         report_id=s.report_id, failure=failure,
                         opens_at=None if s.opens_at is None else s.opens_at.isoformat(),
                         timezone=s.timezone)  # fmt: skip


def _list(state: Any, user: User) -> ReportList:
    rows, restricted = state.reports.readable(user)
    deps, now = Deps.of(state), clock.now()
    name = last_month(deps.tz, now)
    off = why_off(deps, state.ai_rollup, user, name, now, state.reports.lock.locked())
    mine = permitted_sources(deps.meta, user)
    days = {s: d for s, d in deps.sources.retention_days().items() if mine is None or s in mine}
    allowed = user.role in ("admin", "analyst")
    return ReportList(reports=[_row(r) for r in rows], restricted=restricted,
                      keeps_fewer=keeps_too_few(days), sources=sorted(days),
                      generate=GenerateState(month=name, allowed=allowed,
                                             off=None if off is None else _off(off)),
                      monthly_run=_run(state.monthly_run.state())
                      if user.role == "admin" else None)  # fmt: skip


@router.get("/reports")
async def list_reports(request: Request, user: CurrentUser) -> ReportList:
    """The reports the caller may read, newest month first; `restricted` when another
    exists; the caller's sources that keep fewer than 38 days; and whether last month's
    report can be generated now, or why not. Reads no events."""
    return await run_in_threadpool(_list, request.app.state, user)


def _switch(state: Any, user: User, on: bool) -> tuple[str | None, str | None]:
    before = owner(state.meta)
    set_owner(state.meta, user.user_id if on else None)
    run: MonthlyRun = state.monthly_run
    run.switched()
    return before, user.user_id if on else before


@router.put("/reports/monthly-run")
async def switch_monthly_run(
    request: Request, body: MonthlyRunIn, user: AdminUser
) -> MonthlyRunOut:
    """Switch "Make the report each month" on (as the caller, who becomes the run's owner)
    or off. Audited `report.monthly_run_change` (from, to, owner). Admins only."""
    state = request.app.state
    before, owner_id = await run_in_threadpool(_switch, state, user, body.on)
    await audit(request, user, "report.monthly_run_change",
                {"from": before is not None, "to": body.on, "owner": owner_id})  # fmt: skip
    return _run(await run_in_threadpool(state.monthly_run.state))


def _open(state: Any, report_id: str, user: User) -> ReportOut:
    r = state.reports.get(report_id, user)
    text = render(r.parsed(), comparison(r.compared_with), r.template_version)
    # As apply_retention keeps them: a source no longer set up at orphan_retention_days.
    days, orphan = state.sources.retention_days(), state.config.maintenance.orphan_retention_days
    keeps = [days.get(s, orphan) for s in r.sources_in_scope]
    return ReportOut(**_row(r).model_dump(), figure_sources=r.figure_sources,
                     retention_marks=r.retention_marks, compared_with=r.compared_with,
                     figures=json.loads(r.figures), text=asdict(text),
                     sha256=r.sha256, hash_prefix=r.sha256[:12],
                     keep_days=min(keeps, default=None), flag_labels=flags.LABELS)  # fmt: skip


@router.get("/reports/{report_id}")
async def read_report(request: Request, report_id: str, user: CurrentUser) -> ReportOut:
    """One stored report: its figures as stored, and its sentences in the wording version
    it was made with. 404 when there is none or the caller may not read every source it
    read."""
    out = await run_in_threadpool(_open, request.app.state, report_id, user)
    await audit(request, user, "report.view", {"report_id": out.report_id, "month": out.month})
    return out


@router.post("/reports/{report_id}/print", status_code=204)
async def print_report(request: Request, report_id: str, user: CurrentUser) -> Response:
    """One `report.print` row (decision row 16), posted once per print by the page's
    `beforeprint` listener, whether the print came from its Print button, the browser's
    menu, or the keyboard. 404, and no row, for a report the caller may not open."""
    r = await run_in_threadpool(request.app.state.reports.get, report_id, user)
    await audit(request, user, "report.print", {"report_id": r.report_id, "month": r.month})
    return Response(status_code=204)
