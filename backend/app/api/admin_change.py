"""One admin change in plain English (ADR-0053, D282). Router only."""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from app.api.access import CurrentUser, client_ip
from app.auth.service import AuthService
from app.core.errors import ParamInvalidError
from app.core.times import UtcDateTime
from app.engine.views import permitted_sources
from app.search.admin_change_view import MAX_IDS, View, admin_change_view

router = APIRouter(tags=["search"])


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SegmentOut(_Out):
    text: str
    value: bool  # from the record (log data): rendered as a text node, apart
    time: bool  # an ISO UTC time, shown in the app's format


class ChangeOut(_Out):
    change: str  # added, removed, changed, set (earlier value not in the logs), cleared
    setting: str
    name: str
    old: str | None
    new: str | None


class HistoryOut(_Out):
    complete: bool
    read: int
    cut: bool
    first: str
    since: str
    note: list[SegmentOut]


class WarningOut(_Out):
    code: str
    text: str
    reason: str
    attack: list[str]
    action: str | None = None  # "identities": the organization domains are not set


class SettingOut(BaseModel):
    name: str
    setting: str
    value: str


class ParameterOut(BaseModel):
    name: str
    value: str


class AdminChangeOut(_Out):
    event_id: str
    kind: str
    family: str | None
    cmdlet: str
    actor: str | None
    at: str
    object: str | None
    sentence: list[SegmentOut]
    purpose: list[SegmentOut] | None
    changes: list[ChangeOut]
    history: HistoryOut | None  # None for a family that is not folded, or an unknown cmdlet
    settings: list[SettingOut]
    warnings: list[WarningOut]
    parameters: list[ParameterOut]


def _out(view: View) -> AdminChangeOut:
    return AdminChangeOut.model_validate(
        {
            **{f: getattr(view, f) for f in AdminChangeOut.model_fields},
            "settings": [SettingOut(name=n, setting=s, value=x) for n, s, x in view.settings],
            "parameters": [ParameterOut(name=n, value=x) for n, x in view.parameters],
        },
        from_attributes=True,
    )


@router.get("/events/{event_id}/admin-change")
async def event_admin_change(
    event_id: str,
    request: Request,
    user: CurrentUser,
    at: UtcDateTime,
    ids: Annotated[list[str] | None, Query()] = None,
) -> AdminChangeOut:
    """An admin change event (D281's rule) in words: who changed what and when, what
    changed against the object's earlier records (400 days, the caller's own sources),
    what it does, and known weak patterns. `ids` are the records of one grouped change.
    404 when the event is not in the caller's sources or is not an admin change. Audited
    `search.admin_change` (the lookup's one query row)."""
    if ids and len(ids) > MAX_IDS:
        raise ParamInvalidError(f"At most {MAX_IDS} event ids")
    allowed = await run_in_threadpool(permitted_sources, request.app.state.meta, user)
    domains = (await run_in_threadpool(request.app.state.identities.load)).domains
    view = await run_in_threadpool(
        admin_change_view, request.app.state.engine, allowed, event_id[:64], at,
        [i[:64] for i in ids or []], domains,
    )  # fmt: skip
    auth: AuthService = request.app.state.auth
    read = view.history.read if view.history else 0
    await run_in_threadpool(
        auth.audit.write, "search.admin_change", "success", user.user_id, client_ip(request),
        {"event_id": view.event_id, "earlier": read},
    )  # fmt: skip
    return _out(view)
