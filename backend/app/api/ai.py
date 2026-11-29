"""AI usage page API (ADR-0015 rows 1, 7, 8, 9). Router only.

Usage numbers come from the caller's own events view and reading them is audited
(`ai.view`). Review status, MCP rules, and the AI watch are admin changes, audited.
"""

from dataclasses import fields, replace
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.ai import detections, flags
from app.ai.accounts import accounts
from app.ai.activity import activity as ai_activity
from app.ai.activity import browser_events_sql, events_sql, thread_sql
from app.ai.catalog import Catalog, DataLevel, Service, ServiceDef
from app.ai.detections import MAX_PASTE_SITES
from app.ai.inventory import Exclusions, inventory, not_approved, to_review
from app.ai.inventory import export as inventory_export
from app.ai.people_view import audit_ai_view, can_view_people, mask_person
from app.ai.person_ai import activity as person_activity
from app.ai.session_summary import summary as session_summary
from app.ai.sessions import sessions, timeline
from app.ai.watch import AiWatch, WatchSettings, describe
from app.ai.watch_summary import source_classes
from app.ai.watch_summary import summary as watch_summary
from app.alerts.items import AlertItem, AlertItems
from app.api.access import AdminUser, CurrentUser, client_ip, require_ai_people, require_role
from app.api.access import now as app_now
from app.api.cache import STALE_MAX_S, PageCache, Refresher, scope_key
from app.api.identities import caller_identities
from app.auth.service import AuthService
from app.auth.users import User
from app.core.errors import NotFoundError, ParamInvalidError
from app.core.job_status import Failure
from app.core.times import UtcDateTime
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.views import permitted_sources
from app.meta.db import MetaDB
from app.meta.page_loads import AI_WATCH, PageLoadAudit, declared

router = APIRouter(tags=["ai"])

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


def _slots(obj: object) -> dict[str, Any]:
    """Fields of a slotted dataclass, for the response models."""
    return {f.name: getattr(obj, f.name) for f in fields(obj)}  # type: ignore[arg-type]  # dataclass instances only


class CardOut(BaseModel):
    key: str
    label: str
    value: int | None
    previous: int | None
    context: str
    needs: str | None
    restricted: bool
    devices: int | None = None  # people card: devices not matched to a person, apart
    unreviewed: int | None = None  # services card: still not reviewed
    not_approved: int | None = None  # services card: marked Not approved (D184)
    blocked: int | None = None  # consent card: attempts a policy blocked, apart
    blocked_context: str = ""
    rows_sql: str | None = None  # Search SQL for the card's rows (consent card)
    blocked_sql: str | None = None
    drill: str | None = None  # ADR-0039 templates with {from} and {to}
    drill_before: str | None = None
    devices_drill: str | None = None
    blocked_drill: str | None = None


class DayOut(BaseModel):
    day: str
    approved: int
    unreviewed: int
    not_approved: int


class TopServiceOut(BaseModel):
    service_id: str
    name: str
    status: str
    people: int
    machines: int
    events: int
    first_seen: str | None
    last_seen: str | None


class NewOut(BaseModel):
    kind: str
    id: str
    name: str
    first_seen: str
    item_id: str | None


class WatchSummaryOut(BaseModel):
    days: int
    start: str
    end: str
    cards: list[CardOut]
    chart: list[DayOut]
    top: list[TopServiceOut]
    sources: list[str]
    new: list[NewOut] = []  # first seen in 24 hours, from the data (ADR-0037 row 6)
    compared: bool = True  # False: under 90% of the period before has AI use data
    since: str | None = None
    starts: str | None = None  # while not compared: when comparisons start
    before: str = ""
    chart_drill: str | None = None
    services_in_use: int = 0  # AI services with any use in the period, whatever their status
    # "Rebuilding people for N of M days": closed days whose identity file is not written
    # yet show their AI use without people (owner, 2026-10-29).
    people_pending_days: int = 0
    recalculating: bool = False  # the AI rollup's corrected days are still being built
    people_days: int = 0
    # When these numbers were computed: the page shows "updated N s ago" (D147).
    updated_at: datetime | None = None


# The Dashboard's window for each `days` it asks AI Watch for (frontend `WINDOWS`).
_WATCH_WINDOWS = {1: "24h", 7: "7d", 30: "30d"}


def _audit_watch(
    request: Request,
    user: User,
    allowed: list[str] | None,
    read: list[str],
    names: bool,
    days: int,
    tz: str,
    cached: bool,
) -> None:
    """One AI Watch answer in the audit log (ADR-0029 G3 as amended 2026-11-12). With names:
    its own `ai.view_people` row, always. Without names, on the Dashboard (its page-load
    headers): the part `ai_watch` of the visit's row, written at once when no row of the
    visit covers it yet. Without names anywhere else: an `ai.view` row. Blocking."""
    audit, ip = _audit(request).audit, client_ip(request)
    extra: dict[str, Any] = {"days": days, "tz": tz}
    if cached:
        extra["cached"] = True
    visit = None if names else declared(request.headers)
    # The row must say what was read: only an answer for the visit's own window is part of
    # the visit's row (the request's `days`, never the header alone). Any other `days`, or
    # a visit with no window, is audited on its own.
    window = _WATCH_WINDOWS.get(days)
    if visit is None or window is None or visit.window != window:
        audit_ai_view(audit, user, ip, "ai.watch.summary", None, None, read, names, **extra)
        return
    loads: PageLoadAudit = request.app.state.page_loads
    detail = {"surface": "ai.watch.summary", "start": None, "end": None,
              "sources_in_scope": read, **extra}  # fmt: skip
    loads.record(visit, user.user_id, ip, [AI_WATCH], window, allowed, ("ai.view", detail))


@router.get("/ai/watch/summary", response_model=WatchSummaryOut)
async def ai_watch_summary(
    request: Request,
    user: CurrentUser,
    days: Annotated[int, Query(ge=1, le=30)] = 7,
    tz: Annotated[str, Query(max_length=64)] = "UTC",
) -> Response:
    """AI Watch (ADR-0035 rows 10, 12, 13): five cards against the period before, AI use
    over 30 days by review status, and the top services, all on the caller's view.
    Without View people in AI usage, card text and new agents show machines, never names
    (D242). Audited ai.view_people when names are shown; else as part of the Dashboard
    visit's row when the request belongs to one, or ai.view on its own."""
    app = request.app
    meta: MetaDB = app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    # Kept per viewer, window, and zone; any change made in the app (a review, a closed
    # alert) clears it, so a decision shows at once (owner, 2026-10-31). The 7-day view is
    # refreshed in the background and served at once (D147). The permission is part of the
    # key, and each computation masks for the viewer as they are then, so a named answer
    # is never served to a caller without it (D242).
    cache: PageCache = app.state.page_cache
    named_ok = can_view_people(user)
    key = ("ai_watch", user.user_id, scope_key(allowed), days, tz, named_ok)
    default = days == 7

    def compute(viewer: User, scope: list[str] | None) -> tuple[bytes, list[str], bool]:
        items_store: AlertItems = app.state.alert_items
        ai_items = [i for i in items_store.items(viewer, "all", 5000) if i.kind == "ai_watch"]
        kinds = source_classes(
            [(x.source_id, x.kind or "file", x.template_id) for x in app.state.sources.list()]
        )

        def readable(i: AlertItem) -> bool:
            return scope is None or set(i.sources) <= set(scope)

        now = app.state.ai_watch.now()
        s = watch_summary(
            app.state.ai_usage, app.state.ai_catalog, app.state.engine, scope, ai_items,
            readable, kinds, now, days, tz,
            # Named only when the key and the viewer as they are now both allow it: a
            # background refresh never puts names under a key without the permission.
            named_ok and can_view_people(viewer), app.state.identities.load(), viewer.role,
        )  # fmt: skip
        pending, of = app.state.ai_usage.people_pending(
            QueryScope(scope, now - timedelta(days=30), now)
        )
        result = WatchSummaryOut(
            days=s.days,
            start=s.start,
            end=s.end,
            cards=[CardOut(**_slots(c)) for c in s.cards],
            chart=[DayOut(**_slots(d)) for d in s.chart],
            top=[TopServiceOut(**_slots(t)) for t in s.top],
            sources=s.sources,
            new=[NewOut(**_slots(n)) for n in s.new],
            compared=s.compared,
            since=s.since,
            starts=s.starts,
            before=s.before,
            chart_drill=s.chart_drill,
            services_in_use=s.services_in_use,
            people_pending_days=pending,
            people_days=of,
            recalculating=app.state.ai_rollup.rebuilding(),
            updated_at=app_now(request),
        )
        return result.model_dump_json().encode(), list(s.sources), s.names

    peeked = cache.peek(key, STALE_MAX_S) if default else None
    hit = (peeked[0] if peeked is not None else None) if default else cache.get(key)
    if hit is not None:
        body, read, names = hit
        await run_in_threadpool(_audit_watch, request, user, allowed, read, names, days, tz, True)
        if default:  # seen now: refreshed while viewed, again after a lapse (D147)
            app.state.refresher.watch(key, user.user_id, scope_key(allowed), compute)
        return Response(body, media_type="application/json")

    body, read, names = await run_in_threadpool(compute, user, allowed)
    await run_in_threadpool(_audit_watch, request, user, allowed, read, names, days, tz, False)
    cache.put(key, (body, read, names))
    if default:
        app.state.refresher.watch(key, user.user_id, scope_key(allowed), compute)
    return Response(body, media_type="application/json")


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
    cut: bool
    hours: str
    # The scored flags' labels and points, from `flags`, so the page never keeps its own.
    labels: dict[str, str]
    points: dict[str, int]
    sources: list[str]
    panels_cut: bool  # the panels read their row limit and may undercount
    sensitive: int  # sensitive-data signals in the window, the AI Watch card's rule
    recalculating: bool = False  # the AI rollup's corrected days are still being built


@router.get("/ai/activity")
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
    Names, counts, and times only. Without View people in AI usage, machines stand in for
    names (D242). Audited ai.view_people when names are shown, else ai.view."""
    app = request.app
    at = app_now(request)
    start, end = _window(start, end, at, days)
    stop = end or at
    first = start or stop - timedelta(days=days)
    first, stop = first.replace(second=0, microsecond=0), stop.replace(second=0, microsecond=0)
    allowed = await run_in_threadpool(permitted_sources, app.state.meta, user)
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
                r.model_copy(update={"person": mask_person(r.person, r.device), "masked": True})
                for r in rows
            ]
        hit = ActivityOut(
            start=out.start, end=out.end, days=[ActivityDayOut(**_slots(d)) for d in out.days],
            services=[ActivitySliceOut(**_slots(x)) for x in out.services],
            approval=out.approval, rows=rows, cut=out.cut, hours=out.hours,
            labels=flags.LABELS, points=flags.POINTS, sources=out.sources,
            panels_cut=out.panels_cut, sensitive=out.sensitive,
            recalculating=await run_in_threadpool(app.state.ai_rollup.rebuilding),
        )  # fmt: skip
        cache.put(key, hit)
    result: ActivityOut = hit
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "ai.activity",
        first, stop, result.sources,
        named_ok and any(r.person and not r.masked for r in result.rows),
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
    await run_in_threadpool(
        _audit(request).audit.write,
        "ai.service_change",
        "success",
        user.user_id,
        client_ip(request),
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
    await run_in_threadpool(
        _audit(request).audit.write,
        "ai.service_change",
        "success",
        user.user_id,
        client_ip(request),
        {"service_id": body.id, "added": body.model_dump()},
    )
    (svc,) = [s for s in await run_in_threadpool(_catalog(request).services) if s.id == body.id]
    return _service_out(svc)


@router.delete("/ai/services/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_service(service_id: str, request: Request, user: AdminUser) -> Response:
    await run_in_threadpool(_catalog(request).delete_custom, service_id)
    await run_in_threadpool(
        _audit(request).audit.write,
        "ai.service_change",
        "success",
        user.user_id,
        client_ip(request),
        {"service_id": service_id, "removed": True},
    )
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
    await run_in_threadpool(
        _audit(request).audit.write,
        "ai.mcp_change",
        "success",
        user.user_id,
        client_ip(request),
        {"pattern": body.pattern, "to": body.status},
    )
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


class DetectionsBody(BaseModel):
    """Each detection's switch and settings (ADR-0055); ranges are checked by
    `app.ai.detections.checked`."""

    mcp_failures: bool = True
    failures: int = 3
    minutes: int = 5
    session_tokens: bool = True
    tokens: int = 2_000_000
    paste_site: bool = True
    paste_domains: list[Annotated[str, Field(max_length=253)]] = Field(
        default_factory=lambda: list(detections.PASTE_SITES), max_length=MAX_PASTE_SITES
    )
    copilot_jailbreak: bool = True
    copilot_xpia: bool = True
    copilot_label: bool = True
    labels: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=list, max_length=detections.MAX_IDS
    )
    copilot_connector: bool = True
    connectors: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=lambda: list(detections.FIRST_PARTY), max_length=detections.MAX_IDS
    )


class WatchOut(BaseModel):
    enabled: bool
    include_unreviewed: bool
    sensitive: bool
    target_ids: list[str]
    updated_at: str | None
    updated_by: str | None
    agents: bool = False
    work_days: list[int]
    work_start: str
    work_end: str
    timezone: str = "UTC"  # the install's (`schedules.timezone`): working hours are in it
    detections: DetectionsBody


class WatchIn(BaseModel):
    enabled: bool
    include_unreviewed: bool = False
    sensitive: bool = True
    target_ids: list[str] = Field(default_factory=list, max_length=10)
    agents: bool = False
    # Working hours for AI usage's After hours flag (D283); left out, the saved ones stay.
    work_days: list[int] | None = Field(default=None, max_length=7)
    work_start: str | None = Field(default=None, max_length=5)
    work_end: str | None = Field(default=None, max_length=5)
    detections: DetectionsBody | None = None  # left out, the saved ones stay


def _watch_out(s: WatchSettings, tz: str) -> WatchOut:
    return WatchOut(**{**_slots(s), "detections": detections.plain(s.detections)}, timezone=tz)


def _hours(body: WatchIn) -> tuple[list[int], str, str] | None:
    """The working hours sent, all three or none: a part alone is refused, never dropped."""
    parts = (body.work_days, body.work_start, body.work_end)
    if all(p is None for p in parts):
        return None
    if body.work_days is None or body.work_start is None or body.work_end is None:
        raise ParamInvalidError("Send the working days, start, and end together")
    return body.work_days, body.work_start, body.work_end


@router.get("/ai/watch")
async def get_watch(request: Request, _: AdminUser) -> WatchOut:
    watch: AiWatch = request.app.state.ai_watch
    tz = request.app.state.config.schedules.timezone
    return _watch_out(await run_in_threadpool(watch.settings), tz)


@router.put("/ai/watch")
async def put_watch(body: WatchIn, request: Request, user: AdminUser) -> WatchOut:
    watch: AiWatch = request.app.state.ai_watch
    s = await run_in_threadpool(
        watch.configure,
        body.enabled,
        body.include_unreviewed,
        body.sensitive,
        body.target_ids,
        user.user_id,
        client_ip(request),
        body.agents,
        _hours(body),
        None if body.detections is None else _rules(body.detections),
    )
    return _watch_out(s, request.app.state.config.schedules.timezone)


def _rules(body: DetectionsBody) -> detections.Settings:
    lists = {n: tuple(getattr(body, n)) for n in ("paste_domains", "labels", "connectors")}
    return detections.Settings(**{**body.model_dump(), **lists})


class FailingOut(BaseModel):
    """A background job that is failing (owner, 2026-11-03). `detail` (the engine's error
    and a message cut before any quoted value) is for administrators only."""

    job: str  # "ai_watch.review", "page.ai_watch"
    since: datetime
    last_at: datetime
    count: int
    detail: str | None = None


class WatchStatusOut(BaseModel):
    failing: list[FailingOut]


def failing_out(failures: list[Failure], admin: bool) -> list[FailingOut]:
    return [
        FailingOut(
            job=f.job, since=f.since, last_at=f.last_at, count=f.count,
            detail=describe(f.error, f.engine_error, f.detail) if admin else None,
        )
        for f in failures
    ]  # fmt: skip


@router.get("/ai/watch/status")
async def watch_status(request: Request, user: CurrentUser) -> WatchStatusOut:
    """Whether AI Watch's checks and its page refresh are failing, for the AI Watch panel:
    when they started failing and how often. No data; the error detail for admins."""
    watch: AiWatch = request.app.state.ai_watch
    refresher: Refresher = request.app.state.refresher
    failing = watch.jobs.failing("ai_watch.") + refresher.jobs.failing("page.ai_watch")
    return WatchStatusOut(failing=failing_out(failing, user.role == "admin"))


class WatchStepOut(BaseModel):
    step: str  # events | agents | review
    ok: bool
    detail: str | None


@router.post("/ai/watch/check")
async def check_watch(request: Request, user: AdminUser) -> list[WatchStepOut]:
    """Run every AI Watch step now, the hourly ones included, and say which failed and
    why (Health > Check now). Audited ai.watch_check."""
    watch: AiWatch = request.app.state.ai_watch
    steps = await run_in_threadpool(watch.check_now)
    await run_in_threadpool(
        _audit(request).audit.write, "ai.watch_check", "success", user.user_id,
        client_ip(request), {"failed": [s for s, d in steps if d is not None]},
    )  # fmt: skip
    return [WatchStepOut(step=s, ok=d is None, detail=d) for s, d in steps]


class DataLevelIn(BaseModel):
    data_level: DataLevel | None  # null clears it


@router.put("/ai/services/{service_id}/data-level")
async def set_data_level(
    service_id: str, body: DataLevelIn, request: Request, user: AdminUser
) -> ServiceOut:
    """The most sensitive data allowed to this service (ADR-0020 row 4). Audited as
    ai.service_change."""
    before = await run_in_threadpool(
        _catalog(request).set_data_level, service_id, body.data_level, user.user_id
    )
    await run_in_threadpool(
        _audit(request).audit.write,
        "ai.service_change",
        "success",
        user.user_id,
        client_ip(request),
        {"service_id": service_id, "data_level": {"from": before, "to": body.data_level}},
    )
    (svc,) = [s for s in await run_in_threadpool(_catalog(request).services) if s.id == service_id]
    return _service_out(svc)


class SessionOut(BaseModel):
    session_id: str
    person: str | None
    machine: str | None
    started: str
    last: str
    prompts: int
    tool_calls: int
    tools: list[str]
    hosts: list[str]
    stopped: bool  # ended
    failed: int = 0  # tool calls that failed
    state: Literal["ended", "idle", "open"] = "open"  # idle: no record for the idle time
    top_tools: list[str] = []  # the three most used, most first
    files: int = 0  # distinct paths touched
    unanswered: int = 0  # tool calls with no result (blocked, interrupted, or still running)
    new_mcp: list[str] = []  # MCP servers first used in this session (in the range)
    account: str | None = None  # the Claude account the plugin reported
    # The same on every row: the window's sessions and those with a step, before the list's
    # cap of 100 (so the newest 100 can say "100 of 300").
    total: int = 0
    with_steps: int = 0
    # The window this list read (the same on every row): the last 90 days of the choice.
    read_start: str = ""
    read_end: str = ""
    # True: `person` and `account` show the machine (or "Hidden"), for a viewer without View
    # people in AI usage (D242).
    masked: bool = False


def _masked_session(s: SessionOut) -> SessionOut:
    """A session for a viewer without View people in AI usage (D242): the person and the
    Claude account as the session's machine, or "Hidden"."""
    return s.model_copy(
        update={"person": mask_person(s.person, s.machine),
                "account": mask_person(s.account, s.machine), "masked": True}
    )  # fmt: skip


class StepOut(BaseModel):
    time: str
    event: str
    role: str | None
    tool: str | None
    mcp_server: str | None
    mcp_tool: str | None
    path: str | None
    web_host: str | None
    program: str | None
    prompt_chars: int | None
    input_chars: int | None
    output_chars: int | None
    event_id: str
    late_s: int | None = None  # delivered this long after it happened (offline queue)
    # prompt | tool_call | tool_result | file_access | access | other, derived on the server
    # from the record (app.ai.sessions.step_type), never stored
    type: Literal["prompt", "tool_call", "tool_result", "file_access", "access", "other"] = "other"
    counted: bool = True  # False: Claude Code bookkeeping (D186), never a failed or open call


class TimelineOut(BaseModel):
    session_id: str
    person: str | None
    machine: str | None
    steps: list[StepOut]
    masked: bool = False  # `person` is the machine (or "Hidden"), D242


@router.get("/ai/sessions")
async def ai_sessions(
    request: Request,
    user: CurrentUser,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    person: Annotated[str | None, Query(max_length=256)] = None,
    start: UtcDateTime | None = None,
    end: UtcDateTime | None = None,
) -> list[SessionOut]:
    """Recent Claude Code and Cowork sessions from the hooks plugin (ADR-0026), newest
    first, from the sources the caller may read; with `person`, only that person's under
    any form of the name (ADR-0038 row 27). Without View people in AI usage, machines stand
    in for names and `person` is refused (D242). Audited ai.view_people when names are
    shown, else ai.view."""
    if person:
        await run_in_threadpool(require_ai_people, request, user)
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    engine: QueryEngine = request.app.state.engine
    idle = request.app.state.config.agents.session_idle_minutes
    at = app_now(request)
    # With `start`, exactly the page's time (Agents, PR 639); `days` otherwise.
    start, end = _window(start, end, at, days)
    index = await run_in_threadpool(request.app.state.ai_usage.first_seen, allowed)
    rows = await run_in_threadpool(sessions, engine, allowed, at, days, idle, start, end, index)
    if person:
        # As the rest of the person page: the part the caller's scope shows (T70, D219,
        # D223), the same kept set for the same days.
        ident = await caller_identities(
            request, user, QueryScope(allowed, start or at - timedelta(days=days), end or at)
        )
        keys = set(ident.keys_for(person))
        rows = [s for s in rows if s.person and ident.key(s.person) in keys]
        # The totals count what is listed: this person's sessions, not the caller's all.
        total, stepped = len(rows), sum(1 for s in rows if s.tool_calls or s.prompts)
        rows = [replace(s, total=total, with_steps=stepped) for s in rows]
    read_start = (start or at - timedelta(days=days)).isoformat()
    read_end = (end or at).isoformat()
    out = [SessionOut(**_slots(s), read_start=read_start, read_end=read_end) for s in rows]
    named_ok = can_view_people(user)
    if not named_ok:
        # Newest first as computed, never reordered by a hidden name.
        out = [_masked_session(s) for s in out]
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "ai.sessions",
        start or at - timedelta(days=days), end or at, allowed,
        named_ok and any(s.person or s.account for s in out),
        **({"person": person[:256]} if person else {}),
    )  # fmt: skip
    return out


@router.get("/ai/sessions/{session_id}")
async def ai_session(
    session_id: str,
    request: Request,
    user: CurrentUser,
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> TimelineOut:
    """One session in order: start, prompts, each tool call and its result, stop. Without
    View people in AI usage, the machine stands in for the person (D242); step paths are
    left as they are (a residual in D242). Audited ai.view_people when the person is shown,
    else ai.view, with the session id."""
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    engine: QueryEngine = request.app.state.engine
    at = app_now(request)
    t = await run_in_threadpool(timeline, engine, allowed, session_id, at, days)
    named_ok = can_view_people(user)
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "ai.session",
        at - timedelta(days=days), at, allowed, named_ok and t.person is not None,
        session_id=session_id[:200],
    )  # fmt: skip
    return TimelineOut(
        session_id=t.session_id,
        person=t.person if named_ok else mask_person(t.person, t.machine),
        machine=t.machine,
        steps=[StepOut(**_slots(x)) for x in t.steps],
        masked=not named_ok,
    )


class SessionSummaryOut(BaseModel):
    session_id: str
    person: str | None
    machine: str | None
    account: str | None  # the Claude account the plugin reported
    started: str
    last: str
    length_s: int
    state: Literal["ended", "idle", "open"]
    prompts: int  # requests
    tool_calls: int
    failed: int
    unanswered: int  # tool calls with no result (blocked, interrupted, or still running)
    # Null when no token metrics arrived for this session ("Not reported", never 0).
    tokens_in: int | None
    tokens_out: int | None
    files: int  # distinct paths touched
    files_outside: int  # distinct paths written outside the session's folder
    new_mcp: list[str]  # MCP servers first used in this session (in the range)
    types: dict[str, int]  # steps per type, every type listed
    steps: int  # every step, also those the steps list leaves out
    steps_cut: bool  # the steps list stops before the session's end
    sql: str = ""  # the session's records for Logs, the window as placeholders
    masked: bool = False  # `person` and `account` are the machine (or "Hidden"), D242


@router.get("/ai/sessions/{session_id}/summary")
async def ai_session_summary(
    session_id: str,
    request: Request,
    user: CurrentUser,
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> SessionSummaryOut:
    """One session in numbers, counted over the whole session: prompts, tool calls with
    how many failed or got no result, tokens in and out (null when Claude Code telemetry
    sent none), files touched and how many were written outside the session's folder, the
    flags' inputs, and the steps per type. Metadata only. Without View people in AI usage,
    the machine stands in for the person and the account (D242). Audited as one session:
    ai.view_people when a name is shown, else ai.view, with the session id."""
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    engine: QueryEngine = request.app.state.engine
    idle = request.app.state.config.agents.session_idle_minutes
    at = app_now(request)
    index = await run_in_threadpool(request.app.state.ai_usage.first_seen, allowed)
    s = await run_in_threadpool(session_summary, engine, allowed, session_id, at, days, idle, index)
    named_ok = can_view_people(user)
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "ai.session_summary",
        at - timedelta(days=days), at, allowed,
        named_ok and (s.person is not None or s.account is not None),
        session_id=session_id[:200],
    )  # fmt: skip
    out = SessionSummaryOut(**_slots(s))
    if named_ok:
        return out
    return out.model_copy(
        update={"person": mask_person(s.person, s.machine),
                "account": mask_person(s.account, s.machine), "masked": True}
    )  # fmt: skip


class AccountRowOut(BaseModel):
    # The account, or for a viewer without View people in AI usage its first device (or
    # "Hidden"), with `os_users` left empty (D242): `AccountsOut.masked` says which.
    email: str | None
    key: str = ""  # a stable row key that is never a hidden name
    tier: str
    account_from: str | None
    devices: list[str]
    os_users: list[str]
    sessions: int
    first_seen: str | None
    last_seen: str | None
    evidence: str


class AccountsOut(BaseModel):
    days: int
    domains_set: bool
    has_signins: bool
    rows: list[AccountRowOut]
    counts: dict[str, int]
    masked: bool = False
    # The window read: the last 90 days of the choice (PR 639).
    read_start: str = ""
    read_end: str = ""


@router.get("/agents/accounts")
async def agents_accounts(
    request: Request,
    user: CurrentUser,
    days: Annotated[int, Query(ge=1, le=90)] = 30,
    start: UtcDateTime | None = None,
    end: UtcDateTime | None = None,
) -> AccountsOut:
    """Claude accounts the hooks plugin reported, by tier (ADR-0030 amendment): company
    confirmed by an Entra sign-in, company reported, company not confirmed, personal, or not
    checked; each with its evidence. Without View people in AI usage, each account shows
    its first device instead and no OS users (D242). Audited ai.view_people when names are
    shown, else ai.view."""
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    srcs = [
        (s.source_id, s.kind or "file", s.template_id) for s in request.app.state.sources.list()
    ]
    kinds = source_classes(srcs)

    def mine(ids: list[str]) -> list[str]:
        return ids if allowed is None else [s for s in ids if s in set(allowed)]

    domains = (await run_in_threadpool(request.app.state.identities.load)).domains
    at = app_now(request)
    start, end = _window(start, end, at, days)
    if end is not None:
        at = end
    out = await run_in_threadpool(
        accounts,
        request.app.state.engine,
        allowed,
        mine(kinds.get("telemetry", [])),
        mine(kinds.get("m365", [])),
        domains,
        at,
        days,
        start,
    )
    named_ok = can_view_people(user)
    rows = []
    for i, r in enumerate(out.rows):
        row = AccountRowOut(**_slots(r), key=r.email or f"row-{i}")
        if not named_ok:
            row = _masked_account(row, i)
        rows.append(row)
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "agents.accounts",
        start or at - timedelta(days=days), at, out.sources,
        named_ok and any(r.email or r.os_users for r in rows),
    )  # fmt: skip
    return AccountsOut(
        days=out.days,
        domains_set=out.domains_set,
        has_signins=out.has_signins,
        rows=rows,
        counts=out.counts,
        masked=not named_ok,
        read_start=(start or at - timedelta(days=days)).isoformat(),
        read_end=at.isoformat(),
    )


def _masked_account(row: AccountRowOut, i: int) -> AccountRowOut:
    """An account row for a viewer without View people in AI usage (D242): the first device
    for the email, no OS users, a key by place. Counts stay, rows keep their order. A
    personal domain can be a name (carol-family.example), so its evidence drops it too."""
    first = row.devices[0] if row.devices else None
    evidence = "Not an organization domain" if row.tier == "personal" else row.evidence
    return row.model_copy(
        update={"email": mask_person(row.email, first), "os_users": [], "key": f"row-{i}",
                "evidence": evidence}
    )  # fmt: skip


InventoryType = Literal["service", "agent", "mcp", "claude_account", "m365_app"]
Exporter = Annotated[User, Depends(require_role("admin", "analyst"))]
# Inventory types whose rows name people: an agent's owners, a Claude account's email.
NAMED_TYPES = ("agent", "claude_account")


class ExclusionOut(BaseModel):
    reason: str
    by: str
    at: str


class InventoryItemOut(BaseModel):
    type: InventoryType
    key: str
    name: str
    status: Status | None
    people: int
    devices: int | None
    first_seen: str | None
    last_seen: str | None
    where: list[str]
    excluded: ExclusionOut | None
    # A Claude account's tier and the evidence behind it (ADR-0054 row 8); None otherwise.
    tier: str | None = None
    evidence: str | None = None


class InventoryOut(BaseModel):
    days: int
    recalculating: bool = False  # the AI rollup's corrected days are still being built
    items: list[InventoryItemOut]
    sources_in_scope: list[str]
    # True: agents show machines, never their owners' names (D242).
    masked: bool = False
    # Active items still unreviewed: the same number as `/ai/inventory/count`.
    to_review: int = 0
    # Active items marked Not approved, counted by the same server rule as the count.
    not_approved: int = 0
    # Organization email domains are set: without them no Claude account is a company
    # account, and the Inventory says so (owner, 2026-11-21).
    domains_set: bool = True


class ExcludeIn(BaseModel):
    type: InventoryType
    key: str = Field(min_length=1, max_length=500)
    reason: str = Field(min_length=1, max_length=500)


async def _inventory(
    request: Request, user: User, days: int, reviewed_only: bool = False, ident: Any = None
) -> tuple[list[Any], list[str]]:
    """`ident`: the identity settings the caller read, so its other uses agree with the
    tiers; read here when not given. People are counted over the part of it the caller's
    rows show (`identity.page_map`), the whole map only for an administrator."""
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    if ident is None:
        ident = await run_in_threadpool(request.app.state.identities.load)
    excluded = await run_in_threadpool(Exclusions(meta).all)
    srcs = [
        (s.source_id, s.kind or "file", s.template_id) for s in request.app.state.sources.list()
    ]
    kinds = source_classes(srcs)

    def mine(ids: list[str]) -> list[str]:
        return ids if allowed is None else [s for s in ids if s in set(allowed)]

    return await run_in_threadpool(
        inventory,
        request.app.state.engine,
        request.app.state.ai_usage,
        _catalog(request),
        allowed,
        ident,
        excluded,
        app_now(request),
        days,
        can_view_people(user),
        reviewed_only,
        mine(kinds.get("telemetry", [])),
        mine(kinds.get("m365", [])),
        user.role,
    )


def _item_out(i: Any) -> InventoryItemOut:
    d = _slots(i)
    d["excluded"] = ExclusionOut(**_slots(i.excluded)) if i.excluded else None
    return InventoryItemOut(**d)


@router.get("/ai/inventory")
async def ai_inventory(
    request: Request, user: CurrentUser, days: Annotated[int, Query(ge=1, le=90)] = 30
) -> InventoryOut:
    """Everything AI seen (ADR-0038 section 7): services, agents, MCP servers, Claude
    accounts with their tiers (ADR-0054 row 8), and Microsoft 365 apps with a granted
    consent, each with its exclusion if any. Without View people in AI usage, agents show
    machines instead of owners and accounts their first device (D242). Audited
    ai.view_people when an agent with an owner or an account is listed with names, else
    ai.view."""
    # One read of the identity settings for the tiers and the domains note.
    ident = await run_in_threadpool(request.app.state.identities.load)
    items, sources = await _inventory(request, user, days, ident=ident)
    named_ok, at = can_view_people(user), app_now(request)
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "ai.inventory",
        at - timedelta(days=days), at, sources,
        named_ok and any(i.type in NAMED_TYPES and i.people for i in items),
    )  # fmt: skip
    return InventoryOut(
        days=days,
        items=[_item_out(i) for i in items],
        sources_in_scope=sources,
        masked=not named_ok,
        to_review=to_review(items),
        not_approved=not_approved(items),
        domains_set=bool(ident and ident.domains),
        recalculating=await run_in_threadpool(request.app.state.ai_rollup.rebuilding),
    )


class InventoryCountOut(BaseModel):
    to_review: int
    not_approved: int = 0


@router.get("/ai/inventory/count")
async def ai_inventory_count(request: Request, user: CurrentUser) -> InventoryCountOut:
    """How many items of the viewer's Inventory are still to review, for the rail's AI
    usage count (D258): active items nobody has marked Approved or Not approved, as the
    Inventory's header counts them, on the viewer's own sources over its 30 days; and how
    many are marked Not approved, for AI usage's Needs attention line. Numbers
    only: it names nothing, so like `/health/count` it writes no audit row. Kept in the
    page cache for 60 s, which any change in the app empties, so a review shows at once;
    the audited Inventory read never comes from this answer."""
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    cache: PageCache = request.app.state.page_cache
    key = ("ai_inventory_count", scope_key(allowed), can_view_people(user))
    hit = cache.get(key)
    if hit is None:
        items, _ = await _inventory(request, user, 30, reviewed_only=True)
        hit = (to_review(items), not_approved(items))
        cache.put(key, hit)
    review, refused = hit
    return InventoryCountOut(to_review=int(review), not_approved=int(refused))


@router.get("/ai/inventory/export")
async def ai_inventory_export(
    request: Request,
    user: Exporter,
    format: Literal["csv", "json"] = "csv",  # the query parameter's name
    days: Annotated[int, Query(ge=1, le=90)] = 30,
    type: InventoryType | None = None,  # the query parameter's name
    excluded: bool = False,
    review: Annotated[
        Literal["approved", "not_approved", "unreviewed"] | None, Query(alias="status")
    ] = None,  # `status` is the fastapi module here
) -> Response:
    """The current view as a file (row 22): admins and analysts only, every export
    audited `ai.inventory_export` with its filters and row count. Without View people in
    AI usage, agents and accounts show machines, as on the page (D242)."""
    items, sources = await _inventory(request, user, days)
    rows = [
        i for i in items
        if (type is None or i.type == type) and (i.excluded is not None) == excluded
        and (review is None or i.status == review)
    ]  # fmt: skip
    body = inventory_export(rows, format)
    detail = {"format": format, "days": days, "type": type, "excluded": excluded,
              "status": review, "rows": len(rows), "sources_in_scope": sources}  # fmt: skip
    await run_in_threadpool(
        _audit(request).audit.write, "ai.inventory_export", "success", user.user_id,
        client_ip(request), detail,
    )  # fmt: skip
    if can_view_people(user) and any(i.type in NAMED_TYPES and i.people for i in rows):
        # Agent names carry their owners and account names are emails for this caller: a
        # named export (ADR-0029 G3, G4).
        await run_in_threadpool(
            _audit(request).audit.write, "ai.export_people", "success", user.user_id,
            client_ip(request), {**detail, "surface": "ai.inventory_export"},
        )  # fmt: skip
    stamp = app_now(request).strftime("%Y%m%d-%H%M")
    return Response(
        body,
        media_type="text/csv" if format == "csv" else "application/json",
        headers={"Content-Disposition": f'attachment; filename="ai-inventory-{stamp}.{format}"'},
    )


@router.put("/ai/inventory/exclusions")
async def ai_inventory_exclude(body: ExcludeIn, request: Request, user: AdminUser) -> ExclusionOut:
    """Move an item to Excluded with a reason (row 21). It still shows in Logs, alerts,
    and AI Watch. Audited ai.inventory_exclude."""
    meta: MetaDB = request.app.state.meta
    ex = await run_in_threadpool(
        Exclusions(meta).set, body.type, body.key, body.reason, user.username
    )
    await run_in_threadpool(
        _audit(request).audit.write, "ai.inventory_exclude", "success", user.user_id,
        client_ip(request), {"type": body.type, "key": body.key[:200], "reason": ex.reason},
    )  # fmt: skip
    return ExclusionOut(**_slots(ex))


@router.delete("/ai/inventory/exclusions", status_code=status.HTTP_204_NO_CONTENT)
async def ai_inventory_include(
    request: Request,
    user: AdminUser,
    type: InventoryType,  # the query parameter's name
    key: Annotated[str, Query(min_length=1, max_length=500)],
) -> Response:
    """Move an item back to Active. Audited ai.inventory_include."""
    meta: MetaDB = request.app.state.meta
    found = await run_in_threadpool(Exclusions(meta).clear, type, key)
    if not found:
        raise NotFoundError("That item is not excluded")
    await run_in_threadpool(
        _audit(request).audit.write, "ai.inventory_include", "success", user.user_id,
        client_ip(request), {"type": type, "key": key[:200]},
    )  # fmt: skip
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class CountOut(BaseModel):
    name: str
    n: int


class ServiceSeenOut(BaseModel):
    service_id: str
    name: str
    events: int
    last_seen: str | None


class SessionLineOut(BaseModel):
    session_id: str
    machine: str | None
    started: str
    last: str
    summary: str
    flagged: bool


class FlagOut(BaseModel):
    kind: str
    text: str
    count: int
    examples: list[str]


class PersonAiOut(BaseModel):
    person: str
    start: str
    end: str
    accounts: list[AccountRowOut]
    devices: list[str]
    services: list[ServiceSeenOut]
    sessions: list[SessionLineOut]
    tools: list[CountOut]
    files: list[CountOut]
    commands: list[CountOut]
    domains: list[CountOut]
    mcp: list[CountOut]
    flags: list[FlagOut]
    cut: bool


@router.get("/ai/people/{person}/activity")
async def ai_person_activity(
    person: str,
    request: Request,
    user: CurrentUser,
    days: Annotated[int, Query(ge=1, le=30)] = 7,
) -> PersonAiOut:
    """One person's AI activity (D189): accounts and devices, AI services the network saw,
    Claude Code sessions with a one-line summary, rollups (tools, files written or edited,
    commands, web domains, MCP servers), and flags. Metadata only, from the sources the
    caller may read. Refused without View people in AI usage (D242). Audited
    ai.view_people."""
    await run_in_threadpool(require_ai_people, request, user)
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    srcs = [
        (s.source_id, s.kind or "file", s.template_id) for s in request.app.state.sources.list()
    ]
    kinds = source_classes(srcs)

    def mine(ids: list[str]) -> list[str]:
        return ids if allowed is None else [s for s in ids if s in set(allowed)]

    at = app_now(request)
    # The person's other forms, as far as the caller's scope shows them (T70, D219, D223);
    # the same window as person_activity reads.
    ident = await caller_identities(
        request, user, QueryScope(allowed, at - timedelta(days=days), at)
    )
    # Each account's tier says only whether its own domain is an organization domain.
    domains = (await run_in_threadpool(request.app.state.identities.load)).domains
    accts = await run_in_threadpool(
        accounts, request.app.state.engine, allowed, mine(kinds.get("telemetry", [])),
        mine(kinds.get("m365", [])), domains, at, max(days, 30),
    )  # fmt: skip
    catalog = _catalog(request)
    out = await run_in_threadpool(
        person_activity, request.app.state.engine, allowed, ident, catalog.domain_table(),
        {s.id: s.name for s in catalog.services()}, accts.rows, person[:256], at, days,
        request.app.state.ai_rollup,
    )  # fmt: skip
    await run_in_threadpool(
        audit_ai_view, _audit(request).audit, user, client_ip(request), "ai.person_activity",
        at - timedelta(days=days), at, out.sources, True, person=out.person[:256],
    )  # fmt: skip
    return PersonAiOut(
        person=out.person, start=out.start, end=out.end,
        accounts=[AccountRowOut(**_slots(a)) for a in out.accounts], devices=out.devices,
        services=[ServiceSeenOut(**_slots(s)) for s in out.services],
        sessions=[SessionLineOut(**_slots(s)) for s in out.sessions],
        tools=[CountOut(**_slots(c)) for c in out.tools],
        files=[CountOut(**_slots(c)) for c in out.files],
        commands=[CountOut(**_slots(c)) for c in out.commands],
        domains=[CountOut(**_slots(c)) for c in out.domains],
        mcp=[CountOut(**_slots(c)) for c in out.mcp],
        flags=[FlagOut(**_slots(f)) for f in out.flags], cut=out.cut,
    )  # fmt: skip
