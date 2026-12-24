"""/api/sources: list, add, and remove file sources. Router only."""

import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field, SecretStr, model_validator
from starlette.concurrency import run_in_threadpool

from app.alerts.quiet import default_quiet_s
from app.api.access import AdminUser, CurrentUser, audit, client_ip
from app.api.source_alerts import (
    AlertPauseOut,
    QuietOut,
    _pause_out,
    _quiet,
    _quiet_out,
    _vendor,
)
from app.api.source_connectors import ApiCredentials, _check_token
from app.api.source_reparse import ReparseLastOut, _last_out, _latest_jobs, _reparse_offers
from app.api.source_store import _store
from app.core.errors import NotFoundError, ParamInvalidError, RateLimitedError
from app.core.ids import AUTO_PARSER
from app.engine.views import permitted_sources
from app.ingest.connectors.registry import API_KINDS
from app.ingest.discovery import DiscoveryReport, discover
from app.ingest.listener import ListenerStatus, SyslogListeners
from app.ingest.skew import skew_text
from app.ingest.sources import (
    CLAUDE_QUIET_OK_DAYS,
    QuietOkDays,
    SourceConfig,
    built_in,
    quiet_expected,
    spool_dir,
)
from app.ingest.status import SourceStatus, source_state
from app.ingest.watcher import IngestService
from app.meta.db import MetaDB
from app.templates.drafts import DraftStore
from app.templates.registry import TemplateRegistry
from app.templates.validator import AUTHENTICATION

router = APIRouter(tags=["sources"])
# Routes registered after the sender and connector routers, where they were before the
# split: a 405 names the methods of the first route whose path matches.
late_router = APIRouter(tags=["sources"])
_discovery_running = threading.Lock()  # one folder scan at a time per server


class SenderOut(BaseModel):
    address: str
    count: int
    last_seen: datetime | None
    allowed: bool


class ListenerOut(BaseModel):
    """A syslog listener source's socket (ADR-0021). Senders are for administrators."""

    protocol: str
    port: int
    listening: bool
    received: int
    dropped_not_allowed: int
    dropped_full: int
    connections: int
    last_message_at: datetime | None
    senders: list[SenderOut] = []


class SharedFileOut(BaseModel):
    """A file this source lists that another source reads (one reader per file)."""

    file: str
    reader: str
    # Both sources are equally specific (the older one reads it): no advice to remove.
    tie: bool = False


class StatusOut(BaseModel):
    state: Literal["waiting", "reading", "error", "disabled"]
    files: int
    last_pass_at: datetime | None
    last_event_at: datetime | None
    events_since_start: int
    error: str | None
    records_skipped: int
    files_waiting: int
    behind_s: float | None = None  # Loki and API sources: how far reading is behind now
    warnings: list[str] = []  # API sources: feeds that failed while others worked
    retry_at: datetime | None = None  # API sources: next try after errors
    listener: ListenerOut | None = None  # syslog listener sources
    # Event times steadily this many hours off (positive: early): check the time zone.
    time_offset_h: float | None = None
    time_offset_text: str | None = None
    # Files another source reads (SPEC 3.5), and that source when it reads every file.
    shared: list[SharedFileOut] = []
    read_by: str | None = None


class SourceOut(SourceConfig):
    status: StatusOut
    quiet: QuietOut | None = None
    # Server-set: the source's template sends vendor alerts (ADR-0049), and its cap pause.
    emits_alerts: bool = False
    alert_pause: AlertPauseOut | None = None
    # Server-set: its events can be sign-ins (OCSF Authentication), the ones Attacks and
    # access counts; True unless its template rules them out (a DNS log: False).
    sign_ins: bool = True
    # Server-set, never accepted on input: a built-in source, and one with events only when
    # someone uses or probes the server, so its quiet is expected (handoff items 4 and 9).
    built_in: bool = False
    quiet_expected: bool = False
    # Server-set, administrators only: events stored while the template was missing wait
    # for a reparse and the template loads now (ADR-0050 row 7). From the fallback table,
    # without reading the lake; the exact count is GET /sources/{id}/reparse.
    reparse_pending: bool = False
    # Server-set, administrators only: the source's latest reparse job, from reparse_jobs
    # only, so the rule re-run over its range stays reachable once the fallback row is gone.
    reparse_last: ReparseLastOut | None = None

    @model_validator(mode="after")
    def _kind_fields(self) -> "SourceOut":
        # Output only: Loki settings are withheld from non-admins, so the input rule that
        # a Loki source carries them does not apply here.
        return self


class SourceSettings(BaseModel):
    allowed_roots: list[str]


def _status_out(source: SourceConfig, st: SourceStatus | None) -> StatusOut:
    state = source_state(source.enabled, st)
    st = st or SourceStatus()
    return StatusOut(
        state=state,
        files=st.files,
        last_pass_at=st.last_pass_at,
        last_event_at=st.last_event_at,
        events_since_start=st.events_since_start,
        error=st.error,
        records_skipped=st.records_skipped,
        files_waiting=st.files_waiting,
        behind_s=st.behind_s,
        warnings=list(st.warnings),
        retry_at=st.retry_at,
        time_offset_h=st.time_offset_h,
        time_offset_text=skew_text(st.time_offset_h) if st.time_offset_h else None,
        shared=[SharedFileOut(file=f, reader=r, tie=t) for f, r, t in st.shared],
        read_by=st.read_by,
    )


def _listener_out(st: ListenerStatus) -> ListenerOut:
    senders = sorted(st.senders.items(), key=lambda kv: -kv[1].count)[:50]
    return ListenerOut(
        protocol=st.protocol,
        port=st.port,
        listening=st.listening,
        received=st.received,
        dropped_not_allowed=st.dropped_not_allowed,
        dropped_full=st.dropped_full,
        connections=st.connections,
        last_message_at=st.last_message_at,
        senders=[
            SenderOut(address=a, count=v.count, last_seen=v.last_seen, allowed=v.allowed)
            for a, v in senders
        ],
    )


@router.get("/sources")
async def list_sources(request: Request, user: CurrentUser) -> list[SourceOut]:
    sources = await run_in_threadpool(_store(request).list)
    meta: MetaDB = request.app.state.meta
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    admin = allowed is None
    if not admin:  # non-admins see only sources their groups grant
        sources = [s for s in sources if s.source_id in set(allowed or [])]
    ingest: IngestService = request.app.state.ingest
    statuses = ingest.status()
    watches = {w.source_id: w for w in await run_in_threadpool(_quiet(request).all)}
    pauses = await run_in_threadpool(_vendor(request).pauses)
    templates = request.app.state.templates.all()
    alerting = {t.id for t in templates if t.emits == "alerts"}
    no_sign_ins = {t.id for t in templates if not t.mapping.can_write(AUTHENTICATION)}
    listeners: SyslogListeners = request.app.state.listeners
    sockets = listeners.status()
    offers = await run_in_threadpool(_reparse_offers, request) if admin else {}
    jobs, failed, ready = (
        await run_in_threadpool(_latest_jobs, request, sources) if admin else ({}, {}, set())
    )
    out = [
        SourceOut(
            **s.model_dump(),
            status=_status_out(s, statuses.get(s.source_id)),
            quiet=_quiet_out(watches.get(s.source_id)),
            emits_alerts=s.template_id in alerting,
            sign_ins=s.template_id not in no_sign_ins,
            alert_pause=_pause_out(pauses.get(s.source_id)),
            built_in=built_in(s),
            quiet_expected=quiet_expected(s),
            reparse_pending=s.template_id is not None and offers.get(s.source_id) == s.template_id,
            reparse_last=_last_out(jobs.get(s.source_id), failed, ready),
        )
        for s in sources
    ]
    for item in out:
        sock = sockets.get(item.source_id) if item.kind == "syslog" else None
        if sock is not None:
            item.status.listener = _listener_out(sock)
    if not admin:
        # The server's folder layout is for administrators only.
        for item in out:
            item.path = ""
            item.loki = None  # the Loki address and query are for administrators too
            item.m365 = item.anthropic = None  # tenant and app ids likewise
            item.proxmox = None  # the hypervisor's address and token id likewise
            item.status.warnings = []
            if item.status.listener is not None:
                item.status.listener.senders = []  # addresses on the network: admins only
            if item.status.error:
                item.status.error = (
                    "This source cannot be read right now. An administrator can see why."
                )
    return out


@router.get("/sources/settings")
async def source_settings(request: Request, _: AdminUser) -> SourceSettings:
    # Folder layout of the server is for administrators only.
    return SourceSettings(allowed_roots=[str(p) for p in _store(request).allowed_roots])


class SourceCreate(SourceConfig):
    # A Loki password or token (ADR-0011): stored encrypted, never returned or logged.
    loki_secret: SecretStr | None = Field(default=None, max_length=4096)
    credentials: ApiCredentials | None = None  # m365 and anthropic sources
    # OTLP sources: who sends (owner 2026-11-02). Claude Code telemetry and the hooks plugin
    # send only while people use Claude Code, so their source-level quiet alert starts off;
    # collectors and endpoint agents send all the time, so theirs starts on.
    sender: Literal["claude", "collector"] | None = None


class SourceCreated(SourceConfig):
    # OTLP sources: the ingest token, shown this once (ADR-0015 row 3).
    otlp_token: str | None = None


CLAUDE_TEMPLATES = ("claude_hooks", "claude_code_otel")


def claude_source(source: SourceConfig, sender: str | None) -> bool:
    """Claude Code telemetry or the hooks plugin: they send only while people use it."""
    return source.kind == "otlp" and (sender == "claude" or source.template_id in CLAUDE_TEMPLATES)


def quiet_off_by_default(source: SourceConfig, sender: str | None) -> bool:
    """Claude Code telemetry and hooks sources, browser extension sources, and the Proxmox
    inventory start with no source-level quiet alert."""
    if source.kind == "proxmox":
        return True  # writes only on a change, plus one heartbeat a day (ADR-0045 A3b)
    if source.kind == "browser":
        return True  # sends only while people use AI websites (ADR-0056)
    return claude_source(source, sender)


@router.post("/sources", status_code=status.HTTP_201_CREATED)
async def add_source(body: SourceCreate, request: Request, user: AdminUser) -> SourceCreated:
    store = _store(request)
    config = SourceConfig(**body.model_dump(exclude={"loki_secret", "credentials", "sender"}))
    if "quiet_ok_days" not in body.model_fields_set and claude_source(config, body.sender):
        config.quiet_ok_days = CLAUDE_QUIET_OK_DAYS  # quiet is normal for a week (D260)
    secret = body.loki_secret.get_secret_value() if body.loki_secret else None
    if config.kind in API_KINDS:
        secret = (body.credentials or ApiCredentials()).secret_for(config)
        await _check_token(request, config, secret)
    if config.template_id in (None, AUTO_PARSER):
        created = await run_in_threadpool(store.add, config, secret)
    else:
        # Checked and added under the template lock, so the template cannot be deleted in
        # between (a source must never fall back to a parser silently).
        drafts: DraftStore = request.app.state.drafts
        tid = config.template_id
        created = await run_in_threadpool(
            drafts.with_template, tid, lambda: store.add(config, secret)
        )
    token = None
    if created.kind == "otlp":
        token = await run_in_threadpool(store.issue_otlp_token, created.source_id)
    await audit(
        request, user, "source.create", {**config.model_dump(), "has_secret": secret is not None}
    )
    # Alert if quiet starts on, with no targets: a gap becomes an alert item, and messages
    # go out once an admin adds targets (ADR-0037). Audited as source.quiet_alert_change.
    # Not for Claude Code sources: no records overnight is normal (D166); Health watches
    # each device's queue instead.
    if not quiet_off_by_default(created, body.sender):
        await run_in_threadpool(
            _quiet(request).set,
            created.source_id,
            default_quiet_s(created.kind or "file"),
            [],
            user,
            client_ip(request),
        )
    return SourceCreated(**created.model_dump(), otlp_token=token)


class DiscoverIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


def _discover_locked(path: str, roots: list[Path], registry: TemplateRegistry) -> DiscoveryReport:
    # Held by the worker thread itself, so a cancelled request cannot release it while
    # the scan is still running.
    if not _discovery_running.acquire(blocking=False):
        raise RateLimitedError("A folder scan is already running", retry_after_s=5)
    try:
        return discover(path, roots, registry.all(), registry.tables)
    finally:
        _discovery_running.release()


@late_router.post("/sources/discover")
async def discover_sources(body: DiscoverIn, request: Request, user: AdminUser) -> DiscoveryReport:
    """Suggest sources for a folder. Reads files only: creates and grants nothing."""
    registry: TemplateRegistry = request.app.state.templates
    detail: dict[str, object] = {"path": body.path[:500]}
    try:
        report = await run_in_threadpool(
            _discover_locked, body.path, _store(request).allowed_roots, registry
        )
    except Exception as exc:
        outcome: Literal["denied", "failure"] = (
            "denied" if isinstance(exc, RateLimitedError) else "failure"
        )
        await audit(request, user, "source.discover", detail, outcome)
        raise
    detail.update(root=report.root, candidates=len(report.candidates))
    await audit(request, user, "source.discover", detail)
    return report


@late_router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_source(source_id: str, request: Request, user: AdminUser) -> Response:
    store = _store(request)
    if not await run_in_threadpool(store.delete, source_id):
        raise NotFoundError(f"No source named {source_id}")
    if store.spool_root is not None:  # records not yet read go with the source
        await run_in_threadpool(
            shutil.rmtree, spool_dir(store.spool_root, source_id), ignore_errors=True
        )
    await audit(request, user, "source.delete", {"source_id": source_id})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class SourcePatch(BaseModel):
    # Either or both. template_id null is the generic parser, `auto` the Automatic one.
    classification: Literal["local_only", "cloud_allowed"] | None = None
    template_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,63}$")
    # OTLP sources: keep prompt and tool content (ADR-0015 row 4).
    otlp_keep_content: bool | None = None
    # Loki sources: which stream labels stand in for the syslog header (docs/ingest/loki.md).
    loki_label_map: (
        dict[Literal["hostname", "app_name", "procid", "severity", "facility"], list[str]] | None
    ) = None
    # The zone for times that carry none (RFC 3164 headers, Palo Alto Generated Time).
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    # Days to keep; the nightly retention job applies it (install finding F44).
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    # Push sources: "Quiet is normal for up to N days" (D260); null turns it off.
    quiet_ok_days: QuietOkDays | None = None
    # API and Loki settings that do not depend on the stored credential (F44): feeds,
    # first-run history, the Loki query. Only the keys given change.
    connector: dict[str, Any] | None = Field(default=None, max_length=5)

    @model_validator(mode="after")
    def _something(self) -> "SourcePatch":
        if not self.model_fields_set:
            raise ValueError("Nothing to change")
        # Null means something for two fields only (the generic parser; quiet days off).
        for name in sorted(self.model_fields_set - {"template_id", "quiet_ok_days"}):
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be empty")
        return self


@late_router.patch("/sources/{source_id}")
async def update_source(
    source_id: str, body: SourcePatch, request: Request, user: AdminUser
) -> SourceConfig:
    """Change a source's classification (SPEC 6.2) or parser (ADR-0012). Only new events
    take either: events already stored keep their label, so relabelling never releases
    older data (T8), and keep the parser they were read with."""
    store = _store(request)
    source: SourceConfig | None = None
    if "template_id" in body.model_fields_set:
        tid = body.template_id

        def change() -> tuple[str | None, SourceConfig]:
            return store.set_parser(source_id, tid)

        if tid in (None, AUTO_PARSER):
            before_tid, source = await run_in_threadpool(change)
        else:
            # Under the template lock, as when adding a source: the template cannot be
            # deleted between the check and the change.
            drafts: DraftStore = request.app.state.drafts
            before_tid, source = await run_in_threadpool(drafts.with_template, tid, change)
        await audit(
            request,
            user,
            "source.parser_change",
            {"source_id": source_id, "from": before_tid, "to": tid},
        )
    if body.classification is not None:
        before, source = await run_in_threadpool(
            store.set_classification, source_id, body.classification
        )
        await audit(
            request,
            user,
            "source.classify",
            {"source_id": source_id, "from": before, "to": body.classification},
        )
    if body.otlp_keep_content is not None:
        keep = body.otlp_keep_content
        before_keep, source = await run_in_threadpool(store.set_keep_content, source_id, keep)
        await audit(
            request,
            user,
            "source.otlp_content",
            {"source_id": source_id, "from": before_keep, "to": keep},
        )
    if body.loki_label_map is not None:
        new_map = {str(k): v for k, v in body.loki_label_map.items()}
        before_map, source = await run_in_threadpool(store.set_loki_label_map, source_id, new_map)
        await audit(
            request,
            user,
            "source.loki_label_map",
            {"source_id": source_id, "from": before_map, "to": new_map},
        )
    if body.timezone is not None:
        try:
            before_tz, source = await run_in_threadpool(
                store.set_timezone, source_id, body.timezone
            )
        except ValueError as exc:
            raise ParamInvalidError(f"Unknown time zone {body.timezone!r}") from exc
        request.app.state.ingest.skew.forget(source_id)
        await audit(
            request,
            user,
            "source.timezone",
            {"source_id": source_id, "from": before_tz, "to": body.timezone},
        )
    if body.retention_days is not None:
        days = body.retention_days
        before_days, source = await run_in_threadpool(store.set_retention, source_id, days)
        await audit(
            request,
            user,
            "source.retention_change",
            {"source_id": source_id, "from": before_days, "to": days},
        )
    if "quiet_ok_days" in body.model_fields_set:
        quiet_days = body.quiet_ok_days
        before_qd, source = await run_in_threadpool(store.set_quiet_ok_days, source_id, quiet_days)
        request.app.state.overview.forget()  # the source's condition changes now, not in 5 min
        await audit(
            request,
            user,
            "source.quiet_ok_change",
            {"source_id": source_id, "from": before_qd, "to": quiet_days},
        )
        # The quiet watch's next check (every 30 s) applies the change: taking the mark off
        # judges a held alert by its own threshold then (D262). Nothing waits on the lake here.
    if body.connector is not None:
        changes = body.connector
        old, new, source = await run_in_threadpool(store.set_connector_settings, source_id, changes)
        await audit(
            request,
            user,
            "source.settings_change",
            {"source_id": source_id, "from": old, "to": new},
        )
    assert source is not None  # the validator requires at least one change
    return source
