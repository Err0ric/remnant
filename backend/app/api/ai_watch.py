"""AI Watch API: the Dashboard summary (ADR-0035 rows 10, 12, 13), the watch settings with
its detections (ADR-0055), and whether its checks are failing (D175). Router only.
"""

from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.ai import detections
from app.ai.detections import MAX_PASTE_SITES
from app.ai.people_view import audit_ai_view, can_view_people
from app.ai.watch import AiWatch, WatchSettings, describe
from app.ai.watch_summary import source_classes
from app.ai.watch_summary import summary as watch_summary
from app.alerts.external_cap import MAX_TARGETS
from app.alerts.item_records import AlertItem
from app.alerts.items import AlertItems
from app.api.access import AdminUser, CurrentUser, MasksAiPeople, audit, client_ip
from app.api.access import now as app_now
from app.api.ai import _allowed, _audit, _slots
from app.api.cache import STALE_MAX_S, PageCache, Refresher, scope_key
from app.auth.users import User
from app.core.errors import ParamInvalidError
from app.core.job_status import Failure
from app.engine.duckdb import QueryScope
from app.meta.page_loads import AI_WATCH, PageLoadAudit, declared

# Before the Activity router's routes, where the summary sat in the one router (the match order).
summary_router = APIRouter(tags=["ai"])
router = APIRouter(tags=["ai"])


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


@summary_router.get(
    "/ai/watch/summary", response_model=WatchSummaryOut, dependencies=[MasksAiPeople]
)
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
    allowed = await _allowed(request, user)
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
    target_ids: list[str] = Field(default_factory=list, max_length=MAX_TARGETS)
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
    message: str | None = None  # the safe message alone, for words that are not a log line
    extra: dict[str, str] = {}  # the job's own fields (the monthly run: month, reason, stopped)


class WatchStatusOut(BaseModel):
    failing: list[FailingOut]


def failing_out(failures: list[Failure], admin: bool) -> list[FailingOut]:
    return [
        FailingOut(
            job=f.job, since=f.since, last_at=f.last_at, count=f.count,
            detail=describe(f.error, f.engine_error, f.detail) if admin else None,
            message=f.detail if admin else None, extra=f.extra if admin else {},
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
    await audit(request, user, "ai.watch_check", {"failed": [s for s, d in steps if d is not None]})
    return [WatchStepOut(step=s, ok=d is None, detail=d) for s, d in steps]
