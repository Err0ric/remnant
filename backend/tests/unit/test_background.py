"""The schedule loop (`app/background.py`): every 30 seconds, the tick of each job in the
order the server gives them; a job that raises is logged under its own event name and the
jobs after it still run. One loop serves all eight jobs, so both halves are pinned here:
the loop, and the list the server hands it."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from app import background
from app.core.config import load_config


class _Job:
    def __init__(self, name: str, seen: list[str], fail: bool = False) -> None:
        self.name, self.seen, self.fail = name, seen, fail

    def tick(self) -> int:
        self.seen.append(self.name)
        if self.fail:
            raise RuntimeError(f"{self.name} is down")
        return 0


def test_each_round_ticks_every_job_in_order_and_a_failure_stops_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            raise asyncio.CancelledError  # the server's stop, after two rounds

    monkeypatch.setattr(background.asyncio, "sleep", sleep)
    jobs = (
        ("first.failed", _Job("first", seen)),
        ("second.failed", _Job("second", seen, fail=True)),
        ("third.failed", _Job("third", seen)),
    )
    with capture_logs() as logs, pytest.raises(asyncio.CancelledError):
        asyncio.run(background._schedule_loop(jobs))
    assert seen == ["first", "second", "third"] * 2
    assert slept == [30, 30]
    assert [(e["event"], e["log_level"], e["error"]) for e in logs] == [
        ("second.failed", "warning", "RuntimeError")
    ] * 2


def test_the_server_hands_the_loop_its_nine_jobs_in_order_with_their_log_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    given: list[Any] = []

    async def loop(jobs: Any) -> None:
        given.extend(jobs)

    async def close() -> None:
        return None

    monkeypatch.setattr(background, "_schedule_loop", loop)
    names = (
        "schedules", "quiet", "ai_watch", "health", "refusal_watch", "external_alerts",
        "backups", "alert_dispatcher", "monthly_run",
    )  # fmt: skip
    state = SimpleNamespace(
        **{name: object() for name in names},
        refresher=SimpleNamespace(tick=lambda: 0),
        server_events=SimpleNamespace(flush=lambda: None),
        listeners=SimpleNamespace(close=close),
        live_boards=SimpleNamespace(close=close),
        engine=SimpleNamespace(shutdown=lambda: None),
    )
    off = {"APP__INGEST__ENABLED": "false", "APP__MAINTENANCE__ENABLED": "false"}
    config = load_config(Path("missing.yaml"), off)

    async def serve() -> None:
        app: Any = SimpleNamespace(state=state)
        async with background._lifespan(config)(app):
            await asyncio.sleep(0)  # the loop's task runs once

    asyncio.run(serve())
    assert given == [
        ("schedules.failed", state.schedules),
        ("quiet_watch.failed", state.quiet),
        ("ai_watch.failed", state.ai_watch),
        ("device_watch.failed", state.health),
        ("refusal_watch.failed", state.refusal_watch),
        ("external_alerts.failed", state.external_alerts),
        ("backup.tick_failed", state.backups),
        ("alerts.failed", state.alert_dispatcher),
        ("report.monthly_run_failed", state.monthly_run),
    ]
