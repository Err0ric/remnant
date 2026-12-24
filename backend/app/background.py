"""Background work of a running server: the loops started with the app and stopped with
it (ingest, lake maintenance, feeds, schedules and watches, syslog listeners, the
refresh of default views, server records), and the rollup jobs lake maintenance calls.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from typing import Protocol

import structlog
from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from app.api.cache import REFRESH_EVERY_S, Refresher
from app.core import clock
from app.core.config import AppConfig
from app.core.errors import log_detail
from app.engine.duckdb import QueryEngine, QueryScope
from app.enrich.updater import FeedUpdater
from app.ingest.listener import SyslogListeners
from app.ingest.maintenance import LakeMaintenance
from app.ingest.server_events import ServerEvents
from app.ingest.sources import SourceStore
from app.ingest.watcher import IngestService
from app.search.rollup_status import RunLog

log = structlog.get_logger("app")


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


class _Ticks(Protocol):
    def tick(self) -> object: ...


async def _schedule_loop(jobs: Sequence[tuple[str, _Ticks]]) -> None:
    """Every 30 seconds, each job's tick in the order given. A failure is logged under the
    job's own event name and stops no job after it; the next round tries it again."""
    while True:
        for failed, job in jobs:
            try:
                await asyncio.to_thread(job.tick)
            except Exception as exc:  # never fatal; retried next tick
                log.warning(failed, **log_detail(exc))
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
            jobs = (
                ("schedules.failed", app.state.schedules),
                ("quiet_watch.failed", app.state.quiet),
                ("ai_watch.failed", app.state.ai_watch),
                ("device_watch.failed", app.state.health),
                ("refusal_watch.failed", app.state.refusal_watch),
                ("external_alerts.failed", app.state.external_alerts),
                # Starts a due backup on its own thread; returns at once.
                ("backup.tick_failed", app.state.backups),
                ("alerts.failed", app.state.alert_dispatcher),
                ("report.monthly_run_failed", app.state.monthly_run),
            )
            tasks.append(asyncio.create_task(_schedule_loop(jobs)))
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
            await app.state.live_boards.close()
            await app.state.listeners.close()
            await run_in_threadpool(app.state.server_events.flush)  # the last second's records
            # Stops running queries and waits for their threads before the process exits.
            await run_in_threadpool(app.state.engine.shutdown)

    return lifespan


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
