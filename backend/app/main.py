"""FastAPI app factory and server entrypoint.

Access policy (ADR-0001, D245): with no accounts every bind is setup-only and prints a
one-time setup link; otherwise sign-in is required.
"""

import resource
import socket
import sqlite3
import sys
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI

from app.ai.alert_codes import backup_copy, store_without_names
from app.ai.browser_extension import ExtensionBuilder
from app.ai.catalog import Catalog
from app.ai.first_seen import FirstSeenRecord
from app.ai.identity import IdentityStore
from app.ai.rollup import AiRollup
from app.ai.usage import Usage
from app.ai.watch import AiWatch
from app.ai.watch_summary import source_classes
from app.alerts.dispatch import AlertDispatcher
from app.alerts.external import ExternalAlerts
from app.alerts.external_cap import ExternalAlertSettings
from app.alerts.fallback import SourceFallbacks
from app.alerts.items import AlertItems
from app.alerts.quiet import QuietWatch
from app.alerts.stops import DetectionStops
from app.alerts.supersede import RULES_REVISION, current_rules, why_superseded
from app.alerts.targets import TargetStore
from app.api.browser import BrowserMount
from app.api.cache import PageCache, Refresher, clear_on_change, server_timing
from app.api.meta import app_version
from app.api.middleware import HostOriginMiddleware, SecurityMiddleware, TrustedProxyMiddleware
from app.auth.groups import GroupStore
from app.auth.oidc import HttpFactory, OidcClient
from app.auth.service import AuthService
from app.auth.setup import link_host
from app.auth.setup import notice as setup_notice
from app.auth.sso import sso_redirect_uri
from app.auth.tls import ensure_self_signed, resolve_tls
from app.background import _each_tick, _lifespan, _rollups
from app.core import pool_watch
from app.core.branding import PRODUCT_NAME
from app.core.client_errors import ClientErrors
from app.core.config import AppConfig, is_loopback_host, load_config, public_url
from app.core.egress import Egress, configure_egress
from app.core.errors import ConfigError, log_detail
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
from app.engine.duckdb import QueryEngine, UnsafeSpillDirError, spill_dir
from app.engine.lookups import Lookups
from app.engine.memory import MemoryLedger
from app.engine.reads import AUTH_ROLLUP_COLUMNS
from app.enrich import networks
from app.enrich.feeds import FeedStore
from app.enrich.geoip import GeoIP, place_documentation_ranges
from app.enrich.intel import ThreatIntel
from app.enrich.updater import FeedUpdater
from app.http_errors import _ERROR_STATUS, add_error_handlers
from app.ingest.integrity import IntegrityLedger
from app.ingest.listener import SyslogListeners
from app.ingest.maintenance import LakeMaintenance
from app.ingest.otlp import Spool
from app.ingest.otlp_tokens import OtlpTokens
from app.ingest.reparse import ReparseJobs
from app.ingest.retention import record as record_retention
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
from app.routers import include_routers
from app.search import m365 as m365_facts
from app.search.ask_jobs import AskJobs
from app.search.ask_runs import AskRuns
from app.search.dashboard import unplaced
from app.search.dashboards import DashboardStore
from app.search.handoff import HandoffService
from app.search.health import HealthService
from app.search.library import LIBRARY_DIR, Library, load_dir
from app.search.live import LiveRegistry
from app.search.live_tab import Boards
from app.search.m365 import source_ids as m365_source_ids
from app.search.m365_rollup import AuthRollup, M365Rollup
from app.search.overview import OverviewService
from app.search.pins import PinStore
from app.search.refusals import RefusalWatch
from app.search.report import Deps
from app.search.report_run import MonthlyRun
from app.search.report_store import ReportStore
from app.search.report_text import check as check_report_words
from app.search.rollup_status import RunLog
from app.search.saved import SavedSearchStore
from app.search.schedules import ScheduleService
from app.templates.changes import record as record_template_versions
from app.templates.drafts import DraftStore
from app.templates.registry import STARTER_DIR, TemplateRegistry
from app.web_ui import SpaStaticFiles, ui_build

log = structlog.get_logger("app")


def server_base(config: AppConfig) -> str:
    """This server's address for browsers that are not people's (the extension's update
    URL): the public URL, else the address a setup link would name."""
    if base := public_url(config):
        return base
    scheme = "http" if is_loopback_host(config.server.host) else "https"
    return f"{scheme}://{link_host(config, socket.gethostname())}:{config.server.port}"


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
    app.state.live = LiveRegistry(meta, per_user=config.server.live_per_user)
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
    app.state.live_boards = Boards(app.state.engine, app.state.identities)
    app.state.ai_rollup = AiRollup(
        app.state.engine,
        app.state.ai_catalog,
        lake_dir,
        config.paths.data_dir / "rollup" / "ai",
        clock=lambda: app.state.auth.clock(),
        first_record=FirstSeenRecord(meta),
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
        lambda: app.state.identities.load(),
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
    app.state.reports = ReportStore(meta)  # stored Monthly reports (ADR-0058)
    app.state.monthly_run = MonthlyRun(  # "Make the report each month" (row 19)
        lambda: Deps.of(app.state), app.state.reports, app.state.ai_rollup,
        app.state.auth.users, app.state.auth.audit,
    )  # fmt: skip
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
    check_report_words()  # the Monthly report's words: a broken file stops the start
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
    app.state.maintenance.mark = partial(record_retention, meta)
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
    include_routers(app)
    add_error_handlers(app)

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
    from app.server import Protocol, Server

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

    settings = uvicorn.Config(
        app,
        http=Protocol,
        host=config.server.host,
        port=config.server.port,
        proxy_headers=False,
        server_header=False,
        access_log=False,  # SecurityMiddleware writes a structured line per request
        ssl_certfile=str(tls.cert) if tls else None,
        ssl_keyfile=str(tls.key) if tls else None,
    )
    server = Server(settings, app.state.live_boards)
    with suppress(KeyboardInterrupt):
        server.run()
    if not server.started:
        sys.exit(3)  # as uvicorn.run does


def _m365_ids(app: FastAPI) -> list[str]:
    return m365_source_ids(
        [(s.source_id, s.kind or "file", s.template_id) for s in app.state.sources.list()]
    )


if __name__ == "__main__":
    run()
