"""AI usage page API (ADR-0015 rows 1, 7, 8, 9). Router only.

Usage numbers come from the caller's own events view and reading them is audited
(`ai.view`). Review status and MCP rules are admin changes, audited. AI Watch, the Agents
views, and the Inventory are in `ai_watch.py`, `ai_agents.py`, and `ai_inventory.py`,
which share the helpers here.
"""

from dataclasses import fields
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.ai import flags
from app.ai.activity import activity as ai_activity
from app.ai.activity import browser_events_sql, events_sql, thread_sql
from app.ai.catalog import Catalog, DataLevel, Service, ServiceDef
from app.ai.people_view import audit_ai_view, can_view_people, mask_person
from app.ai.watch import AiWatch
from app.ai.watch_summary import source_classes
from app.alerts.items import AlertItems
from app.api.access import AdminUser, CurrentUser, MasksAiPeople, audit, client_ip
from app.api.access import now as app_now
from app.api.cache import PageCache, scope_key
from app.auth.service import AuthService
from app.auth.users import User
from app.core.errors import ParamInvalidError
from app.core.times import UtcDateTime
from app.engine.views import permitted_sources

router = APIRouter(tags=["ai"])
# After the AI Watch routes, where this route sat in the one router (the match order).
late_router = APIRouter(tags=["ai"])

Status = Literal["approved", "not_approved", "unreviewed"]


class ServiceOut(BaseModel):
    id: str
    name: str
    vendor: str
    kind: str
    domains: list[str]
    status: Status
    custom: bool
    note: str
    data_level: DataLevel | None = None


def _catalog(request: Request) -> Catalog:
    c: Catalog = request.app.state.ai_catalog
    return c


async def _allowed(request: Request, user: User) -> list[str] | None:
    """The sources the caller may read (rule 13), asked once per request; None: every one."""
    return await run_in_threadpool(permitted_sources, request.app.state.meta, user)


def _audit(request: Request) -> AuthService:
    a: AuthService = request.app.state.auth
    return a


def _service_out(s: Service) -> ServiceOut:
    return ServiceOut(
        id=s.id,
        name=s.name,
        vendor=s.vendor,
        kind=s.kind,
        domains=list(s.domains),
        status=s.status,
        custom=s.custom,
        note=s.note,
        data_level=s.data_level,
    )


def _window(
    start: datetime | None, end: datetime | None, now: datetime, days: int, most_days: int = 90
) -> tuple[datetime | None, datetime | None]:
    """The window an Agents read covers (PR 639), by one rule on the server's clock: the
    last `most_days` of what was chosen. The end is the chosen end (never past now) or now;
    the start is the chosen start (or `days` before the end), never earlier than
    `most_days` before the end. Only an end before the start is refused. Neither side:
    (None, None), `days` back from now."""
    if start is None and end is None:
        return None, None
    stop = min(end or now, now)
    first = start if start is not None else stop - timedelta(days=days)
    if stop <= first:
        raise ParamInvalidError("The end is before the start")
    return max(first, stop - timedelta(days=most_days)), stop


def _readable(request: Request, allowed: list[str] | None) -> tuple[list[str], list[str]]:
    """The telemetry and the Microsoft 365 sources (`source_classes`) the caller may read."""
    srcs = [
        (s.source_id, s.kind or "file", s.template_id) for s in request.app.state.sources.list()
    ]
    kinds = source_classes(srcs)

    def mine(ids: list[str]) -> list[str]:
        return ids if allowed is None else [s for s in ids if s in set(allowed)]

    return mine(kinds.get("telemetry", [])), mine(kinds.get("m365", []))


def _slots(obj: object) -> dict[str, Any]:
    """Fields of a slotted dataclass, for the response models."""
    return {f.name: getattr(obj, f.name) for f in fields(obj)}  # type: ignore[arg-type]  # dataclass instances only


class ActivityRowOut(BaseModel):
    # Activity by hour (D283), Copilot (D284), the browser extension's report (ADR-0056)
    kind: Literal["session", "hourly", "copilot", "browser"]
    key: str
    person: str | None  # the machine, or "Hidden", without View people in AI usage (D242)
    device: str | None
    service_id: str
    service: str
    status: str
    activity: int
    first: str
    last: str
    sources: list[str]
    flags: list[str]
    chips: list[str]
    score: int
    session_id: str | None = None
    addresses: list[str] = []
    machines: list[str] = []
    seen_cut: bool = False
    app_host: str | None = None  # a Copilot conversation's app, its thread, resources read
    thread_id: str | None = None
    resources: int | None = None
    active_seconds: int | None = None  # a Browser row's counts, never text or file names
    prompts: int | None = None
    prompt_chars: int | None = None
    uploads: int | None = None
    upload_bytes: int | None = None
    pastes: int | None = None
    paste_chars: int | None = None
    # How an Activity by hour row's person was found (ADR-0048 C1, L1 to L5); None on the
    # other kinds. Without View people in AI usage, `possible` is empty; the rest names no one.
    level: Literal["attributed", "possible", "none"] | None = None
    how: Literal["firewall", "log", "vpn", "userid", "logon", "signin"] | None = None
    at: str | None = None
    source: str | None = None
    assumed: bool = False
    assumed_until: str | None = None
    older: bool = False
    possible: list[str] = []
    possible_count: int | None = None
    reason: Literal["handover", "partial", "several"] | None = None
    lookup_ip: str | None = None
    lookup_from: str | None = None
    masked: bool = False


class ActivityDayOut(BaseModel):
    day: str
    events: int
    people: int
    flagged: int
    before: int


class ActivitySliceOut(BaseModel):
    service_id: str | None
    name: str
    status: str | None
    events: int
    people: int
    devices: int


class ActivityOut(BaseModel):
    start: str
    end: str
    days: list[ActivityDayOut]
    services: list[ActivitySliceOut]
    approval: dict[str, dict[str, int]]
    rows: list[ActivityRowOut]
    cut: bool  # more rows than the table lists: it lists the newest
    total_rows: int  # every row of the range, listed or not (owner, 2026-12-06)
    hours: str
    # The scored flags' labels and points, from `flags`, so the page never keeps its own.
    labels: dict[str, str]
    points: dict[str, int]
    sources: list[str]
    panels_cut: bool  # the panels read their row limit and may undercount
    sensitive: int  # sensitive-data signals in the window, the AI Watch card's rule
    possible_rows: int = 0  # rows of the range at level possible, apart from people (C6)
    recalculating: bool = False  # the AI rollup's corrected days are still being built
    people: int  # over every service in the window, a person on two services once
    devices: int  # seen with no person matched, never added to `people`


@router.get("/ai/activity", dependencies=[MasksAiPeople])
async def ai_activity_get(
    request: Request,
    user: CurrentUser,
    start: UtcDateTime | None = None,
    end: UtcDateTime | None = None,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    tz: Annotated[str, Query(max_length=64)] = "UTC",
) -> ActivityOut:
    """AI usage Activity (ADR-0054, D283): use over time, services, and approval for the
    window, and one table of Claude Code sessions, Activity by hour rows, Microsoft 365
    Copilot conversations (D284), and browser sessions (ADR-0056 row 6, D291; not in the
    panels) with a score from the flags in `app.ai.flags`, on the caller's sources, at most
    the last 90 days.
    Each Activity by hour row says how its person was found, or the possible people
    (ADR-0048). Names, counts, and times only. Without View people in AI usage, machines
    stand in for names and possible people are only counted (D242). Audited ai.view_people
    when names are shown, else ai.view."""
    app = request.app
    at = app_now(request)
    start, end = _window(start, end, at, days)
    stop = end or at
    first = start or stop - timedelta(days=days)
    first, stop = first.replace(second=0, microsecond=0), stop.replace(second=0, microsecond=0)
    allowed = await _allowed(request, user)
    named_ok = can_view_people(user)
    cache: PageCache = app.state.page_cache
    key = ("ai_activity", scope_key(allowed), first, stop, tz, named_ok)
    hit = cache.get(key)
    if hit is None:
        watch: AiWatch = app.state.ai_watch
        hours = (await run_in_threadpool(watch.settings)).hours(app.state.config.schedules.timezone)
        ident = await run_in_threadpool(app.state.identities.load)
        templates = {x.source_id: x.template_id for x in app.state.sources.list()}
        marks = [
            m
            for m in await run_in_threadpool(app.state.alert_items.marks, first, stop)
            if allowed is None or set(m.sources) <= set(allowed)
        ]  # the detections whose sources the caller may read, for their chips
        out = await run_in_threadpool(
            ai_activity, app.state.ai_usage, app.state.ai_catalog, app.state.engine, allowed,
            first, stop, tz, hours, ident.domains, at, templates, marks, ident, user.role,
        )  # fmt: skip
        rows = [ActivityRowOut(**_slots(r)) for r in out.rows]
        if not named_ok:
            rows = [
                r.model_copy(
                    update={
                        "person": mask_person(r.person, r.device),
                        "possible": [],
                        "masked": True,
                    }
                )
                for r in rows
            ]
        hit = ActivityOut(
            start=out.start, end=out.end, days=[ActivityDayOut(**_slots(d)) for d in out.days],
            services=[ActivitySliceOut(**_slots(x)) for x in out.services],
            approval=out.approval, rows=rows, cut=out.cut, total_rows=out.total_rows,
            hours=out.hours,
            labels=flags.LABELS, points=flags.POINTS, sources=out.sources,
            panels_cut=out.panels_cut, sensitive=out.sensitive, possible_rows=out.possible_rows,
            recalculating=await run_in_threadpool(app.state.ai_rollup.rebuilding),
            people=out.people, devices=out.devices,
        )  # fmt: skip
        cache.put(key, hit)
    result: ActivityOut = hit
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "ai.activity",
        first, stop, result.sources,
        named_ok and any((r.person and not r.masked) or r.possible for r in result.rows),
    )  # fmt: skip
    return result


class ActivityDrillOut(BaseModel):
    sql: str  # with `{from}` and `{to}`, as every drill (ADR-0039)
    start: datetime  # the row's first event
    end: datetime  # just after its last event


@router.get("/ai/activity/drill")
async def ai_activity_drill(
    request: Request,
    _: CurrentUser,
    service_id: Annotated[str, Query(max_length=64)],
    first: UtcDateTime,
    last: UtcDateTime,
    address: Annotated[list[str], Query(max_length=50)] = [],  # noqa: B006  # FastAPI default
    machine: Annotated[list[str], Query(max_length=50)] = [],  # noqa: B006  # FastAPI default
    thread: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    app: Annotated[str | None, Query(max_length=128)] = None,
    kind: Literal["browser"] | None = None,
    named: bool = False,
) -> ActivityDrillOut:
    """Logs SQL for one Activity by hour row (ADR-0054 row 4): the events of its service from
    the addresses and machines its hours were read from (the row's `addresses` and
    `machines`), over its time; for a Copilot conversation (D284), the interactions of its
    `thread`; for a Browser row (ADR-0056), the records of its `machine`s, `named` when the
    row has a person. It names no person, so every viewer gets the same SQL (D242).
    Server-built (rule 13); Logs runs it on the caller's own view, audited there."""
    if service_id not in {s.id for s in _catalog(request).services()}:
        raise ParamInvalidError("Not a service in the catalog")
    table = _catalog(request).domain_table()
    try:
        if kind == "browser":
            sql = browser_events_sql(table, service_id, machine, named)
        elif thread is not None:
            sql = thread_sql([thread], [app] if app else None, address)
        else:
            sql = events_sql(table, service_id, address, machine)
    except ValueError as exc:
        raise ParamInvalidError("Give the row's thread, addresses, or machines") from exc
    return ActivityDrillOut(sql=sql, start=first, end=last + timedelta(seconds=1))


@router.get("/ai/catalog")
async def ai_catalog(request: Request, _: CurrentUser) -> list[ServiceOut]:
    return [_service_out(s) for s in await run_in_threadpool(_catalog(request).services)]


class StatusIn(BaseModel):
    status: Status
    note: str = Field(default="", max_length=500)


@router.put("/ai/services/{service_id}/status")
async def set_service_status(
    service_id: str, body: StatusIn, request: Request, user: AdminUser
) -> ServiceOut:
    before = await run_in_threadpool(
        _catalog(request).set_status, service_id, body.status, body.note, user.user_id
    )
    await audit(
        request,
        user,
        "ai.service_change",
        {"service_id": service_id, "from": before, "to": body.status},
    )
    await run_in_threadpool(_answer_review, request, user, f"service:{service_id}", body.status)
    (svc,) = [s for s in await run_in_threadpool(_catalog(request).services) if s.id == service_id]
    return _service_out(svc)


def _answer_review(request: Request, user: User, subject: str, status: str) -> None:
    """Approving or not approving a service or MCP server answers its open review items on
    Alerts (ADR-0035 row 11): closed with the decision, audited as alert.close."""
    if status == "approved":
        reason, note = "approved", "Approved"
    elif status == "not_approved":
        reason, note = "resolved", "Marked not approved"
    else:
        return
    items: AlertItems = request.app.state.alert_items
    items.close_subject("ai_watch", subject, user, reason, note, client_ip(request))


@router.post("/ai/services", status_code=status.HTTP_201_CREATED)
async def add_service(body: ServiceDef, request: Request, user: AdminUser) -> ServiceOut:
    await run_in_threadpool(_catalog(request).add_custom, body, user.user_id)
    await audit(
        request, user, "ai.service_change", {"service_id": body.id, "added": body.model_dump()}
    )
    (svc,) = [s for s in await run_in_threadpool(_catalog(request).services) if s.id == body.id]
    return _service_out(svc)


@router.delete("/ai/services/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_service(service_id: str, request: Request, user: AdminUser) -> Response:
    await run_in_threadpool(_catalog(request).delete_custom, service_id)
    await audit(request, user, "ai.service_change", {"service_id": service_id, "removed": True})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class McpRuleOut(BaseModel):
    pattern: str
    status: Literal["approved", "not_approved"]
    note: str
    updated_at: str
    updated_by: str | None


class McpRuleIn(BaseModel):
    pattern: str = Field(min_length=1, max_length=121)
    status: Literal["approved", "not_approved"] | None  # null removes the rule
    note: str = Field(default="", max_length=500)


@router.get("/ai/mcp-rules")
async def mcp_rules(request: Request, _: CurrentUser) -> list[McpRuleOut]:
    return [McpRuleOut(**_slots(r)) for r in await run_in_threadpool(_catalog(request).mcp_rules)]


@router.put("/ai/mcp-rules")
async def set_mcp_rule(body: McpRuleIn, request: Request, user: AdminUser) -> list[McpRuleOut]:
    await run_in_threadpool(
        _catalog(request).set_mcp_rule, body.pattern, body.status, body.note, user.user_id
    )
    await audit(request, user, "ai.mcp_change", {"pattern": body.pattern, "to": body.status})
    await run_in_threadpool(_answer_mcp_reviews, request, user)
    return [McpRuleOut(**_slots(r)) for r in await run_in_threadpool(_catalog(request).mcp_rules)]


def _answer_mcp_reviews(request: Request, user: User) -> None:
    """A rule can cover many servers: each open MCP review item whose server the rules now
    decide is closed with that decision."""
    items: AlertItems = request.app.state.alert_items
    catalog = _catalog(request)
    rules = catalog.mcp_rules()
    for subject in items.open_subjects("ai_watch", "mcp:"):
        status = catalog.mcp_status(subject.removeprefix("mcp:"), rules)
        _answer_review(request, user, subject, status)


class DataLevelIn(BaseModel):
    data_level: DataLevel | None  # null clears it


@late_router.put("/ai/services/{service_id}/data-level")
async def set_data_level(
    service_id: str, body: DataLevelIn, request: Request, user: AdminUser
) -> ServiceOut:
    """The most sensitive data allowed to this service (ADR-0020 row 4). Audited as
    ai.service_change."""
    before = await run_in_threadpool(
        _catalog(request).set_data_level, service_id, body.data_level, user.user_id
    )
    await audit(
        request,
        user,
        "ai.service_change",
        {"service_id": service_id, "data_level": {"from": before, "to": body.data_level}},
    )
    (svc,) = [s for s in await run_in_threadpool(_catalog(request).services) if s.id == service_id]
    return _service_out(svc)
