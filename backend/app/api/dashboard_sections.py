"""/api/dashboard/sections: Identity, Attacks and access, and Detections for one page
window (ADR-0038 edit 10). Router only; the numbers come from `app.search.dashboard` on the
caller's own view. Audited as `dashboard.sections` with the sources read, or, with the
Dashboard's page-load headers, by its visit's `dashboard.view` row (`app.meta.page_loads`)."""

from datetime import datetime
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.api.access import CurrentUser, client_ip
from app.api.cache import STALE_MAX_S, PageCache, scope_key
from app.auth.users import User
from app.core import clock
from app.core.windows import Window
from app.engine.views import permitted_sources
from app.enrich import networks
from app.enrich.geoip import GeoInfo, GeoIP
from app.meta.page_loads import PageLoadAudit, declared
from app.search.dashboard_sections import PARTS, sections
from app.search.entities import to_json

router = APIRouter(tags=["dashboards"])


class KpiOut(BaseModel):
    value: int
    before: int | None
    extra: int | None
    # Search query templates with `{from}` and `{to}` for the window (ADR-0039).
    drill: str | None = None
    drill_before: str | None = None
    extra_drill: str | None = None


class SeriesOut(BaseModel):
    label: str
    counts: list[int]
    level: str | None
    drill: str | None = None


class RowOut(BaseModel):
    label: str
    count: int
    kind: str
    detail: str
    last: str | None
    drill: str | None = None
    # Detections' involved rows: how many rules matched this host or person.
    rules: int | None = None


class HistoryOut(BaseModel):
    compared: bool
    since: datetime | None
    # While not compared: when the window before will be covered ("comparisons start").
    starts: datetime | None = None


class TrendOut(BaseModel):
    points: list[datetime]
    counts: list[int]
    before: list[int]


class IdentityOut(BaseModel):
    failed: KpiOut
    outside: KpiOut | None
    inbox_rules: KpiOut
    consents: KpiOut
    role_grants: KpiOut
    ca_edits: KpiOut
    sign_ins: int
    failed_trend: TrendOut
    top_failing: list[RowOut]
    history: HistoryOut


class AttacksOut(BaseModel):
    failures: KpiOut
    addresses: KpiOut
    countries: KpiOut | None
    vpn_outside: KpiOut | None
    has_vpn: bool
    by_host: list[SeriesOut]
    top_sources: list[RowOut]
    history: HistoryOut


class DetectionsOut(BaseModel):
    matches: KpiOut
    rules_matched: KpiOut
    hosts: KpiOut
    users: KpiOut
    by_rule: list[SeriesOut]
    involved: list[RowOut]
    history: HistoryOut
    # Matched events by the highest rule level that matched each: critical, high, medium,
    # low, informational, none. They add up to `matches.value`.
    by_top_level: dict[str, int]
    # Matches with no event time, in no count; the rules a run of which in the window kept
    # only its first `kept_per_run` matches, so the counts are lower bounds (ADR-0058
    # question 17), and the same for the window before, which the changes compare against.
    undated: int
    capped: list[str]
    capped_before: list[str]
    kept_per_run: int


class SectionsOut(BaseModel):
    window: Literal["24h", "7d", "30d"]
    # When these numbers were computed: the page shows "updated N s ago" (D147).
    updated_at: datetime | None = None
    start: datetime
    end: datetime
    before: datetime
    buckets: list[datetime]
    approved_set: bool
    has_public: bool
    geoip_date: str | None
    identity: IdentityOut | None
    attacks: AttacksOut | None
    detections: DetectionsOut | None
    # Detections is absent because no rule is enabled: the page offers Enable rules.
    no_rules: bool = False


Part = Literal["identity", "attacks", "detections"]


@router.get("/dashboard/sections", response_model=SectionsOut)
async def dashboard_sections(
    request: Request,
    user: CurrentUser,
    window: Window = "7d",
    part: Part | None = None,
    tz: Annotated[str, Query(max_length=64)] = "UTC",
) -> Response:
    """The Dashboard's default sections for the caller, against the window before. A
    section is null when the caller has no source for it, or when `part` asks for another
    one (the page loads each section on its own, so a slow one holds up only itself).
    Days are the viewer's (`tz`, an IANA name; UTC otherwise).
    Numbers are kept for 60 s per caller's sources, window, and part (`app.api.cache`)."""
    app = request.app
    allowed = await run_in_threadpool(permitted_sources, app.state.meta, user)
    cache: PageCache = app.state.page_cache
    # A hit reads nothing else and sends the stored bytes (owner, 2026-11-01: hits took
    # 140 to 180 ms reading settings and re-serializing). Settings and source changes
    # empty the cache (`clear_on_change`), so they need not be in the key.
    key = ("sections", scope_key(allowed), window, part, tz)
    default = window == "7d"  # refreshed in the background, served at once (D147)

    def compute(_viewer: User, scope: list[str] | None) -> tuple[bytes, list[str]]:
        meta = app.state.meta
        places = networks.load(meta)
        srcs = [(s.source_id, s.kind or "file", s.template_id) for s in app.state.sources.list()]
        geoip: GeoIP = app.state.geoip

        def geo(ips: list[str]) -> dict[str, GeoInfo]:
            # Every address the card counts (its section's limit), not the page lookup cap.
            return geoip.enrich(ips, limit=len(ips))

        out = sections(
            app.state.engine, meta, scope, srcs, places, geo, window, clock.now(),
            app.state.m365_rollup, PARTS if part is None else (part,), tz,
            app.state.auth_rollup, app.state.identities.load(), _viewer.role,
        )  # fmt: skip
        data = to_json(out)
        data["geoip_date"] = app.state.feeds.state("geoip_country").installed_at
        data["updated_at"] = clock.now()
        read = data.pop("read", None) or []
        return SectionsOut(**data).model_dump_json().encode(), read

    hit = cache.peek(key, STALE_MAX_S) if default else cache.get(key)
    if hit is not None:
        body, read = cast(tuple[bytes, list[str]], hit[0] if default else hit)
        await run_in_threadpool(
            _audit, request, user, window, part, allowed,
            {"window": window, "part": part, "cached": True, "sources_in_scope": read},
        )  # fmt: skip
        if default:  # seen now: refreshed while viewed, again after a lapse (D147)
            app.state.refresher.watch(key, user.user_id, scope_key(allowed), compute)
        return Response(body, media_type="application/json")

    body, read = await run_in_threadpool(compute, user, allowed)
    await run_in_threadpool(
        _audit, request, user, window, part, allowed,
        {"window": window, "part": part, "sources_in_scope": read},
    )  # fmt: skip
    cache.put(key, (body, read))
    if default:
        app.state.refresher.watch(key, user.user_id, scope_key(allowed), compute)
    return Response(body, media_type="application/json")


def _audit(
    request: Request,
    user: User,
    window: str,
    part: str | None,
    allowed: list[str] | None,
    detail: dict[str, object],
) -> None:
    """One `dashboard.sections` row, or, with the Dashboard's page-load headers, its
    visit's `dashboard.view` row when no row of the visit covers this request yet. Both are
    written before the answer. Blocking."""
    loads: PageLoadAudit = request.app.state.page_loads
    loads.record(
        declared(request.headers), user.user_id, client_ip(request),
        [part] if part else list(PARTS), window, allowed, ("dashboard.sections", detail),
    )  # fmt: skip
