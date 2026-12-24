"""AI Inventory API (ADR-0038 section 7): the list, its count, export, and exclusions.
Router only.
"""

from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.ai.inventory import COUNT_DAYS, Exclusions, inventory, not_approved, to_review
from app.ai.inventory import ItemType as InventoryType
from app.ai.inventory import export as inventory_export
from app.ai.people_view import audit_ai_view, can_view_people
from app.api.access import (
    AdminUser,
    AnalystUser,
    CurrentUser,
    MasksAiPeople,
    audit,
    client_ip,
)
from app.api.access import now as app_now
from app.api.ai import Status, _allowed, _audit, _catalog, _readable, _slots
from app.api.cache import PageCache, scope_key
from app.auth.users import User
from app.core.errors import NotFoundError
from app.meta.db import MetaDB

router = APIRouter(tags=["ai"])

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
    allowed = await _allowed(request, user)
    if ident is None:
        ident = await run_in_threadpool(request.app.state.identities.load)
    excluded = await run_in_threadpool(Exclusions(meta).all)
    telemetry, m365 = _readable(request, allowed)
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
        telemetry,
        m365,
        user.role,
    )


def _item_out(i: Any) -> InventoryItemOut:
    d = _slots(i)
    d["excluded"] = ExclusionOut(**_slots(i.excluded)) if i.excluded else None
    return InventoryItemOut(**d)


@router.get("/ai/inventory", dependencies=[MasksAiPeople])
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
    allowed = await _allowed(request, user)
    cache: PageCache = request.app.state.page_cache
    key = ("ai_inventory_count", scope_key(allowed), can_view_people(user))
    hit = cache.get(key)
    if hit is None:
        items, _ = await _inventory(request, user, COUNT_DAYS, reviewed_only=True)
        hit = (to_review(items), not_approved(items))
        cache.put(key, hit)
    review, refused = hit
    return InventoryCountOut(to_review=int(review), not_approved=int(refused))


@router.get("/ai/inventory/export", dependencies=[MasksAiPeople])
async def ai_inventory_export(
    request: Request,
    user: AnalystUser,
    format: Literal["csv", "json"] = "csv",  # the query parameter's name
    days: Annotated[int, Query(ge=1, le=90)] = 30,
    type: InventoryType | None = None,  # the query parameter's name
    excluded: bool = False,
    review: Annotated[Status | None, Query(alias="status")] = None,  # `status`: fastapi's here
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
    detail: dict[str, object] = {
        "format": format, "days": days, "type": type, "excluded": excluded,
        "status": review, "rows": len(rows), "sources_in_scope": sources,
    }  # fmt: skip
    await audit(request, user, "ai.inventory_export", detail)
    if can_view_people(user) and any(i.type in NAMED_TYPES and i.people for i in rows):
        # Agent names carry their owners and account names are emails for this caller: a
        # named export (ADR-0029 G3, G4).
        await audit(request, user, "ai.export_people", {**detail, "surface": "ai.inventory_export"})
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
    await audit(
        request,
        user,
        "ai.inventory_exclude",
        {"type": body.type, "key": body.key[:200], "reason": ex.reason},
    )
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
    await audit(request, user, "ai.inventory_include", {"type": type, "key": key[:200]})
    return Response(status_code=status.HTTP_204_NO_CONTENT)
