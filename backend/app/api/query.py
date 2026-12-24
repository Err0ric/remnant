"""POST /api/query: run guarded SQL against the caller's events view. Router only."""

import math
import re
import time
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from app.api.access import CurrentUser, SqlUser, client_ip
from app.auth.service import AuthService
from app.auth.users import User
from app.core import clock
from app.core.errors import AppError, ParamInvalidError, QueryTimeoutError, SearchInvalidError
from app.core.times import UtcDateTime
from app.engine.duckdb import QueryEngine, QueryResult, QueryScope
from app.engine.export import to_csv
from app.engine.views import permitted_sources, scope_sources
from app.enrich.geoip import GeoIP
from app.enrich.intel import ThreatIntel
from app.meta.db import MetaDB
from app.search.entity_graph import CLASS_NAMES
from app.search.facet_days import Newest, newest_with_matches
from app.search.newest import newest_first
from app.search.params import IDENTITY_PARAMS, RESERVED, compile_sql, identity_values, placeholders
from app.search.presets import presets
from app.search.refine import refine_sql
from app.search.simple import MAX_TEXT, compile_search

router = APIRouter(tags=["query"])
Scalar = Annotated[str, StringConstraints(max_length=2048)] | int | float | bool | None


# The longest SQL a person may send (Logs, the CLI, saved searches). Server-built SQL that
# runs by id (an Ask answer) is not typed, so it is not held to it; the guard reads both.
MAX_TYPED_SQL = 20_000


class QueryRequest(BaseModel):
    sql: str = Field(min_length=1, max_length=MAX_TYPED_SQL)
    start: UtcDateTime | None = None
    end: UtcDateTime | None = None
    # A filter only: intersected with the sources the caller may read, never a grant.
    sources: list[str] | None = Field(default=None, max_length=200)
    # Values for $name placeholders (Simple search sends these). Bound by the driver,
    # never formatted into the SQL.
    params: dict[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,30}$")], Scalar] = (
        Field(default_factory=dict, max_length=100)
    )
    # The Simple search text `sql` and `params` were compiled from, when they were: the
    # newest events are then read newest day first (`search/newest.py`), with the same
    # answer. Used only when the text compiles to exactly this SQL and these values.
    text: str | None = Field(default=None, max_length=MAX_TEXT)


class HeldQuery(QueryRequest):
    """SQL the server holds and runs by id, never sent by the client: an Ask answer, whose
    library SQL may be built from the AI catalog (fix list 2026-11-16 item 20). Only the
    typed-SQL length limit is lifted; it goes through the same guard, view, and audit."""

    sql: str = Field(min_length=1)


class GeoOut(BaseModel):
    country: str | None
    country_name: str | None
    asn: int | None
    org: str | None


class IntelHitOut(BaseModel):
    feed: str
    type: str
    threat: str
    last_seen: str | None


class QueryResponse(BaseModel):
    columns: list[str]
    rows: list[list[object]]
    row_count: int
    truncated: bool
    elapsed_ms: int
    executed_sql: str
    sources: list[str]
    # Public addresses in the rows, looked up in the local GeoIP files (ADR-0023 row 6).
    geo: dict[str, GeoOut] = Field(default_factory=dict)
    # Values in the rows that appear in an enabled threat intel list (ADR-0023 row 7).
    intel: dict[str, list[IntelHitOut]] = Field(default_factory=dict)


def _geo(request: Request, rows: list[list[object]]) -> dict[str, GeoOut]:
    geoip: GeoIP = request.app.state.geoip
    found = geoip.enrich(v for row in rows for v in row)
    return {k: GeoOut(**asdict(v)) for k, v in found.items()}


def _intel(request: Request, rows: list[list[object]]) -> dict[str, list[IntelHitOut]]:
    matcher: ThreatIntel = request.app.state.intel
    found = matcher.match(v for row in rows for v in row)
    return {k: [IntelHitOut(**asdict(h)) for h in v] for k, v in found.items()}


def _placeholders(
    sql: str,
    given: dict[str, Any],
    start: datetime | None,
    end: datetime | None,
    identities: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """`{{start}}`, `{{end}}`, and `{{name}}` work here as in a saved search (SPEC 5.4), so
    a query written for saving runs on the Search page as it will when saved: start and
    end come from the time range, other names from `params`, all bound by the driver.
    `{{person:col}}` and `{{org_domains}}` read Identities as they are now (D205); the
    client can never supply those values."""
    names = placeholders(sql)
    if not names and not identities:
        return compile_sql(sql), dict(given)  # compile_sql refuses the bound names (T70)
    values: dict[str, Any] = {
        k: v for k, v in given.items() if k not in RESERVED and k not in IDENTITY_PARAMS
    }
    missing = sorted(n for n in names - RESERVED if n not in values)
    if missing:
        raise ParamInvalidError(f"No value for {', '.join('{{' + n + '}}' for n in missing)}")
    if "start" in names:
        values["start"] = start or datetime(1970, 1, 1, tzinfo=UTC)
    if "end" in names:
        values["end"] = end or clock.now()
    values |= identities or {}
    return compile_sql(sql), values


async def _identities(request: Request, sql: str, scope: QueryScope, user: User) -> dict[str, Any]:
    """Only the part of the Identities map the caller's own scope shows (T70, D219)."""
    store = getattr(request.app.state, "identities", None)
    engine: QueryEngine = request.app.state.engine
    return await run_in_threadpool(
        identity_values, sql, store, engine, scope, user.user_id, user.role
    )


def _simple_text(body: QueryRequest) -> str | None:
    """The request's Simple search text when its SQL and values are exactly what the text
    compiles to (server-built, newest first); otherwise None and the SQL runs as written."""
    if body.text is None:
        return None
    try:
        compiled = compile_search(body.text)
    except SearchInvalidError:
        return None

    same = compiled.sql == body.sql and compiled.params.keys() == body.params.keys()
    same = same and all(_same_value(v, body.params[k]) for k, v in compiled.params.items())
    return body.text if same else None


def _same_value(ours: Any, posted: Any) -> bool:
    """A compiled value and the one the browser posted back after a JSON round trip: the
    same number counts once as int and once as float (100.0 arrives as 100); strings stay
    strings, a bool is never a number, and NaN or an infinity never matches. The search
    then runs with the compiled values, which equal what was posted."""
    if isinstance(ours, bool) or isinstance(posted, bool):
        return type(ours) is type(posted) and ours == posted
    if isinstance(ours, int | float) and isinstance(posted, int | float):
        return math.isfinite(ours) and math.isfinite(posted) and ours == posted
    return type(ours) is type(posted) and ours == posted


async def _run_audited(
    body: QueryRequest,
    request: Request,
    user: User,
    action: str,
    extra: dict[str, object] | None = None,
    max_rows: int | None = None,
    held: list[str] | None = None,
    quiet: bool = False,
) -> QueryResult:
    engine: QueryEngine = request.app.state.engine
    auth: AuthService = request.app.state.auth
    meta: MetaDB = request.app.state.meta
    # Scope comes from the caller's grants; the client list can only narrow it (rule 13).
    # `held`: for a query made earlier, the sources the caller could read then.
    allowed = scope_sources(await run_in_threadpool(permitted_sources, meta, user), held)
    sources = scope_sources(allowed, body.sources)
    scope = QueryScope(sources=sources, start=body.start, end=body.end)
    detail: dict[str, object] = {
        "sql": body.sql[:4000],
        "params": body.params,
        "sources_requested": body.sources,
        "sources_in_scope": "all" if sources is None else sources,
        **(extra or {}),
    }
    ids = await _identities(request, body.sql, scope, user)
    sql, values = _placeholders(body.sql, body.params, body.start, body.end, ids)
    text = _simple_text(body)

    def read() -> QueryResult:
        if text is not None:  # one search, one audit row, however many reads
            return newest_first(engine, text, scope, name=action)
        return engine.run(sql, scope, values or None, name=action, large=True)

    try:
        result = await run_in_threadpool(read)
    except AppError as exc:
        detail["error"] = type(exc).__name__
        await run_in_threadpool(
            auth.audit.write, action, "failure", user.user_id, client_ip(request), detail
        )
        raise
    if max_rows is not None and len(result.rows) > max_rows:
        result.rows = result.rows[:max_rows]
        result.truncated = True
    detail |= {
        "rows": len(result.rows),
        "elapsed_ms": result.elapsed_ms,
        "sources_in_scope": result.sources,  # sources actually read
    }
    if not quiet:  # one that goes on, after its own row (the Live page's list); never a failure
        await run_in_threadpool(
            auth.audit.write, action, "success", user.user_id, client_ip(request), detail
        )
    return result


@router.post("/query")
async def run_query(body: QueryRequest, request: Request, user: SqlUser) -> QueryResponse:
    result = await _run_audited(body, request, user, "query.run")
    return QueryResponse(
        columns=result.columns,
        rows=result.rows,
        row_count=len(result.rows),
        truncated=result.truncated,
        elapsed_ms=result.elapsed_ms,
        executed_sql=result.executed_sql,
        sources=result.sources,
        geo=await run_in_threadpool(_geo, request, result.rows),
        intel=await run_in_threadpool(_intel, request, result.rows),
    )


@router.post("/query/export")
async def export_query(body: QueryRequest, request: Request, user: SqlUser) -> Response:
    """The same query as /query, returned as CSV and audited as an export (T18)."""
    result = await _run_audited(body, request, user, "query.export")
    return Response(
        content=to_csv(result.columns, result.rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="search-results.csv"'},
    )


class CompileRequest(BaseModel):
    text: str = Field(max_length=MAX_TEXT)
    top: str | None = Field(default=None, min_length=1, max_length=128)


class CompileResponse(BaseModel):
    sql: str
    params: dict[str, Any]
    notes: list[str]
    columns: list[str]  # schema columns the search filters on


@router.post("/search/compile")
async def compile_simple(body: CompileRequest, _: CurrentUser) -> CompileResponse:
    """Simple search text to SQL and parameters (ADR-0009). Reads no data; the query that
    follows goes through /query, its guard, and its audit like any other."""
    out = compile_search(body.text, body.top)
    return CompileResponse(sql=out.sql, params=out.params, notes=out.notes, columns=out.columns)


# --- facets (ADR-0016 row 2) ------------------------------------------------------------

FACET_COLUMNS = (
    "source_id",
    "device_hostname",
    "actor_user_name",
    "src_endpoint_ip",
    "dst_endpoint_hostname",
    "dst_endpoint_ip",
    "severity_id",
    "status_id",
    "class_uid",
    "parse_status",
)
FACET_VALUES = 10
FACET_TIMEOUT_S = 10.0
# A Filters search counts the whole range for this long, then the newest days in what is
# left of the timeout (`search/facet_days.py`), so the panel shows counts, labeled.
FACET_WHOLE_S = 7.0
_TRAILING = re.compile(r"[\s;]+$")


# Event class names by the value as counted (text), from the app's one list.
_CLASS_LABELS = {str(uid): name for uid, name in CLASS_NAMES.items()}


class FacetRequest(BaseModel):
    # Either a Simple search (`text`, compiled here over every column) or the SQL on
    # screen (`sql`, with the result's `columns`; only fixed facet columns among them).
    text: str | None = Field(default=None, max_length=MAX_TEXT)
    sql: str | None = Field(default=None, min_length=1, max_length=20_000)
    params: dict[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,30}$")], Scalar] = (
        Field(default_factory=dict, max_length=100)
    )
    columns: list[str] = Field(default_factory=list, max_length=200)
    start: UtcDateTime | None = None
    end: UtcDateTime | None = None
    sources: list[str] | None = Field(default=None, max_length=200)


class FacetValue(BaseModel):
    value: str | None
    count: int
    # The value in words where the app names it (an event class), the one list of names.
    label: str | None = None


class Facet(BaseModel):
    field: str
    values: list[FacetValue]


class FacetResponse(BaseModel):
    facets: list[Facet]
    elapsed_ms: int
    # Set when counting the whole range took too long: the counts are from the newest
    # `sampled_days` days with matches only (0: none was reached in time), `sampled_items`
    # matches in all; `sampled_skipped`: some newer day in range held no match. The panel
    # says so.
    sampled_days: int | None = None
    sampled_items: int | None = None
    sampled_skipped: bool = False


INTEL_FACET = (
    "(SELECT 'intel' AS facet, t.threat AS value, count(*) AS n FROM q JOIN threat_intel t"
    " ON (t.type = 'ip' AND t.indicator IN (q.src_endpoint_ip, q.dst_endpoint_ip))"
    " OR (t.type = 'domain' AND t.indicator IN"
    " (lower(q.dst_endpoint_hostname), lower(q.src_endpoint_hostname)))"
    " GROUP BY 2 ORDER BY 3 DESC, 2 LIMIT {n})"
)


# The columns the threat intel facet joins on.
INTEL_COLUMNS = ("src_endpoint_ip", "dst_endpoint_ip", "dst_endpoint_hostname",
                 "src_endpoint_hostname")  # fmt: skip


def _needed(wanted: list[str], intel: bool) -> str:
    cols = list(dict.fromkeys([*wanted, *(INTEL_COLUMNS if intel else ())]))
    return ", ".join(f'"{c}"' for c in cols)


def _facets(base: str, wanted: list[str], intel: bool) -> str:
    """The top FACET_VALUES values of each column in `wanted` over the rows of `base`, in
    one grouped pass (GROUPING SETS): the same counts, order, and ties as one GROUP BY per
    column (most first, then by value, no value last). `base` selects only the columns the
    facets need, so nothing else is read, copied, or sorted (owner priority 2026-11-14: the
    old statement copied every column of every row in the window, sorted them by time, and
    grouped that ten times, and timed out on 30 days)."""
    which = " ".join(f"WHEN grouping(\"{c}\") = 0 THEN '{c}'" for c in wanted)
    value = " ".join(f'WHEN grouping("{c}") = 0 THEN CAST("{c}" AS VARCHAR)' for c in wanted)
    sets = ", ".join(f'("{c}")' for c in wanted)
    grouped = (
        f"SELECT CASE {which} END AS facet, CASE {value} END AS value, count(*) AS n\n"
        f"FROM q GROUP BY GROUPING SETS ({sets})"
    )
    top = (
        f"(SELECT facet, value, n FROM ({grouped}) g\nQUALIFY row_number() OVER"  # noqa: S608  # fixed text and FACET_COLUMNS names
        f" (PARTITION BY facet ORDER BY n DESC, value NULLS LAST) <= {FACET_VALUES})"
    )
    branches = [top] + ([INTEL_FACET.format(n=FACET_VALUES)] if intel else [])
    return (
        f"WITH q AS (\n{base}\n)\nSELECT facet, value, n FROM (\n"
        + "\nUNION ALL\n".join(branches)
        # The answer's own order, not only the ranking inside each field: the handler and
        # the panel keep the values as they come.
        + "\n) f ORDER BY facet, n DESC, value NULLS LAST"
    )


def facet_sql(sql: str, columns: list[str], intel: bool = False) -> str:
    """Top values per facet column over the caller's query (the SQL on screen), in one
    statement. The query itself is the caller's, kept as written (its order and limit
    decide its rows), and still goes through the guard as part of this one; the rest is
    fixed text and column names from FACET_COLUMNS."""
    wanted = [c for c in FACET_COLUMNS if c in set(columns)]
    inner = _TRAILING.sub("", sql)
    # The caller's own query, guarded with the rest; the column names are fixed ones.
    base = f"SELECT {_needed(wanted, intel)} FROM (\n{inner}\n) AS _search"  # noqa: S608
    return _facets(base, wanted, intel)


def text_facet_sql(text: str, intel: bool = False) -> tuple[str, dict[str, Any]]:
    """Facets for a Simple search: the search compiled over the facet columns only and in
    no order (counting needs neither the other columns nor the newest-first order)."""
    wanted = list(FACET_COLUMNS)
    compiled = compile_search(text, select=_needed(wanted, intel), ordered=False)
    return _facets(compiled.sql, wanted, intel), compiled.params


@router.post("/search/facets")
async def search_facets(body: FacetRequest, request: Request, user: SqlUser) -> FacetResponse:
    """Counts of the top values of a few fixed fields for the search on screen, over the
    whole result (not just the page). Same scope, guard, and audit as /query."""
    engine: QueryEngine = request.app.state.engine
    auth: AuthService = request.app.state.auth
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    sources = scope_sources(allowed, body.sources)
    scope = QueryScope(sources=sources, start=body.start, end=body.end)
    with_intel = body.text is not None and request.app.state.feeds.intel_file.is_file()
    if body.text is not None:
        compiled = compile_search(body.text, select="*")
        query, params = compiled.sql, compiled.params
        wanted = list(FACET_COLUMNS)
    elif body.sql is not None:
        ids = await _identities(request, body.sql, scope, user)
        query, params = _placeholders(body.sql, body.params, body.start, body.end, ids)
        wanted = [c for c in FACET_COLUMNS if c in set(body.columns)]
    else:
        raise SearchInvalidError("Send the search text or the SQL")
    if not wanted:
        return FacetResponse(facets=[], elapsed_ms=0)
    detail: dict[str, object] = {
        "sql": query[:4000],
        "params": params,
        "facets": wanted,
        "sources_in_scope": "all" if sources is None else sources,
    }
    if body.text is not None:
        sql, params = text_facet_sql(body.text, intel=with_intel)
    else:
        sql = facet_sql(query, wanted, intel=with_intel)

    def count() -> tuple[QueryResult | None, Newest | None]:
        if body.text is None:  # the SQL on screen: its own order and limit pick its rows
            return engine.run(sql, scope, params or None, timeout_s=FACET_TIMEOUT_S), None
        deadline = time.monotonic() + FACET_TIMEOUT_S
        try:
            return engine.run(sql, scope, params or None, timeout_s=FACET_WHOLE_S), None
        except QueryTimeoutError:
            assert body.text is not None
            newest = newest_with_matches(engine, body.text, sql, scope, params or None, deadline)
            if newest is None:
                raise
            return newest.result, (None if newest.whole else newest)

    try:
        result, sampled = await run_in_threadpool(count)
    except AppError as exc:
        detail["error"] = type(exc).__name__
        await run_in_threadpool(
            auth.audit.write, "query.facets", "failure", user.user_id, client_ip(request), detail
        )
        raise
    detail["sources_in_scope"] = result.sources if result else engine.sources_in(scope)
    if sampled is not None:
        detail["sampled_days"] = sampled.days
    await run_in_threadpool(
        auth.audit.write, "query.facets", "success", user.user_id, client_ip(request), detail
    )
    # Threat intel first: when a search touches a list, that is the field people look at.
    grouped: dict[str, list[FacetValue]] = {"intel": []} if with_intel else {}
    grouped |= {c: [] for c in wanted}
    for facet, value, n in result.rows if result else []:
        named = _CLASS_LABELS.get(value) if facet == "class_uid" and value else None
        grouped[str(facet)].append(FacetValue(value=value, count=int(n), label=named))
    return FacetResponse(
        facets=[Facet(field=c, values=v) for c, v in grouped.items() if v],
        elapsed_ms=result.elapsed_ms if result else 0,
        sampled_days=sampled.days if sampled else None,
        sampled_items=sampled.items if sampled else None,
        sampled_skipped=bool(sampled and sampled.skipped),
    )


class RefineRequest(BaseModel):
    sql: str = Field(min_length=1, max_length=20_000)
    field: str = Field(max_length=64)
    value: str | None = Field(default=None, max_length=4096)
    exclude: bool = False


class RefineResponse(BaseModel):
    sql: str


@router.post("/query/refine")
async def query_refine(body: RefineRequest, _: CurrentUser) -> RefineResponse:
    """The SQL on screen with one facet filter added (ADR-0016 row 2). Reads no data; the
    caller runs the result like any query, through the guard and the audit log."""
    sql = await run_in_threadpool(
        refine_sql, body.sql, body.field, body.value, body.exclude, FACET_COLUMNS
    )
    return RefineResponse(sql=sql)


class PresetOut(BaseModel):
    id: str
    name: str
    description: str
    text: str


@router.get("/search/presets")
async def search_presets(_: CurrentUser) -> list[PresetOut]:
    """Suspicious presets (ADR-0016 row 3): Simple search text to put in the bar."""
    return [PresetOut(**p.model_dump()) for p in presets()]
