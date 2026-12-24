"""Agents API: Claude Code sessions from the hooks plugin (ADR-0026), the Claude accounts
it reported (ADR-0030), and one person's AI activity (D189). Router only.
"""

from dataclasses import replace
from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.ai.accounts import accounts
from app.ai.identity import person_match
from app.ai.people_view import audit_ai_view, can_view_people, mask_person
from app.ai.person_ai import activity as person_activity
from app.ai.session_summary import summary as session_summary
from app.ai.sessions import MAX_SESSIONS, sessions, timeline
from app.api.access import CurrentUser, MasksAiPeople, client_ip, require_ai_people
from app.api.access import now as app_now
from app.api.ai import _allowed, _audit, _catalog, _readable, _slots, _window
from app.api.identities import caller_identities
from app.core.times import UtcDateTime
from app.engine.duckdb import QueryEngine, QueryScope

router = APIRouter(tags=["ai"])
# After the Inventory routes, where this route sat in the one router (the match order).
person_router = APIRouter(tags=["ai"])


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
    blocked: int = 0  # "Blocked or failed call": `sessions.blocked`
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


def _masked_session[T: (SessionOut, SessionSummaryOut)](s: T) -> T:
    """A session, or its summary, for a viewer without View people in AI usage (D242): the
    person and the Claude account as the session's machine, or "Hidden"."""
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


@router.get("/ai/sessions", dependencies=[MasksAiPeople])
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
    allowed = await _allowed(request, user)
    engine: QueryEngine = request.app.state.engine
    idle = request.app.state.config.agents.session_idle_minutes
    at = app_now(request)
    # With `start`, exactly the page's time (Agents, PR 639); `days` otherwise.
    start, end = _window(start, end, at, days)
    mine = name = None
    bound: dict[str, Any] | None = None
    if person:
        # The person page's rule and name (`person_ai.activity`): every form of the name as
        # far as the caller's scope shows them (T70, D219, D223), over the whole window, so
        # the totals count this person's sessions.
        ident = await caller_identities(
            request, user, QueryScope(allowed, start or at - timedelta(days=days), end or at)
        )
        (mine, bound), name = person_match(ident, ident.keys_for(person)), ident.key(person)
    index = await run_in_threadpool(request.app.state.ai_usage.first_seen, allowed)
    rows = await run_in_threadpool(
        sessions, engine, allowed, at, days, idle, start, end, index, MAX_SESSIONS, mine, bound
    )
    if name is not None:
        rows = [replace(s, person=name) for s in rows]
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


@router.get("/ai/sessions/{session_id}", dependencies=[MasksAiPeople])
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
    allowed = await _allowed(request, user)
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
    blocked: int  # "Blocked or failed call": `sessions.blocked`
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


@router.get("/ai/sessions/{session_id}/summary", dependencies=[MasksAiPeople])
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
    allowed = await _allowed(request, user)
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
    return out if named_ok else _masked_session(out)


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


@router.get("/agents/accounts", dependencies=[MasksAiPeople])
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
    allowed = await _allowed(request, user)
    telemetry, m365 = _readable(request, allowed)
    domains = (await run_in_threadpool(request.app.state.identities.load)).domains
    at = app_now(request)
    start, end = _window(start, end, at, days)
    if end is not None:
        at = end
    out = await run_in_threadpool(
        accounts,
        request.app.state.engine,
        allowed,
        telemetry,
        m365,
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
    blocked: int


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


@person_router.get("/ai/people/{person}/activity", dependencies=[MasksAiPeople])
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
    allowed = await _allowed(request, user)
    telemetry, m365 = _readable(request, allowed)
    at = app_now(request)
    # The person's other forms, as far as the caller's scope shows them (T70, D219, D223);
    # the same window as person_activity reads.
    ident = await caller_identities(
        request, user, QueryScope(allowed, at - timedelta(days=days), at)
    )
    # Each account's tier says only whether its own domain is an organization domain.
    domains = (await run_in_threadpool(request.app.state.identities.load)).domains
    accts = await run_in_threadpool(
        accounts, request.app.state.engine, allowed, telemetry, m365, domains, at, max(days, 30),
    )  # fmt: skip
    catalog = _catalog(request)
    aliases = await run_in_threadpool(request.app.state.identities.match_aliases)
    out = await run_in_threadpool(
        person_activity, request.app.state.engine, allowed, ident, catalog.domain_table(),
        {s.id: s.name for s in catalog.services()}, accts.rows, person[:256], at, days,
        request.app.state.ai_rollup, aliases=aliases,
        idle_minutes=request.app.state.config.agents.session_idle_minutes,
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
