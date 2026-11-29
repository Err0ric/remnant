"""FastAPI app factory and server entrypoint.

Access policy (ADR-0001, D245): with no accounts every bind is setup-only and prints a
one-time setup link; otherwise sign-in is required.
"""

import asyncio
import re
import resource
import socket
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import HTMLResponse, Response
from starlette.types import Scope

from app.ai.alert_codes import backup_copy, store_without_names
from app.ai.browser_extension import ExtensionBuilder
from app.ai.catalog import Catalog
from app.ai.rollup import AiRollup
from app.ai.usage import Usage
from app.ai.watch import AiWatch
from app.ai.watch_summary import source_classes
from app.alerts.dispatch import AlertDispatcher
from app.alerts.external import ExternalAlerts
from app.alerts.external_cap import ExternalAlertSettings
from app.alerts.fallback import SourceFallbacks
from app.alerts.items import AlertItems
from app.alerts.net import Egress, configure_egress
from app.alerts.stops import DetectionStops
from app.alerts.supersede import RULES_REVISION, current_rules, why_superseded
from app.alerts.targets import TargetStore
from app.api.addresses import router as addresses_router
from app.api.admin_change import router as admin_change_router
from app.api.ai import router as ai_router
from app.api.alert_items import router as alert_items_router
from app.api.alerts import router as alerts_router
from app.api.app_rows import router as app_rows_router
from app.api.around import router as around_router
from app.api.ask import router as ask_router
from app.api.audit import router as audit_router
from app.api.auth import router as auth_router
from app.api.browser import BrowserMount
from app.api.browser_extension import public_router as browser_extension_public
from app.api.browser_extension import router as browser_extension_router
from app.api.cache import REFRESH_EVERY_S, PageCache, Refresher, clear_on_change, server_timing
from app.api.client_errors import router as client_errors_router
from app.api.dashboard_sections import router as dashboard_sections_router
from app.api.dashboards import router as dashboards_router
from app.api.enrichment import router as enrichment_router
from app.api.entities import router as entities_router
from app.api.explain import router as explain_router
from app.api.groups import router as groups_router
from app.api.handoff import router as handoff_router
from app.api.health_page import router as health_page_router
from app.api.identities import router as identities_router
from app.api.integrity import router as integrity_router
from app.api.inventory import router as inventory_router
from app.api.library import router as library_router
from app.api.live import router as live_router
from app.api.m365 import router as m365_router
from app.api.mcp import router as mcp_router
from app.api.meta import app_version
from app.api.meta import router as meta_router
from app.api.middleware import HostOriginMiddleware, SecurityMiddleware, TrustedProxyMiddleware
from app.api.otlp import router as otlp_router
from app.api.overview import router as overview_router
from app.api.pins import router as pins_router
from app.api.plugins import router as plugins_router
from app.api.providers import router as providers_router
from app.api.query import router as query_router
from app.api.refusals import router as refusals_router
from app.api.rules import router as rules_router
from app.api.schedules import router as schedules_router
from app.api.searches import router as searches_router
from app.api.sources import router as sources_router
from app.api.sso_settings import router as sso_settings_router
from app.api.templates import router as templates_router
from app.api.timeline import router as timeline_router
from app.api.tokens import router as tokens_router
from app.api.users import router as users_router
from app.auth.groups import GroupStore
from app.auth.oidc import HttpFactory, OidcClient
from app.auth.service import AuthService
from app.auth.setup import link_host
from app.auth.setup import notice as setup_notice
from app.auth.tls import ensure_self_signed, resolve_tls
from app.core import clock, pool_watch
from app.core.branding import PRODUCT_NAME
from app.core.client_errors import ClientErrors
from app.core.config import AppConfig, is_loopback_host, load_config
from app.core.errors import (
    AnswerShapeError,
    AuditorSqlOffError,
    AuthRequiredError,
    CallCancelledError,
    ClassificationBlockedError,
    CloudAckRequiredError,
    ConfigError,
    ConflictError,
    CsrfError,
    FirstUserAdminError,
    ForbiddenError,
    InteractiveRequiredError,
    LastAdminError,
    LinkInvalidError,
    LoginFailedError,
    ModelTimeoutError,
    NotFoundError,
    ParamInvalidError,
    PayloadTooLargeError,
    ProviderBusyError,
    ProviderConfigError,
    ProviderError,
    ProviderOutputLimitError,
    ProviderUnreachableError,
    QueryBlockedError,
    QueryBusyError,
    QueryFailedError,
    QueryMemoryError,
    QueryRejectedError,
    QueryTimeoutError,
    RateLimitedError,
    RuleRejectedError,
    SearchInvalidError,
    SetupClosedError,
    SetupInvalidError,
    SetupRequiredError,
    SourceRejectedError,
    SsoRefusedError,
    SsoRequiredError,
    TemplateInvalidError,
    UnsupportedMediaError,
    log_detail,
)
from app.core.job_status import JobStatus
from app.core.logging import configure_logging
from app.core.memory import budget_note, server_budget_mb
from app.core.net import parse_trusted
from app.core.speed import SpeedLog
from app.core.threads import WORKER_POOL, cap_allocator_arenas, query_threads, run_low
from app.detect.reparse_rules import ReparseRules
from app.detect.runner import RuleRunner
from app.detect.store import RuleStore
from app.engine import signin_classes
from app.engine.duckdb import (
    AUTH_ROLLUP_COLUMNS,
    QueryEngine,
    QueryScope,
    UnsafeSpillDirError,
    spill_dir,
)
from app.engine.lookups import Lookups
from app.engine.memory import MemoryLedger
from app.enrich import networks
from app.enrich.feeds import FeedStore
from app.enrich.geoip import GeoIP, place_documentation_ranges
from app.enrich.intel import ThreatIntel
from app.enrich.updater import FeedUpdater
from app.ingest.integrity import IntegrityLedger
from app.ingest.listener import SyslogListeners
from app.ingest.maintenance import LakeMaintenance
from app.ingest.otlp import Spool
from app.ingest.otlp_tokens import OtlpTokens
from app.ingest.quiet import QuietWatch
from app.ingest.reparse import ReparseJobs
from app.ingest.server_events import ServerEvents
from app.ingest.sources import SourceStore
from app.ingest.watcher import IngestService
from app.llm.agent import AskAgent
from app.llm.explain import Explainer
from app.llm.gate import LLMGate
from app.llm.parser_draft import ParserDrafter, file_owners
from app.llm.prompt_files import load_prompt
from app.llm.registry import ProviderStore
from app.llm.semantic import base_vocabulary
from app.mcp.server import McpServer
from app.mcp.settings import McpSettingsStore
from app.meta.audit import AuditReader
from app.meta.db import MetaDB
from app.meta.page_loads import PageLoadAudit
from app.meta.secrets import SecretBox
from app.ops.backup import BACKUPS_DIR
from app.ops.integrity import IntegrityService
from app.ops.scheduled_backup import BackupScheduler
from app.search import m365 as m365_facts
from app.search.ask_jobs import AskJobs
from app.search.ask_runs import AskRuns
from app.search.dashboard import unplaced
from app.search.dashboards import DashboardStore
from app.search.handoff import HandoffService
from app.search.health import HealthService
from app.search.identity import IdentityStore
from app.search.library import LIBRARY_DIR, Library, load_dir
from app.search.live import LiveRegistry
from app.search.m365 import source_ids as m365_source_ids
from app.search.m365_rollup import AuthRollup, M365Rollup
from app.search.overview import OverviewService
from app.search.pins import PinStore
from app.search.refusals import RefusalWatch
from app.search.rollup_status import RunLog
from app.search.saved import SavedSearchStore
from app.search.schedules import ScheduleService
from app.templates.changes import record as record_template_versions
from app.templates.drafts import DraftStore
from app.templates.registry import STARTER_DIR, TemplateRegistry

log = structlog.get_logger("app")

_ERROR_STATUS: dict[type[Exception], tuple[int, str]] = {
    QueryRejectedError: (400, "query_rejected"),
    QueryBlockedError: (400, "query_rejected"),  # same answer; recorded (D237)
    QueryFailedError: (400, "query_failed"),
    QueryMemoryError: (503, "query_memory"),  # a server limit, not a bad request (F63)
    QueryTimeoutError: (408, "query_timeout"),
    SourceRejectedError: (400, "source_rejected"),
    NotFoundError: (404, "not_found"),
    ConflictError: (409, "conflict"),
    AuthRequiredError: (401, "auth_required"),
    LoginFailedError: (401, "login_failed"),
    ForbiddenError: (403, "forbidden"),
    AuditorSqlOffError: (403, "auditor_sql_off"),
    CsrfError: (403, "csrf_failed"),
    SetupRequiredError: (403, "setup_required"),
    SetupInvalidError: (403, "setup_invalid"),
    SetupClosedError: (409, "setup_closed"),
    RateLimitedError: (429, "rate_limited"),
    LastAdminError: (409, "last_admin"),
    FirstUserAdminError: (409, "first_user_admin"),
    LinkInvalidError: (403, "link_invalid"),
    SsoRequiredError: (403, "sso_required"),
    SsoRefusedError: (400, "sso_refused"),
    InteractiveRequiredError: (403, "interactive_required"),
    ParamInvalidError: (400, "param_invalid"),
    SearchInvalidError: (400, "search_invalid"),
    TemplateInvalidError: (400, "template_invalid"),
    RuleRejectedError: (400, "rule_rejected"),
    PayloadTooLargeError: (413, "too_large"),
    UnsupportedMediaError: (415, "unsupported_media"),
    CloudAckRequiredError: (409, "cloud_ack_required"),
    ProviderError: (502, "provider_error"),
    ProviderOutputLimitError: (502, "provider_output_limit"),
    ProviderUnreachableError: (502, "provider_error"),
    ProviderBusyError: (503, "provider_busy"),
    QueryBusyError: (503, "busy"),
    CallCancelledError: (409, "cancelled"),
    ModelTimeoutError: (504, "model_timeout"),
    AnswerShapeError: (502, "provider_error"),
    ProviderConfigError: (400, "provider_invalid"),
    ClassificationBlockedError: (403, "classification_blocked"),
}


LAST_EVENTS_SQL = "SELECT source_id, max(time_observed) FROM events GROUP BY 1 LIMIT 10000"


def _seed_last_events(service: IngestService, engine: QueryEngine) -> None:
    """Newest stored event per source over the last 30 days, read once at start (QA F8)."""
    now = clock.now()
    result = engine.run(
        LAST_EVENTS_SQL, QueryScope(sources=None, start=now - timedelta(days=30), end=now)
    )
    seen: dict[str, datetime] = {}
    for sid, at in result.rows:
        try:
            when = at if isinstance(at, datetime) else datetime.fromisoformat(str(at))
        except ValueError:
            continue
        seen[str(sid)] = when if when.tzinfo else when.replace(tzinfo=UTC)
    service.seed_last_events(seen)


async def _ingest_loop(service: IngestService, interval_s: float, engine: QueryEngine) -> None:
    """Poll sources forever. One bad pass is logged and retried, never fatal."""
    try:
        await asyncio.to_thread(_seed_last_events, service, engine)
    except Exception as exc:  # never fatal: Health shows "never" until the next event
        log.warning("ingest.seed_failed", **log_detail(exc))
    while True:
        try:
            await asyncio.to_thread(service.run_once)
        except Exception as exc:  # keep the loop alive; detail stays out of logs (no raw lines)
            log.warning("ingest.pass_failed", **log_detail(exc))
        await asyncio.sleep(interval_s)


async def _maintenance_loop(maintenance: LakeMaintenance) -> None:
    try:  # once at start: any file whose footer does not read is moved aside
        await asyncio.to_thread(maintenance.sweep_all)
        await asyncio.to_thread(maintenance.baseline)
    except Exception as exc:  # never fatal
        log.warning("maintenance.sweep_failed", **log_detail(exc))
    while True:
        try:
            await asyncio.to_thread(maintenance.tick)
        except Exception as exc:  # never fatal; retried next minute
            log.warning("maintenance.failed", **log_detail(exc))
        await asyncio.sleep(60)


async def _enrichment_loop(updater: FeedUpdater) -> None:
    """Checks feeds every 10 minutes; each feed decides whether it is due (ADR-0023)."""
    while True:
        try:
            await asyncio.to_thread(updater.run_due)
        except Exception as exc:  # never fatal; retried next round
            log.warning("enrichment.loop_failed", **log_detail(exc))
        await asyncio.sleep(600)


def public_url(config: AppConfig) -> str | None:
    """Where people open the app, for links in alerts (ADR-0007); None on loopback."""
    if config.server.public_url:
        return config.server.public_url.rstrip("/")
    if config.server.public_names:
        return f"https://{config.server.public_names[0]}:{config.server.port}"
    return None


def server_base(config: AppConfig) -> str:
    """This server's address for browsers that are not people's (the extension's update
    URL): the public URL, else the address a setup link would name."""
    if base := public_url(config):
        return base
    scheme = "http" if is_loopback_host(config.server.host) else "https"
    return f"{scheme}://{link_host(config, socket.gethostname())}:{config.server.port}"


async def _schedule_loop(
    schedules: ScheduleService,
    alerts: AlertDispatcher,
    quiet: QuietWatch,
    ai_watch: AiWatch,
    health: HealthService,
    refusals: RefusalWatch,
    backups: BackupScheduler,
    external: ExternalAlerts,
) -> None:
    while True:
        try:
            await asyncio.to_thread(schedules.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("schedules.failed", **log_detail(exc))
        try:
            await asyncio.to_thread(quiet.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("quiet_watch.failed", **log_detail(exc))
        try:
            await asyncio.to_thread(ai_watch.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("ai_watch.failed", **log_detail(exc))
        try:
            await asyncio.to_thread(health.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("device_watch.failed", **log_detail(exc))
        try:
            await asyncio.to_thread(refusals.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("refusal_watch.failed", **log_detail(exc))
        try:
            await asyncio.to_thread(external.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("external_alerts.failed", **log_detail(exc))
        try:  # starts a due backup on its own thread; returns at once
            await asyncio.to_thread(backups.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("backup.tick_failed", **log_detail(exc))
        try:
            await asyncio.to_thread(alerts.tick)
        except Exception as exc:  # never fatal; retried next tick
            log.warning("alerts.failed", **log_detail(exc))
        await asyncio.sleep(30)


async def _listener_loop(listeners: SyslogListeners, sources: SourceStore) -> None:
    """Keep the syslog listeners in step with the sources (ADR-0021): a new, changed,
    disabled, or deleted listener source takes effect within a few seconds."""
    while True:
        try:
            await listeners.reconcile(await asyncio.to_thread(sources.list))
        except Exception as exc:  # the loop must survive one bad pass
            log.warning("syslog_listener.reconcile_failed", **log_detail(exc))
        await asyncio.sleep(5)


async def _refresh_loop(refresher: Refresher) -> None:
    """Every minute, recompute the default views opened in the last ten minutes, at low
    CPU priority (D147). Requests are served from the last refresh meanwhile."""
    while True:
        await asyncio.sleep(REFRESH_EVERY_S)
        try:
            await asyncio.to_thread(refresher.tick)
        except Exception as exc:  # the loop must survive one bad pass
            log.warning("page.refresh_loop_failed", **log_detail(exc))


async def _server_events_loop(events: ServerEvents) -> None:
    """Write queued sign-in and request records every second, off the event loop."""
    while True:
        await asyncio.sleep(1)
        try:
            await run_in_threadpool(events.flush)
        except Exception as exc:  # never fatal; the next second tries again
            log.warning("server_events.flush_failed", error=type(exc).__name__)


def _lifespan(config: AppConfig) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        tasks: list[asyncio.Task[None]] = []
        if config.ingest.enabled:
            tasks.append(
                asyncio.create_task(
                    _ingest_loop(app.state.ingest, config.ingest.poll_interval_s, app.state.engine)
                )
            )
        if config.maintenance.enabled:
            tasks.append(asyncio.create_task(_maintenance_loop(app.state.maintenance)))
            tasks.append(asyncio.create_task(_enrichment_loop(app.state.feed_updater)))
        if config.schedules.enabled:
            tasks.append(
                asyncio.create_task(
                    _schedule_loop(
                        app.state.schedules,
                        app.state.alert_dispatcher,
                        app.state.quiet,
                        app.state.ai_watch,
                        app.state.health,
                        app.state.refusal_watch,
                        app.state.backups,
                        app.state.external_alerts,
                    )
                )
            )
        if config.ingest.enabled:
            tasks.append(
                asyncio.create_task(_listener_loop(app.state.listeners, app.state.sources))
            )
        tasks.append(asyncio.create_task(_refresh_loop(app.state.refresher)))
        tasks.append(asyncio.create_task(_server_events_loop(app.state.server_events)))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
            await app.state.listeners.close()
            await run_in_threadpool(app.state.server_events.flush)  # the last second's records
            # Stops running queries and waits for their threads before the process exits.
            await run_in_threadpool(app.state.engine.shutdown)

    return lifespan


# Built files under assets/ carry an 8-character content hash, e.g. index-BdM5148w.js.
HASHED_ASSET = re.compile(r"assets/[\w.-]+-[A-Za-z0-9_-]{8}\.(?:js|css|woff2?|svg|png|webp)")


def ui_build(static_dir: Path) -> str | None:
    """The served build: the hashed entry script's name in index.html ("index-BdM5148w")."""
    try:
        html = (static_dir / "index.html").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'src="/?assets/([\w.-]+)\.js"', html)
    return m.group(1) if m else None


class SpaStaticFiles(StaticFiles):
    """Serve the web UI; unknown paths (like /setup) get index.html so the app can route them.

    /api/* never falls back, so a missing endpoint stays a 404 instead of an HTML page, and
    neither does assets/*: a chunk an old tab asks for after an update is a 404, which the
    app sees as a failed chunk and reloads once, never an HTML page parsed as a script.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path in ("", ".", "index.html"):
            return self._index(scope)
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if (
                exc.status_code != 404
                or path in ("api", "assets")
                or path.startswith(("api/", "assets/"))
            ):
                raise
            return self._index(scope)
        if HASHED_ASSET.fullmatch(path) and response.status_code == 200:
            # Vite names built files by their content hash: a new build is a new name, so
            # the browser may keep these for a year without asking again.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    def _index(self, scope: Scope) -> Response:
        """index.html with this response's CSP style nonce, for runtime-injected editor styles."""
        assert self.directory is not None
        html = (Path(self.directory) / "index.html").read_text(encoding="utf-8")
        nonce = scope.get("state", {}).get("csp_nonce", "")
        html = html.replace("<head>", f'<head><meta name="csp-nonce" content="{nonce}">', 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


def sso_redirect_uri(config: AppConfig) -> str:
    """Where the identity provider sends the browser back (ADR-0013)."""
    base = public_url(config)
    if base is None:
        if not is_loopback_host(config.server.host):
            raise ConfigError(
                "Single sign-on needs the address people open: set APP__SERVER__PUBLIC_URL"
                " or APP__SERVER__PUBLIC_NAMES"
            )
        base = f"http://localhost:{config.server.port}"
    return f"{base}/api/auth/sso/callback"


def create_app(config: AppConfig | None = None, sso_http: HttpFactory | None = None) -> FastAPI:
    """`sso_http` replaces the HTTP client used to reach the identity provider (tests)."""
    config = config or AppConfig()
    configure_logging()  # idempotent; logs go to stderr as JSON, never stdout
    pool_watch.install()  # a request that waits over 2 s for a worker says so (D193)
    net = config.network
    configure_egress(
        Egress(
            https_proxy=net.https_proxy,
            username=net.proxy_username,
            password=net.proxy_password.get_secret_value() if net.proxy_password else None,
            ca_bundle=str(net.ca_bundle) if net.ca_bundle else None,
        )
    )
    app = FastAPI(
        title=PRODUCT_NAME,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=_lifespan(config),
    )
    lake_dir = config.paths.data_dir / "lake"
    app.state.lake_dir = lake_dir
    meta = MetaDB(config.paths.data_dir / "meta.sqlite")
    loopback = is_loopback_host(config.server.host)
    # Inner first: the host check runs inside the security headers, so its refusals carry them.
    app.add_middleware(
        HostOriginMiddleware, loopback=loopback, extra_hosts=config.server.public_names
    )
    # The browser extension's receiver (ADR-0056 row 5): outside the check above, which
    # stays as it is for every other path, with the same host check and its own Origin rule.
    app.add_middleware(
        BrowserMount,
        loopback=loopback,
        extra_hosts=config.server.public_names,
        extension_ids=config.browser.extension_ids,
        own_id=lambda: app.state.browser_extension.extension_id(),
        errors=_ERROR_STATUS,
    )
    app.add_middleware(
        SecurityMiddleware,
        https=not loopback,
        recorder=lambda *a: app.state.server_events.request(*a),  # created below
    )
    # Outermost: everything inside sees the resolved client address (ADR-0027).
    app.add_middleware(TrustedProxyMiddleware, trusted=parse_trusted(config.server.trusted_proxies))
    app.state.config = config
    app.state.meta = meta
    oidc = None
    if config.sso.enabled:
        oidc = OidcClient(
            config.sso,
            sso_redirect_uri(config),
            lambda: app.state.auth.clock(),
            **({"http": sso_http} if sso_http else {}),
        )
    app.state.auth = AuthService(config, meta, oidc)
    app.state.providers = ProviderStore(
        meta, SecretBox(config.paths.data_dir), lambda: app.state.auth.clock()
    )
    app.state.searches = SavedSearchStore(meta, lambda: app.state.auth.clock())
    # A builtin library query's SQL comes from the live AI catalog (fix 20), read per ask.
    app.state.library = Library(
        load_dir(config.paths.library or LIBRARY_DIR),
        lambda: app.state.ai_catalog.services(),
    )
    app.state.live = LiveRegistry(meta)
    app.state.groups = GroupStore(meta, app.state.auth.audit, lambda: app.state.auth.clock())
    budget = server_budget_mb(config.server.memory_limit_mb)
    qt = query_threads(config.server.query_threads, config.server.max_concurrent_queries)
    app.state.feeds = FeedStore(meta, config.paths.data_dir)
    try:
        spill = spill_dir(config.paths.data_dir)
    except UnsafeSpillDirError as exc:  # one plain line, nothing deleted (F50 style)
        print(exc, file=sys.stderr, flush=True)
        raise SystemExit(78) from exc
    app.state.engine = QueryEngine(
        lake_dir,
        rollup_dir=config.paths.data_dir / "rollup" / "ai",
        m365_rollup_dir=config.paths.data_dir / "rollup" / "m365",
        intel_file=app.state.feeds.intel_file,
        # Query memory from the budget: one share per page section, more for searches and
        # exports when free, one share always left for the server (D58, D80).
        memory_budget_mb=budget or None,
        spill_limit_mb=config.server.query_spill_limit_mb or None,
        threads=qt.per_query,
        max_concurrent=qt.at_once,
        temp_dir=spill,
        page_mb=config.server.page_query_mb,
    )
    if config.server.section_parallel:
        m365_facts.PARALLEL = config.server.section_parallel
    app.state.engine.trace = config.server.trace_queries
    app.state.engine.pool = config.server.query_pool
    app.state.gate = LLMGate(
        meta,
        app.state.providers,
        app.state.engine,
        config.llm,
        lambda: app.state.auth.clock(),
        redaction_key=SecretBox(config.paths.data_dir).install_key,
        model_timeout_s=config.ask.model_timeout_s,
    )
    app.state.explainer = Explainer(app.state.gate, app.state.engine)
    app.state.ask = AskAgent(app.state.gate, app.state.engine, base_vocabulary())
    app.state.ask_runs = AskRuns()
    app.state.ask_jobs = AskJobs()
    app.state.error_codes = {k: v[1] for k, v in _ERROR_STATUS.items()}  # for job errors
    load_prompt(config.llm.ask_prompt)  # a missing prompt file stops start-up, not an Ask
    app.state.ask.prompt = config.llm.ask_prompt
    app.state.sources = SourceStore(
        meta,
        config.paths.allowed_roots,
        SecretBox(config.paths.data_dir),
        spool_root=config.paths.data_dir / "spool",
    )
    app.state.otlp_spool = Spool(config.paths.data_dir / "spool")
    app.state.browser_spool = Spool(config.paths.data_dir / "spool", kind="browser")
    # ADR-0040: refusals become events in the built-in server_events source.
    app.state.server_events = ServerEvents(app.state.otlp_spool, app.state.sources)
    app.state.client_errors = ClientErrors()
    app.state.ui_build = None
    events_ = app.state.server_events

    def on_refusal(event: str, ip: str | None, detail: dict[str, Any]) -> None:
        events_.refused(
            event,
            ip,
            reason=str(detail.get("reason") or "") or None,
            username=str(detail.get("username") or "") or None,
        )

    app.state.auth.audit.listener = on_refusal

    def on_sign_in(user_id: str | None, ip: str | None, detail: dict[str, Any]) -> None:
        user = app.state.auth.users.get(user_id) if user_id else None
        events_.signed_in(
            user_id,
            user.username if user else None,
            ip,
            str(detail.get("method") or "password"),
            str(detail.get("client") or ""),
        )

    app.state.auth.audit.sign_in_listener = on_sign_in
    app.state.sources.web_port = config.server.port
    app.state.mcp_settings = McpSettingsStore(meta)
    app.state.mcp = McpServer(app.state.engine, meta, app.state.auth.audit, app_version())
    app.state.listeners = SyslogListeners(
        config.paths.data_dir / "spool",
        config.server.host,
        lambda: _listener_tls(config),
    )
    app.state.rules = RuleStore(meta, app.state.auth.audit, config.paths.rule_roots)
    app.state.templates = TemplateRegistry(
        config.paths.starter_templates or STARTER_DIR, config.paths.data_dir / "templates"
    )
    for problem in app.state.templates.problems:
        log.warning("template.not_loaded", file=problem.file, reason=problem.message[:300])
    # The day each template version is first loaded: where a changed mapping starts (F66).
    record_template_versions(meta, app.state.templates.all(), datetime.now(UTC))
    app.state.alert_targets = TargetStore(
        meta, SecretBox(config.paths.data_dir), lambda: app.state.auth.clock()
    )
    app.state.public_url = public_url(config)
    app.state.alert_dispatcher = AlertDispatcher(
        meta, app.state.alert_targets, lambda: app.state.auth.clock()
    )
    # A pause or failure that stops detection is never silent (D33 as amended): each such
    # path sends through this one helper.
    app.state.detection_stops = stops = DetectionStops(
        meta,
        app.state.alert_dispatcher,
        app.state.auth.audit,
        clock=lambda: app.state.auth.clock(),
        link=app.state.public_url,
    )
    app.state.rule_runner = RuleRunner(
        meta,
        app.state.engine,
        app.state.sources,
        app.state.templates,
        app.state.rules,
        app.state.auth.audit,
    )
    app.state.dashboards = DashboardStore(meta, lambda: app.state.auth.clock())
    app.state.pins = PinStore(meta, lambda: app.state.auth.clock())
    app.state.alert_items = alert_items_ = AlertItems(
        meta, app.state.auth.audit, clock=lambda: app.state.auth.clock(),
        tz=config.schedules.timezone,
        gap_min_back=timedelta(minutes=config.sources.gap_renotify_min_back),
        gap_max_notify=config.sources.gap_max_notify_per_day,
        install_key=SecretBox(config.paths.data_dir).install_key,
    )  # fmt: skip
    # Open duplicates raised before grouping merge once, audited (ADR-0043 row 5).
    alert_items_.merge_open_duplicates()
    # AI Watch items stored with names keep references instead (D242), at every start and
    # after the merge above, so the copy holds the groups it gave them; what an older
    # version raised after a rollback is coded too. The meta database is copied first, to
    # a new timestamped file each time (owner, 2026-11-11); if the copy fails nothing is
    # rewritten, new items keep names too until a start completes it, Health says so, and
    # the items stay masked when read.
    app.state.startup_jobs = startup_jobs = JobStatus()
    started = app.state.auth.clock().astimezone(UTC)

    def backed_up(con: sqlite3.Connection) -> bool:
        try:
            backup_copy(con, config.paths.data_dir / BACKUPS_DIR, started)
        except Exception as exc:
            log.warning("alerts.rewrite_backup_failed", **log_detail(exc))
            startup_jobs.failed("alerts.rewrite_backup", exc)
            return False
        return True

    rewritten, kept = store_without_names(meta, alert_items_.refs, backed_up, started.isoformat())
    if rewritten or kept:
        log.info("alerts.names_moved", rewritten=rewritten, kept=kept)
    # Gap items from before gaps carried a severity get the gap's one, so every surface
    # reads one stored value (review item 2, 2026-11-06).
    alert_items_.fill_severity()
    app.state.refusal_watch = RefusalWatch(app.state.engine, meta, alert_items_)
    # ADR-0049 Phase 0: alerts from approved `emits: alerts` templates become items.
    app.state.external_alert_settings = ExternalAlertSettings(
        meta,
        app.state.auth.audit,
        source_ids=lambda: app.state.sources.ids(),
        clock=lambda: app.state.auth.clock(),
    )
    app.state.external_alerts = ExternalAlerts(
        app.state.engine,
        meta,
        alert_items_,
        app.state.templates,
        settings=app.state.external_alert_settings,
        dispatcher=app.state.alert_dispatcher,
        audit=app.state.auth.audit,
        link=app.state.public_url,
        stops=stops,
    )
    app.state.schedules = ScheduleService(
        meta,
        config.schedules,
        app.state.auth.users,
        # Schedules made in the old no-sign-in mode keep running until the first
        # administrator exists and takes them over (D245).
        lambda: app.state.auth.mode() == "setup",
        app.state.searches,
        app.state.rules,
        app.state.rule_runner,
        app.state.engine,
        app.state.auth.audit,
        dispatcher=app.state.alert_dispatcher,
        link=app.state.public_url,
        items=app.state.alert_items,
    )
    app.state.schedules.stops = stops
    app.state.quiet = QuietWatch(
        meta,
        received=lambda: {sid: st.last_event_at for sid, st in app.state.ingest.status().items()},
        source_ids=lambda: app.state.sources.ids(),
        dispatcher=app.state.alert_dispatcher,
        audit=app.state.auth.audit,
        link=app.state.public_url,
        clock=lambda: app.state.auth.clock(),
        items=app.state.alert_items,
        quiet_days=lambda: {s.source_id: s.quiet_ok_days for s in app.state.sources.list()},
        last_event=lambda sid, days, now: app.state.overview.newest_event(sid, days, now),
        shared=lambda: {
            sid: st.read_by for sid, st in app.state.ingest.status().items() if st.read_by
        },
    )
    # One-time fixes (D168): each runs once per install and records that it did.
    app.state.quiet.retire_push_defaults()
    # Open alerts the current rules would no longer raise close once per upgrade, audited
    # (D213, proposed). After the fixes above, which change what the rules see.
    rules = current_rules(meta)
    alert_items_.close_superseded(
        lambda item: why_superseded(item, rules),
        f"alerts_superseded:{RULES_REVISION}:{app_version()}",
    )
    app.state.health = HealthService(
        meta,
        app.state.engine,
        otlp_sources=lambda: [s.source_id for s in app.state.sources.list() if s.kind == "otlp"],
        dispatcher=app.state.alert_dispatcher,
        audit=app.state.auth.audit,
        link=app.state.public_url,
        clock=lambda: app.state.auth.clock(),
        items=app.state.alert_items,
        queue_stuck_days=config.agents.queue_stuck_days,
    )
    app.state.backups = BackupScheduler(
        meta,
        config.paths.data_dir,
        app.state.auth.audit,
        app.state.alert_items,
        folder=config.backup.dir,
        tz=config.schedules.timezone,
    )
    app.state.backups.recover()
    app.state.ai_catalog = Catalog(meta)
    # The extension built and signed for this install (ADR-0056 row 2): its hosts come from
    # the live catalog, its key is sealed with the install key.
    app.state.browser_extension = ExtensionBuilder(
        meta,
        SecretBox(config.paths.data_dir),
        app.state.auth.audit,
        lambda: app.state.ai_catalog.services(),
        server_base(config),
    )
    app.state.browser_extension.prime()  # its id in memory for the receiver's Origin check
    app.state.identities = IdentityStore(meta)
    app.state.ai_rollup = AiRollup(
        app.state.engine,
        app.state.ai_catalog,
        lake_dir,
        config.paths.data_dir / "rollup" / "ai",
        clock=lambda: app.state.auth.clock(),
    )
    app.state.page_cache = PageCache()
    # One audit row per Dashboard visit (handoff item 3), written at once, never held.
    app.state.page_loads = PageLoadAudit(app.state.auth.audit)
    # Default views refreshed in the background and served at once (D147).
    app.state.refresher = Refresher(app.state.page_cache, meta, app.state.auth.users)
    app.state.rollup_runs = RunLog()  # what the rollup jobs did, for Health
    app.middleware("http")(clear_on_change(app.state.page_cache))
    app.state.speed = SpeedLog()  # Health > Speed (last 24 hours, in memory)
    app.middleware("http")(server_timing(app.state.speed))  # outermost: whole request
    app.state.m365_rollup = M365Rollup(
        app.state.engine,
        lake_dir,
        config.paths.data_dir / "rollup" / "m365",
        sources=lambda: _m365_ids(app),
        clock=lambda: app.state.auth.clock(),
    )
    app.state.auth_rollup = AuthRollup(
        app.state.engine,
        lake_dir,
        config.paths.data_dir / "rollup" / "auth",
        sources=lambda: [
            s.source_id for s in app.state.sources.list() if s.source_id not in set(_m365_ids(app))
        ],
        clock=lambda: app.state.auth.clock(),
    )
    app.state.engine.add_rollup(
        "auth_rollup", config.paths.data_dir / "rollup" / "auth", AUTH_ROLLUP_COLUMNS
    )
    app.state.ai_usage = Usage(
        app.state.engine, app.state.ai_catalog, app.state.ai_rollup,
        lambda: app.state.identities.load().domains,
    )  # fmt: skip
    app.state.ai_usage.cache = app.state.page_cache  # shared by AI usage and inventory
    app.state.ai_watch = AiWatch(
        meta,
        app.state.engine,
        app.state.ai_catalog,
        app.state.alert_dispatcher,
        app.state.auth.audit,
        app.state.public_url,
        clock=lambda: app.state.auth.clock(),
        items=app.state.alert_items,
        agent_sources=lambda: source_classes(
            [(s.source_id, s.kind or "file", s.template_id) for s in app.state.sources.list()]
        )["telemetry"],
        usage=app.state.ai_usage,
        learning_days=config.agents.learning_days,
        blocked_burst=config.agents.blocked_burst,
        identities=app.state.identities.load,
        tz=config.schedules.timezone,
    )
    app.state.ai_watch.stops = stops
    app.state.audit_reader = AuditReader(meta)
    app.state.overview = OverviewService(
        meta,
        app.state.engine,
        app.state.sources,
        lambda: app.state.ingest,
        app.state.schedules,
        app.state.rule_runner,
        app.state.alert_targets,
        app.state.alert_dispatcher,
        lambda: app.state.auth.clock(),
    )
    app.state.drafts = DraftStore(
        meta,
        app.state.templates,
        config.paths.allowed_roots,
        lambda tid: [s.source_id for s in app.state.sources.list() if s.template_id == tid],
        lambda: app.state.auth.clock(),
    )
    app.state.drafter = ParserDrafter(
        app.state.gate,
        app.state.drafts,
        file_owners(app.state.sources.list, config.paths.allowed_roots),
    )
    app.state.handoff = HandoffService(
        app.state.engine,
        app.state.alert_targets,
        app.state.alert_dispatcher,
        app.state.auth.audit,
        app.state.public_url,
    )
    app.state.integrity = IntegrityLedger(meta, lake_dir)
    app.state.otlp_tokens = OtlpTokens(meta, SecretBox(config.paths.data_dir))
    place_documentation_ranges(config.enrichment.place_documentation_ranges)
    signin_classes.set_overrides(signin_classes.parse_overrides(config.m365.signin_classes))
    unplaced.cache_clear()
    app.state.geoip = GeoIP(app.state.feeds)
    geoip_ = app.state.geoip

    def geo_tuple(value: str) -> tuple[str | None, int | None, str | None] | None:
        info = geoip_.lookup(value)
        return (info.country, info.asn, info.org) if info else None

    def internal_test() -> Callable[[str], bool]:
        nets = networks.load(meta).networks()
        return lambda value: networks.is_internal(value, nets)

    app.state.engine.set_lookups(Lookups(geo=geo_tuple, internal=internal_test))
    app.state.intel = ThreatIntel(app.state.feeds.intel_file)
    box = SecretBox(config.paths.data_dir)

    def feed_key(feed_id: str) -> str | None:
        sealed = app.state.feeds.sealed_key(feed_id)
        return box.decrypt(sealed) if sealed else None

    app.state.feed_updater = FeedUpdater(
        app.state.feeds,
        app.state.auth.audit,
        key=feed_key,
        intel_every_s=int(config.maintenance.intel_check_s),
    )
    app.state.ingest = IngestService(
        app.state.sources,
        meta,
        lake_dir,
        templates=app.state.templates,
        events=app.state.integrity,
    )
    app.state.ingest.stops = stops
    app.state.ingest.fallbacks = SourceFallbacks(
        meta,
        stops,
        app.state.auth.audit,
        clock=lambda: app.state.auth.clock(),
        link=app.state.public_url,
    )
    # ADR-0050 rows 7 and 8: reparse template_missing rows once the template loads again.
    app.state.reparse = ReparseJobs(
        meta,
        lake_dir,
        app.state.sources,
        app.state.templates,
        app.state.integrity,
        app.state.auth.audit,
        reparsed=app.state.ingest.fallbacks.reparsed,
    )
    app.state.reparse.interrupt_left_running()
    # Slice 3b: the enabled rules over a done job's range, on that source only.
    app.state.reparse_rules = ReparseRules(
        meta,
        app.state.reparse,
        app.state.rule_runner,
        app.state.rules,
        app.state.alert_items,
        app.state.engine,
        app.state.auth.audit,
        dispatcher=app.state.alert_dispatcher,
        link=app.state.public_url,
        schedules=app.state.schedules,
    )
    app.state.reparse_rules.interrupt_left_running()
    app.state.feed_updater.stops = stops
    app.state.ingest.listener_errors = lambda: {
        sid: st.error for sid, st in app.state.listeners.status().items() if st.error
    }
    app.state.maintenance = LakeMaintenance(
        lake_dir,
        app.state.sources,
        orphan_retention_days=config.maintenance.orphan_retention_days,
        compaction_interval_s=config.maintenance.compaction_interval_s,
        retention_interval_s=config.maintenance.retention_interval_s,
        integrity=app.state.integrity,
        integrity_interval_s=config.maintenance.integrity_interval_s,
    )
    # Rollup builds run at lower CPU priority on their own thread (owner, 2026-10-31).
    app.state.maintenance.hold = app.state.ingest.held
    app.state.maintenance.daily = app.state.ingest.sweep_positions
    app.state.maintenance.after_compaction = lambda: run_low(lambda: _rollups(app))
    app.state.maintenance.each_tick = lambda: run_low(lambda: _each_tick(app))
    app.state.integrity_service = IntegrityService(
        meta,
        app.state.integrity,
        app.state.auth.audit,
        SecretBox(config.paths.data_dir).install_key,
        dispatcher=app.state.alert_dispatcher,
        link=app.state.public_url,
    )
    app.state.integrity_service.stops = stops
    app.state.maintenance.stops = stops
    app.state.maintenance.on_verified = app.state.integrity_service.seal
    app.include_router(meta_router, prefix="/api")
    app.include_router(client_errors_router, prefix="/api")
    app.include_router(alert_items_router, prefix="/api")
    app.include_router(auth_router, prefix="/api")
    app.include_router(query_router, prefix="/api")
    app.include_router(app_rows_router, prefix="/api")
    app.include_router(sources_router, prefix="/api")
    app.include_router(plugins_router, prefix="/api")
    app.include_router(browser_extension_router, prefix="/api")
    app.include_router(browser_extension_public)
    app.include_router(sso_settings_router, prefix="/api")
    app.include_router(refusals_router, prefix="/api")
    app.include_router(otlp_router, prefix="/api")
    app.include_router(ai_router, prefix="/api")
    app.include_router(mcp_router, prefix="/api")
    app.include_router(entities_router, prefix="/api")
    app.include_router(enrichment_router, prefix="/api")
    app.include_router(identities_router, prefix="/api")
    app.include_router(users_router, prefix="/api")
    app.include_router(groups_router, prefix="/api")
    app.include_router(tokens_router, prefix="/api")
    app.include_router(searches_router, prefix="/api")
    app.include_router(providers_router, prefix="/api")
    app.include_router(ask_router, prefix="/api")
    app.include_router(templates_router, prefix="/api")
    app.include_router(rules_router, prefix="/api")
    app.include_router(explain_router, prefix="/api")
    app.include_router(alerts_router, prefix="/api")
    app.include_router(schedules_router, prefix="/api")
    app.include_router(dashboards_router, prefix="/api")
    app.include_router(pins_router, prefix="/api")
    app.include_router(dashboard_sections_router, prefix="/api")
    app.include_router(m365_router, prefix="/api")
    app.include_router(overview_router, prefix="/api")
    app.include_router(health_page_router, prefix="/api")
    app.include_router(handoff_router, prefix="/api")
    app.include_router(integrity_router, prefix="/api")
    app.include_router(addresses_router, prefix="/api")
    app.include_router(inventory_router, prefix="/api")
    app.include_router(around_router, prefix="/api")
    app.include_router(admin_change_router, prefix="/api")
    app.include_router(library_router, prefix="/api")
    app.include_router(live_router, prefix="/api")
    app.include_router(timeline_router, prefix="/api")
    app.include_router(audit_router, prefix="/api")

    async def app_error(request: Request, exc: Exception) -> JSONResponse:
        code, kind = _ERROR_STATUS[type(exc)]
        headers = {}
        if isinstance(exc, QueryBlockedError):
            request.state.guard_blocked = True  # the request middleware records it
        if isinstance(exc, QueryMemoryError):
            log.warning(
                "query.memory",
                request_id=getattr(request.state, "request_id", None),
                query=exc.query,
                path=request.url.path,
            )
        if (
            isinstance(exc, RateLimitedError | ProviderBusyError | QueryBusyError)
            and exc.retry_after_s
        ):
            headers["Retry-After"] = str(exc.retry_after_s)
        return JSONResponse(
            status_code=code, content={"detail": str(exc), "code": kind}, headers=headers
        )

    for exc_type in _ERROR_STATUS:
        app.add_exception_handler(exc_type, app_error)

    async def no_route(request: Request, exc: Exception) -> Response:
        """A path nothing serves. Under /api it is the typed 404 every endpoint gives, with
        the web UI mounted or not; elsewhere Starlette's own answer (the UI's fallback to
        index.html never reaches here)."""
        assert isinstance(exc, StarletteHTTPException)
        path = request.url.path
        if exc.status_code == 404 and (path == "/api" or path.startswith("/api/")):
            return JSONResponse(
                status_code=404, content={"detail": "Not found", "code": "not_found"}
            )
        return await http_exception_handler(request, exc)

    app.add_exception_handler(StarletteHTTPException, no_route)

    static_dir = config.server.static_dir
    if static_dir is not None and static_dir.is_dir():
        app.mount("/", SpaStaticFiles(directory=static_dir, html=True), name="web")
        app.state.ui_build = ui_build(static_dir)
    return app


def _listener_tls(config: AppConfig) -> tuple[Path, Path] | None:
    """The web interface's certificate for TLS syslog (ADR-0021 row 6); on a loopback bind,
    the generated self-signed one."""
    tls = resolve_tls(config) or ensure_self_signed(
        config.paths.data_dir / "tls", config.server.public_names
    )
    return tls.cert, tls.key


def print_setup_link(config: AppConfig, auth: AuthService) -> None:
    """At every start with no accounts: a fresh one-time link in the server log (D245)."""
    if auth.mode() != "setup":
        return
    host = link_host(config, socket.gethostname())
    url = auth.setup_url(host, config.server.port, config.server.public_url)
    print("")
    for line in setup_notice(config, url):
        print(line)
    print("", flush=True)  # reach the log now, even when stdout is a pipe


def run() -> None:
    import uvicorn

    from app.launch import message_for, unreadable

    configure_logging()
    try:
        config = load_config()
        tls = resolve_tls(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    static = config.server.static_dir
    bad = unreadable([static]) if static is not None else []
    if bad:  # F50: one plain line, not a 403 on every page
        print(message_for(bad[0]), file=sys.stderr, flush=True)
        raise SystemExit(78)

    budget = server_budget_mb(config.server.memory_limit_mb)
    qt = query_threads(config.server.query_threads, config.server.max_concurrent_queries)
    if budget is not None:
        note = budget_note(config.server.memory_limit_mb)
        print(f"Memory budget: {budget} MB ({note})")
        plan = MemoryLedger(budget, qt.at_once, config.server.page_query_mb)
        spill = config.server.query_spill_limit_mb
        print(
            f"Query memory: {plan.page} MB per page section, up to {plan.large_max} MB for a"
            f" search or export; disk overflow up to"
            f" {f'{spill} MB' if spill else 'DuckDB default'} (data/tmp/duckdb)"
        )
    arenas = cap_allocator_arenas()  # fewer reserved arenas, whatever enforces memory (D79)
    if budget is not None and config.server.address_space_cap and sys.platform.startswith("linux"):
        # Opt-in (D80): thread stacks get room on top so a burst can still start threads.
        cap = budget + qt.headroom_mb
        resource.setrlimit(resource.RLIMIT_AS, (cap << 20, cap << 20))
        print(f"Address-space cap: {cap} MB (budget plus {qt.headroom_mb} MB for threads)")
    print(
        f"Queries: {qt.per_query} DuckDB threads each, {qt.at_once} at once, so at most"
        f" {qt.busy} running, plus 1 for a rollup build; thread limit needs {qt.peak}"
        f" (with the {WORKER_POOL}-thread request pool, mostly waiting); malloc arenas: {arenas}"
    )
    proxies = config.server.trusted_proxies
    print(
        f"Trusted proxies: {', '.join(proxies)}"
        if proxies
        else "Trusted proxies: none (forwarded headers ignored)"
    )
    scheme = "https" if tls else "http"
    print(f"{PRODUCT_NAME} listening on {scheme}://{config.server.host}:{config.server.port}")
    if tls is not None and tls.self_signed:
        print(f"Self-signed certificate: {tls.cert}")
        print(f"Verify in your browser: SHA-256 {tls.fingerprint_sha256}", flush=True)

    app = create_app(config)
    auth: AuthService = app.state.auth
    print_setup_link(config, auth)

    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
        proxy_headers=False,
        server_header=False,
        access_log=False,  # SecurityMiddleware writes a structured line per request
        ssl_certfile=str(tls.cert) if tls else None,
        ssl_keyfile=str(tls.key) if tls else None,
    )


if __name__ == "__main__":
    run()


def _rollups(app: FastAPI) -> None:
    """The daily rollups after each compaction; one failing never stops the other."""
    jobs = (
        ("ai_rollup", app.state.ai_rollup),
        ("m365_rollup", app.state.m365_rollup),
        ("auth_rollup", app.state.auth_rollup),
    )
    runs: RunLog = app.state.rollup_runs
    for name, job in jobs:
        try:
            report = job.run()
        except Exception:
            log.exception(f"{name}.failed")
            runs.ran(name, error=True)
        else:
            runs.ran(name, pending=report.pending)
    # A rebuilt day can change what a kept page showed (the first-seen index).
    app.state.page_cache.clear()


def _m365_ids(app: FastAPI) -> list[str]:
    return m365_source_ids(
        [(s.source_id, s.kind or "file", s.template_id) for s in app.state.sources.list()]
    )


def _each_tick(app: FastAPI) -> None:
    """Short work every maintenance tick: the AI rollup's re-check, and today so far for
    AI pages, the Dashboard, and Microsoft 365 (at most every 5 minutes each, D135, D136),
    on a lower-priority thread."""
    jobs = (
        ("rollup.recheck", app.state.ai_rollup.recheck),
        ("ai_rollup.today", app.state.ai_rollup.refresh_today),
        ("m365_rollup.today", app.state.m365_rollup.refresh_today),
        ("auth_rollup.today", app.state.auth_rollup.refresh_today),
    )
    runs: RunLog = app.state.rollup_runs
    for name, job in jobs:
        try:
            job()
        except Exception:
            log.exception(f"{name}.failed")
            runs.ran(name, error=True)
        else:
            runs.ran(name)
