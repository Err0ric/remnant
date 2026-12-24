"""/api/sources: quiet alerts, vendor alert messages, and the deliveries of both.
Router only."""

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.alerts.dispatch import AlertDispatcher
from app.alerts.external_cap import MAX_TARGETS, ExternalAlertSettings, Level, Notify, Pause
from app.alerts.quiet import MAX_QUIET_S, MIN_QUIET_S, QuietWatch, Watch
from app.api.access import AdminUser, client_ip
from app.api.schedules import DeliveryOut, deliveries_out
from app.api.source_store import _store
from app.core.errors import NotFoundError

router = APIRouter(tags=["sources"])


class QuietOut(BaseModel):
    """Quiet-source alert state (ADR-0014). Targets are on the admin-only watch list."""

    quiet_after_s: int
    state: Literal["ok", "quiet"]
    quiet_since: str | None
    last_seen: str | None


class AlertPauseOut(BaseModel):
    """A vendor alert source over its hourly cap (D231): alerts below High are held."""

    paused_since: str
    held: dict[str, int]


# --- quiet-source alerts (ADR-0014) --------------------------------------------------------


def _quiet(request: Request) -> QuietWatch:
    quiet: QuietWatch = request.app.state.quiet
    return quiet


def _quiet_out(w: Watch | None) -> QuietOut | None:
    if w is None:
        return None
    return QuietOut(
        quiet_after_s=w.quiet_after_s,
        state="quiet" if w.state == "quiet" else "ok",
        quiet_since=w.quiet_since,
        last_seen=w.last_seen,
    )


class WatchOut(QuietOut):
    source_id: str
    target_ids: list[str]
    updated_at: str
    updated_by: str | None


class WatchIn(BaseModel):
    # null turns the alert off for this source.
    quiet_after_s: int | None = Field(ge=MIN_QUIET_S, le=MAX_QUIET_S)
    target_ids: list[str] = Field(default_factory=list, max_length=MAX_TARGETS)


def _watch_out(w: Watch) -> WatchOut:
    base = _quiet_out(w)
    assert base is not None
    return WatchOut(
        **base.model_dump(),
        source_id=w.source_id,
        target_ids=w.target_ids,
        updated_at=w.updated_at,
        updated_by=w.updated_by,
    )


@router.get("/sources/watches")
async def list_watches(request: Request, _: AdminUser) -> list[WatchOut]:
    """Every source's quiet alert setting, with its targets."""
    return [_watch_out(w) for w in await run_in_threadpool(_quiet(request).all)]


@router.put("/sources/{source_id}/watch")
async def set_watch(
    source_id: str, body: WatchIn, request: Request, user: AdminUser
) -> WatchOut | None:
    """Alert when this source receives nothing for `quiet_after_s`; null turns it off.
    Audited as source.quiet_alert_change with the old and new setting."""
    w = await run_in_threadpool(
        _quiet(request).set,
        source_id,
        body.quiet_after_s,
        body.target_ids,
        user,
        client_ip(request),
    )
    return _watch_out(w) if w else None


# --- vendor alert messages (ADR-0049 0b, D231) ---------------------------------------------


def _vendor(request: Request) -> ExternalAlertSettings:
    settings: ExternalAlertSettings = request.app.state.external_alert_settings
    return settings


def _pause_out(p: Pause | None) -> AlertPauseOut | None:
    return None if p is None else AlertPauseOut(paused_since=p.paused_since, held=p.held)


class AlertNotifyIO(BaseModel):
    """Send this source's new vendor alerts to alert targets (off by default)."""

    notify: bool = False
    target_ids: list[str] = Field(default_factory=list, max_length=MAX_TARGETS)
    min_severity: Level = "high"


def _notify_out(n: Notify) -> AlertNotifyIO:
    return AlertNotifyIO(
        notify=n.notify,
        target_ids=n.target_ids,
        min_severity=n.min_severity,
    )


@router.get("/sources/{source_id}/alert-notify")
async def get_alert_notify(source_id: str, request: Request, _: AdminUser) -> AlertNotifyIO:
    """Who hears about this source's vendor alerts. The cap's pause notice goes to the
    same targets, whether or not notify is on."""
    if source_id not in await run_in_threadpool(_store(request).ids):
        raise NotFoundError("No such source")
    return _notify_out(await run_in_threadpool(_vendor(request).get, source_id))


@router.put("/sources/{source_id}/alert-notify")
async def set_alert_notify(
    source_id: str, body: AlertNotifyIO, request: Request, user: AdminUser
) -> AlertNotifyIO:
    """Audited as source.vendor_alert_change with the old and new setting."""
    n = await run_in_threadpool(
        _vendor(request).set,
        source_id,
        body.notify,
        body.target_ids,
        body.min_severity,
        user,
        client_ip(request),
    )
    return _notify_out(n)


@router.get("/sources/{source_id}/deliveries")
async def watch_deliveries(source_id: str, request: Request, _: AdminUser) -> list[DeliveryOut]:
    """Quiet and resumed alerts sent for this source, newest first (no message content)."""
    dispatcher: AlertDispatcher = request.app.state.alert_dispatcher
    rows = await run_in_threadpool(lambda: dispatcher.deliveries(source_id=source_id, limit=50))
    return deliveries_out(rows)
