"""The monthly run (ADR-0058 decision row 19, question 12, D236; the plan's O10).

The lab is test_reports_api's: an Admin reads win_dc and lin_auth, ana and bob (Analysts)
lin_auth; retention has kept every day since August 1, so September is whole. September's
report opens on October 2 at 16:00 UTC. Every time here is pinned (`pin_now`)."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.config import load_config
from app.main import create_app
from app.search import report_run
from tests.integration.test_ai_activity import _source
from tests.integration.test_report_equals_pages import _added_before
from tests.integration.test_reports_api import _marks, audited, lab, stored
from tests.integration.test_schedules import _lake_rows

__all__ = ["lab"]  # the fixture, imported for the tests below

SEP = "2026-09"
OPENS = datetime(2026, 10, 2, 16, 0, tzinfo=UTC)  # 40 hours after September ends


@pytest.fixture(autouse=True)
def _opens(pin_now: Callable[[datetime], None]) -> None:
    pin_now(OPENS)


def switch(lab: dict[str, Any], on: bool, who: str = "admin", **kw: Any) -> Any:
    return lab[who].put("/api/reports/monthly-run", json={"on": on}, **kw)


def state(lab: dict[str, Any]) -> dict[str, Any]:
    run: dict[str, Any] = lab["admin"].get("/api/reports").json()["monthly_run"]
    return run


def tick(lab: dict[str, Any]) -> None:
    lab["app"].state.monthly_run.tick()


def failing(lab: dict[str, Any]) -> list[dict[str, Any]]:
    """Health's "Background checks failing" rows for the run."""
    rows = lab["admin"].get("/api/health-checks").json()["background_failures"]
    return [r for r in rows if r["job"] == report_run.JOB]


def admin_id(lab: dict[str, Any]) -> str:
    with lab["app"].state.meta.connect() as con:
        (uid,) = con.execute("SELECT user_id FROM users WHERE username = 'admin'").fetchone()
    return str(uid)


def test_the_switch_is_admin_only_audited_and_needs_csrf(lab: dict[str, Any]) -> None:
    assert state(lab)["owner"] is None and state(lab)["state"] == "off"
    # When the run makes last month's report, in the install's zone (`opens_at`).
    assert (state(lab)["opens_at"], state(lab)["timezone"]) == ("2026-10-02T16:00:00+00:00", "UTC")
    assert switch(lab, True).json()["code"] == "csrf_failed"
    assert switch(lab, True, "bob").status_code == 403
    res = switch(lab, True, headers=lab["h"])
    assert res.status_code == 200, res.text
    assert (res.json()["owner"], res.json()["state"]) == ("admin", "waiting")
    switch(lab, False, headers=lab["h"])
    assert state(lab)["state"] == "off"
    assert [(o, d) for o, _, d in audited(lab, "report.monthly_run_change")] == [
        ("success", {"from": False, "to": True, "owner": admin_id(lab)}),
        ("success", {"from": True, "to": False, "owner": admin_id(lab)}),
    ]
    # An Analyst sees no run state: only an Admin can act on it.
    assert lab["bob"].get("/api/reports").json()["monthly_run"] is None


def test_it_starts_40_hours_after_the_month_and_not_before(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    switch(lab, True, headers=lab["h"])
    pin_now(OPENS - timedelta(seconds=1))
    tick(lab)
    assert stored(lab) == []
    s = state(lab)
    assert s["state"] == "waiting"
    assert s["detail"] == "The report for September 2026 can be generated from October 2 at 16:00"
    assert failing(lab) == []
    pin_now(OPENS)
    tick(lab)
    tick(lab)  # generates once
    [(report_id, _, sha)] = stored(lab)
    s = state(lab)
    assert (s["state"], s["report_id"], s["month"]) == ("made", report_id, SEP)
    [(outcome, user, detail)] = audited(lab, "report.generate")
    assert (outcome, user) == ("success", admin_id(lab))
    assert detail["run"] == "monthly" and detail["sha256"] == sha
    with lab["app"].state.meta.connect() as con:
        assert [tuple(r) for r in con.execute("SELECT author_id, month FROM reports")] == [
            (admin_id(lab), SEP)
        ]


def test_done_when_past_the_2nd_at_16_exactly_one_report_as_its_owner(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    switch(lab, True, headers=lab["h"])
    pin_now(OPENS + timedelta(days=3))
    for _ in range(3):
        tick(lab)
    assert len(stored(lab)) == 1
    assert [u for _, u, _ in audited(lab, "report.generate")] == [admin_id(lab)]


def test_not_while_the_ai_rollup_builds(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(lab, True, headers=lab["h"])
    rollup = lab["app"].state.ai_rollup
    monkeypatch.setattr(rollup, "rebuilding", lambda: True)
    tick(lab)
    assert stored(lab) == [] and failing(lab) == []
    assert state(lab)["detail"].startswith("The AI usage numbers are being recalculated")
    monkeypatch.setattr(rollup, "rebuilding", lambda: False)
    tick(lab)
    assert len(stored(lab)) == 1


def test_a_microsoft_365_sign_in_that_arrived_after_midnight_is_in_the_report(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """Graph sends sign-ins up to 20 minutes late: one at 23:55 on September 30 that arrived
    at 00:10 on October 1 is counted, since the run waits 40 hours."""
    from app.ingest.writer import LakeWriter

    _source(lab, tmp_path, "m365", "m365_signin")
    _added_before(lab)
    _marks(lab, "2026-08-01", "m365")
    (row,) = _lake_rows("m365", "m365_signin", datetime(2026, 9, 30, 23, 55, tzinfo=UTC), 1)
    row["time_observed"] = datetime(2026, 10, 1, 0, 10, tzinfo=UTC)
    LakeWriter(lab["app"].state.engine._lake).write([row])
    switch(lab, True, headers=lab["h"])
    tick(lab)
    [(_, figures, _)] = stored(lab)
    months = {m["source_id"]: m for m in json.loads(figures)["health"]["months"]}
    assert months["m365"]["events"] == 1


def test_a_disabled_owner_shows_on_reports_and_health_and_is_retried(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    switch(lab, True, headers=lab["h"])
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 1 WHERE username = 'admin'")
    tick(lab)
    s = state_as_store(lab)
    assert s.state == "failing" and s.failure is not None
    assert s.failure.detail == "The monthly run's owner, admin, is disabled"
    assert s.failure.extra == {"month": SEP, "reason": "owner", "stopped": "false"}
    assert stored(lab) == []
    pin_now(OPENS + timedelta(minutes=59))
    tick(lab)  # not again within the hour
    assert s.failure.count == 1 == state_as_store(lab).failure.count  # type: ignore[union-attr]
    pin_now(OPENS + timedelta(hours=1))
    tick(lab)
    assert state_as_store(lab).failure.count == 2  # type: ignore[union-attr]
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 0 WHERE username = 'admin'")
    assert failing(lab)[0]["count"] == 2  # Health says it, with the same record
    pin_now(OPENS + timedelta(hours=2))
    tick(lab)
    assert len(stored(lab)) == 1 and failing(lab) == []
    assert state(lab)["state"] == "made"


def test_an_owner_who_is_no_longer_an_admin_fails_the_run(lab: dict[str, Any]) -> None:
    switch(lab, True, headers=lab["h"])
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET role = 'analyst' WHERE username = 'admin'")
    tick(lab)
    f = state_as_store(lab).failure
    assert f is not None and f.detail == "The monthly run's owner, admin, is no longer an Admin"
    assert stored(lab) == []


def test_a_failed_run_is_retried_each_hour_and_stops_when_the_month_is_no_longer_whole(
    lab: dict[str, Any], pin_now: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.errors import QueryTimeoutError
    from app.search import report_store

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise QueryTimeoutError("Query exceeded 20s and was stopped")

    monkeypatch.setattr(report_store, "monthly", broken)
    switch(lab, True, headers=lab["h"])
    tick(lab)
    [row] = failing(lab)
    assert row["count"] == 1 and "Query exceeded 20s" in row["detail"]
    s = state(lab)
    assert (s["state"], s["failure"]["count"]) == ("failing", 1)
    # One record for both pages: Health adds the error class, Reports says the message.
    # One record for both pages, built by one function: the same fields on each.
    assert row == s["failure"]
    assert row["message"] == "Query exceeded 20s and was stopped"
    assert row["extra"] == {"month": SEP, "reason": "error", "stopped": "false"}
    pin_now(OPENS + timedelta(hours=1))
    tick(lab)
    assert failing(lab)[0]["count"] == 2
    # Retention moves past September 1: the month is no longer whole, the run stops.
    _marks(lab, "2026-09-05")
    pin_now(OPENS + timedelta(hours=2))
    tick(lab)
    assert failing(lab)[0]["count"] == 3
    assert "no longer keep all of September 2026" in failing(lab)[0]["detail"]
    for hours in (3, 4, 30):
        pin_now(OPENS + timedelta(hours=hours))
        tick(lab)
    assert failing(lab)[0]["count"] == 3 and stored(lab) == []
    # How many of the sources the run read no longer keep the month: Health's count.
    assert failing(lab)[0]["extra"] == {
        "month": SEP, "reason": "not_whole", "stopped": "true", "sources": "2", "of": "2",
    }  # fmt: skip
    assert state(lab)["failure"]["extra"]["stopped"] == "true"
    # Each attempt is audited as the owner's, with why it failed.
    assert [o for o, _, _ in audited(lab, "report.generate")] == ["failure"] * 3


def test_a_half_hour_zone_is_refused_with_its_reason(tmp_path: Path) -> None:
    from app.meta.db import MetaDB

    config = load_config(
        Path("missing.yaml"),
        {
            "APP__PATHS__DATA_DIR": str(tmp_path / "data"),
            "APP__SCHEDULES__TIMEZONE": "Asia/Kolkata",
        },
    )
    app = create_app(config)
    meta: MetaDB = app.state.meta
    user = app.state.auth.users.create("alice", "a long synthetic passphrase", "admin")
    report_run.set_owner(meta, user.user_id)
    app.state.monthly_run.tick()
    [f] = app.state.monthly_run.jobs.failing(report_run.JOB)
    assert f.detail == "Monthly reports need a time zone on the hour"
    assert f.extra["reason"] == "zone"


def test_no_alert_target_receives_anything(
    lab: dict[str, Any], pin_now: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(
        lab["app"].state.alert_dispatcher, "enqueue", lambda *a, **k: sent.append(a)
    )
    switch(lab, True, headers=lab["h"])
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 1 WHERE username = 'admin'")
    tick(lab)  # a failure
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 0 WHERE username = 'admin'")
    pin_now(OPENS + timedelta(hours=1))
    tick(lab)  # a success
    assert len(stored(lab)) == 1
    assert sent == []
    with lab["app"].state.meta.connect() as con:
        assert con.execute("SELECT count(*) FROM alert_deliveries").fetchone()[0] == 0


def state_as_store(lab: dict[str, Any]) -> report_run.RunState:
    return lab["app"].state.monthly_run.state()


def test_a_failure_belongs_to_its_month_and_is_not_shown_once_the_month_changes(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    """September's run fails (its owner is disabled). On November 1 the run's month is
    October, which is not open yet: September is not retried, so neither page says it is
    failing or trying again."""
    switch(lab, True, headers=lab["h"])
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 1 WHERE username = 'admin'")
    tick(lab)
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 0 WHERE username = 'admin'")
    assert state(lab)["state"] == "failing" and len(failing(lab)) == 1
    pin_now(datetime(2026, 11, 1, 0, 0, tzinfo=UTC))
    s = state(lab)  # before any tick of the new month
    assert (s["month"], s["state"], s["failure"]) == ("2026-10", "waiting", None)
    tick(lab)
    assert failing(lab) == []
    s = state(lab)
    assert (s["state"], s["failure"]) == ("waiting", None)
    assert s["detail"] == "The report for October 2026 can be generated from November 2 at 16:00"


def test_a_retry_that_must_wait_shows_waiting_not_failing(
    lab: dict[str, Any], pin_now: Callable[[datetime], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(lab, True, headers=lab["h"])
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 1 WHERE username = 'admin'")
    tick(lab)
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE users SET disabled = 0 WHERE username = 'admin'")
    assert state(lab)["state"] == "failing"
    monkeypatch.setattr(lab["app"].state.ai_rollup, "rebuilding", lambda: True)
    pin_now(OPENS + timedelta(hours=1))
    tick(lab)
    s = state(lab)
    assert (s["state"], s["failure"]) == ("waiting", None)
    assert s["detail"].startswith("The AI usage numbers are being recalculated")
    assert failing(lab) == []
    monkeypatch.setattr(lab["app"].state.ai_rollup, "rebuilding", lambda: False)
    tick(lab)
    assert len(stored(lab)) == 1 and state(lab)["state"] == "made"
