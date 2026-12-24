"""Entity risk and the investigator graph (ADR-0016 rows 4, 5, 7). Router only.

Numbers come from the caller's own events view; reading them is audited
(`investigate.risk`, `investigate.graph`) with the sources read.
"""

from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.ai.catalog import Catalog
from app.ai.identity import IdentityMap, IdentityStore
from app.ai.people_view import audit_ai_view, can_view_people
from app.api.access import (
    CurrentUser,
    MasksAiPeople,
    audit,
    client_ip,
    require_ai_people,
)
from app.auth.users import User
from app.core import clock
from app.core.errors import SearchInvalidError
from app.core.times import UtcDateTime
from app.core.timing import phase
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.views import permitted_sources
from app.enrich.geoip import GeoIP
from app.meta.db import MetaDB
from app.search import entity_signals
from app.search.ai_graph import ai_graph
from app.search.entities import entity_risk, to_json
from app.search.entity_graph import entity_graph
from app.search.entity_summary import entity_summary
from app.search.lookup import lookup
from app.search.targeted import place

router = APIRouter(tags=["investigate"])


class RiskOut(BaseModel):
    kind: Literal["user", "ip", "host"]
    value: str
    score: int
    critical: int
    high: int
    medium: int
    low: int
    flagged_runs: int
    events: int
    rules: list[str]
    search_sql: str
    names: list[str]  # users: the logged names counted as this person (ADR-0018)
    # D195: the other signals, each its own column, and the points each part adds.
    failed_signins: int
    mail_rules: int
    consents: int
    attacks: int
    alerts: int
    ai_flags: list[str]
    parts: dict[str, int]


class PlaceOut(BaseModel):
    label: str
    attempts: int


class TargetedOut(BaseModel):
    """A username tried in failed sign-ins that is nobody's (D212)."""

    value: str
    attempts: int
    sources: list[str]
    hosts: list[str]
    names: list[str]
    countries: list[PlaceOut]  # empty when GeoIP enrichment is off
    asns: list[PlaceOut]


class RiskResponse(BaseModel):
    users: list[RiskOut]
    ips: list[RiskOut]
    hosts: list[RiskOut]
    targeted: list[TargetedOut] = []
    targeted_total: int = 0
    # People, one per Identities key; `users` stops at 100. A lower bound when only the
    # busiest 1,000 names were read (`users_total_at_least`), the exact count otherwise.
    users_total: int = 0
    users_total_at_least: bool = False
    # Machine and service accounts (D292): not people, so not in `users` or its total;
    # the page shows them under its Accounts filter. Ranked as the users, 100 at most.
    accounts: list[RiskOut] = []
    accounts_total: int = 0
    accounts_total_at_least: bool = False
    matches_considered: int
    sources: list[str]
    # Without View people in AI usage, people carry no AI Watch flags or alerts (D242).
    ai_people_hidden: bool = False


class CardOut(BaseModel):
    id: str
    lane: int
    label: str
    sublabel: str
    events: int
    matches: int
    max_severity: int
    badges: list[str]
    search_sql: str | None
    group: str
    hint: str = ""  # a real line behind a plain label (sign-in cards), for hover


class EdgeOut(BaseModel):
    source: str
    target: str
    events: int


class ActivityOut(BaseModel):
    outcome: str
    kind: str
    user: str | None
    target: str | None
    events: int
    first: str | None
    last: str | None
    example: str
    search_sql: str


class TargetOut(BaseModel):
    kind: str
    value: str
    events: int


class SignInSliceOut(BaseModel):
    key: str
    label: str
    count: int
    search_sql: str


class GeoBrief(BaseModel):
    country: str | None = None
    country_name: str | None = None
    asn: int | None = None
    org: str | None = None


class SummaryOut(BaseModel):
    kind: str
    value: str
    events: int
    sign_ins: int
    succeeded: int
    failed: int
    users: int
    hosts: int
    addresses: int
    service_addresses: int = 0
    succeeded_by_line: int = 0
    # False where How it connects names no card by its line (no View people in AI usage on
    # an address's or a host's page): the cards `succeeded_by_line` counts are templates'.
    lines_named: bool = True
    first_seen: str | None
    last_seen: str | None
    sources: list[str]
    activities: list[ActivityOut]
    targets: list[TargetOut]
    search_sql: str
    # The page's Sign-ins by outcome filter (D158); never sent before the review of #723.
    sign_in_slices: list[SignInSliceOut] = []
    geo: GeoBrief | None = None
    # An address's or a host's page without View people in AI usage: no activity names its
    # user and no user is listed; true only when a name was left out (owner, 2026-12-06).
    names_hidden: bool = False


class LookupHit(BaseModel):
    kind: Literal["ip", "user", "host", "service"]
    value: str
    label: str
    events: int | None
    last_seen: str | None
    geo: GeoBrief | None = None
    aliases: list[str] = []  # other forms of the same person (ADR-0018)


class LookupOut(BaseModel):
    hits: list[LookupHit]
    days: int


class GraphOut(BaseModel):
    mode: Literal["entity", "ai"]
    lanes: list[str]
    cards: list[CardOut]
    edges: list[EdgeOut]
    more: list[int]
    sources: list[str]
    # AI flow without View people in AI usage: people are cards by machine, never by name,
    # and cannot be followed (D242).
    masked: bool = False


async def _scope(
    request: Request, user: CurrentUser, start: datetime | None, end: datetime | None
) -> tuple[list[str] | None, QueryScope]:
    allowed = await run_in_threadpool(permitted_sources, request.app.state.meta, user)
    return allowed, QueryScope(sources=allowed, start=start, end=end)


def page_names(kind: str | None, user: User) -> bool:
    """Whether an entity page names people: an address's and a host's only with View people
    in AI usage, and then their Logs links may filter by a name; without it no answer and no
    link names one (owner, 2026-12-06). A person's page is the person the caller named."""
    return kind == "user" or can_view_people(user)


async def _identities(request: Request, scope: QueryScope, user: User) -> IdentityMap:
    """The part of Identities the caller's scope shows (T70, D219): a person's other
    accounts, from sources the caller cannot read, never reach a page or its search.
    Kept for a minute per caller and scope, so a page's calls share one scan."""
    store: IdentityStore = request.app.state.identities
    engine: QueryEngine = request.app.state.engine
    return await run_in_threadpool(
        store.scoped, engine, scope, ["actor_user_name"], user.user_id, user.role
    )


@router.get("/entities/risk", dependencies=[MasksAiPeople])
async def risk(
    request: Request,
    user: CurrentUser,
    start: UtcDateTime | None = None,
    end: UtcDateTime | None = None,
) -> RiskResponse:
    """Users, source IPs, and hosts seen in the range, ranked by a score whose parts are
    shown: rule matches, flagged runs, failed sign-ins, risky inbox rules, app consents, AI
    watch flags, attack hits, and alerts naming them (D195); then by events. Without View
    people in AI usage, people have no AI watch flags and no AI Watch alerts counted (D242)."""
    # Named phases in Server-Timing, so a slow load shows where it went (review item 7).
    with phase("access"):
        allowed, scope = await _scope(request, user, start, end)
    engine: QueryEngine = request.app.state.engine
    meta: MetaDB = request.app.state.meta
    with phase("identities"):
        ident = await _identities(request, scope, user)
    named_ok = can_view_people(user)
    ranked, considered, read, spl, people = await run_in_threadpool(
        entity_risk, engine, meta, allowed, scope, ident, request.app.state.ai_usage, named_ok
    )
    with phase("enrichment"):
        await run_in_threadpool(place, spl.rows, request.app.state.geoip)
    with phase("audit"):
        # One audit row per load (owner, 2026-11-12; amends ADR-0029 G3 for this page).
        # `ai.view_people` when the answer shows AI usage by person (an AI watch flag, or
        # an AI Watch alert counted on a person's row): G3's row, naming this page as its
        # surface. Otherwise the page's own `investigate.risk` row, which says no names
        # were shown; there is no separate `ai.view` row.
        named = False
        if named_ok:
            about = await run_in_threadpool(entity_signals.ai_alert_people, meta, allowed, scope)
            named = any(
                r.ai_flags or (r.alerts and about & {n.lower() for n in [r.value, *r.names]})
                for r in [*ranked["user"], *people.accounts]
            )
        if named:
            await run_in_threadpool(
                audit_ai_view, request.app.state.auth.audit, user, client_ip(request),
                "investigate.risk", scope.start, scope.end, read, True,
            )  # fmt: skip
        else:
            await audit(
                request, user, "investigate.risk",
                {"sources_in_scope": read, "ai_view": "no_names",
                 "start": scope.start.isoformat() if scope.start else None,
                 "end": scope.end.isoformat() if scope.end else None},
            )  # fmt: skip
    targeted_rows = []
    for t in spl.rows:
        data = to_json(t)
        data.pop("ips", None)  # only places are shown, never the addresses behind them
        targeted_rows.append(TargetedOut(**data))
    return RiskResponse(
        users=[RiskOut(**to_json(r)) for r in ranked["user"]],
        ips=[RiskOut(**to_json(r)) for r in ranked["ip"]],
        hosts=[RiskOut(**to_json(r)) for r in ranked["host"]],
        targeted=targeted_rows,
        targeted_total=spl.total,
        users_total=people.total,
        users_total_at_least=people.at_least,
        accounts=[RiskOut(**to_json(r)) for r in people.accounts],
        accounts_total=people.accounts_total,
        accounts_total_at_least=people.accounts_at_least,
        matches_considered=considered,
        sources=read,
        ai_people_hidden=not named_ok,
    )


@router.get("/entities/graph", dependencies=[MasksAiPeople])
async def graph(
    request: Request,
    user: CurrentUser,
    mode: Literal["entity", "ai"] = "entity",
    kind: Literal["user", "ip", "host", "mcp", "service"] | None = None,
    value: str | None = Query(default=None, max_length=512),
    start: UtcDateTime | None = None,
    end: UtcDateTime | None = None,
) -> GraphOut:
    """Entity mode: Entity, Sources, Activities, Targets. AI flow: People, AI clients,
    Tools and MCP servers, Destinations; optionally for one person, MCP server, or service.
    Without View people in AI usage the AI flow shows machines for people, and a person
    asked for is refused (D242); the AI flow is also audited ai.view_people or ai.view. An
    address's or a host's lanes then name no person and open Logs by no name (owner,
    2026-12-06)."""
    named_ok = mode == "entity" or can_view_people(user)
    if mode == "ai" and kind == "user":
        await run_in_threadpool(require_ai_people, request, user)
    allowed, scope = await _scope(request, user, start, end)
    engine: QueryEngine = request.app.state.engine
    if mode == "entity":
        if kind not in ("user", "ip", "host") or not value:
            raise SearchInvalidError("Pick a user, IP address, or host to investigate")
        meta: MetaDB = request.app.state.meta
        ident = await _identities(request, scope, user)
        names = {t.id: t.name for t in request.app.state.templates.all()}
        g = await run_in_threadpool(
            entity_graph, engine, meta, allowed, scope, kind, value, ident, names,
            page_names(kind, user),
        )  # fmt: skip
    else:
        if kind not in (None, "user", "mcp", "service") or (kind and not value):
            raise SearchInvalidError("AI flow is for a person, an MCP server, or an AI service")
        catalog: Catalog = request.app.state.ai_catalog
        ident = await _identities(request, scope, user)
        aliases = await run_in_threadpool(request.app.state.identities.match_aliases)
        g = await run_in_threadpool(
            ai_graph, engine, catalog, scope, kind, value, ident, request.app.state.ai_rollup,
            named_ok, aliases=aliases,
        )  # fmt: skip
        people = any(c.lane == 0 and c.group == "People" for c in g.cards)
        await run_in_threadpool(
            audit_ai_view, request.app.state.auth.audit, user, client_ip(request), "ai.flow", start,
            end, g.sources, named_ok and people, kind=kind, value=(value or "")[:200],
        )  # fmt: skip
    await audit(
        request,
        user,
        "investigate.graph",
        {"mode": mode, "kind": kind, "value": (value or "")[:200], "sources_in_scope": g.sources},
    )
    return GraphOut(**to_json(g), masked=not named_ok)


@router.get("/entities/summary")
async def summary(
    request: Request,
    user: CurrentUser,
    kind: Literal["user", "ip", "host"],
    value: str = Query(min_length=1, max_length=512),
    start: UtcDateTime | None = None,
    end: UtcDateTime | None = None,
) -> SummaryOut:
    """The top of an entity's page: counts, sign-in outcomes, who and what it touched,
    first and last seen, and activities by outcome with a real example line. An address's
    or a host's page names no user without View people in AI usage (owner, 2026-12-06)."""
    _allowed, scope = await _scope(request, user, start, end)
    engine: QueryEngine = request.app.state.engine
    ident = await _identities(request, scope, user)
    names = {t.id: t.name for t in request.app.state.templates.all()}
    named = page_names(kind, user)
    s = await run_in_threadpool(entity_summary, engine, scope, kind, value, ident, names, named)
    geo = None
    if kind == "ip":
        geoip: GeoIP = request.app.state.geoip
        found = await run_in_threadpool(geoip.enrich, [value])
        if value in found:
            info = found[value]
            geo = GeoBrief(
                country=info.country,
                country_name=info.country_name,
                asn=info.asn,
                org=info.org,
            )
    await audit(
        request,
        user,
        "investigate.summary",
        {"kind": kind, "value": value[:200], "sources_in_scope": s.read},
    )
    data = to_json(s)
    data.pop("read", None)
    return SummaryOut(**data, geo=geo)


LOOKUP_DAYS = 30


@router.get("/entities/lookup")
async def entity_lookup(
    request: Request,
    user: CurrentUser,
    q: str = Query(min_length=2, max_length=100),
    start: UtcDateTime | None = None,
    end: UtcDateTime | None = None,
) -> LookupOut:
    """The top bar search (ADR-0038 edit 10): addresses, users, and hosts seen in the
    caller's own sources (the last 30 days unless a range is given), and AI services by
    name."""
    end = end or clock.now()
    start = start or end - timedelta(days=LOOKUP_DAYS)
    _allowed, scope = await _scope(request, user, start, end)
    engine: QueryEngine = request.app.state.engine
    catalog: Catalog = request.app.state.ai_catalog
    services = await run_in_threadpool(catalog.services)
    ident = await _identities(request, scope, user)
    found = await run_in_threadpool(lookup, engine, scope, q, services, ident)
    geoip: GeoIP = request.app.state.geoip
    ips = [h.value for h in found.hits if h.kind == "ip"]
    geo = await run_in_threadpool(geoip.enrich, ips) if ips else {}
    await audit(
        request,
        user,
        "investigate.lookup",
        {"q": q[:100], "sources_in_scope": found.read},
    )
    hits = []
    for h in found.hits:
        info = geo.get(h.value) if h.kind == "ip" else None
        hits.append(
            LookupHit(
                kind=h.kind,  # type: ignore[arg-type]  # one of the four, set in lookup()
                value=h.value,
                label=h.label,
                events=h.events,
                last_seen=h.last_seen,
                aliases=h.aliases,
                geo=GeoBrief(
                    country=info.country,
                    country_name=info.country_name,
                    asn=info.asn,
                    org=info.org,
                )
                if info
                else None,
            )
        )
    return LookupOut(hits=hits, days=LOOKUP_DAYS)
