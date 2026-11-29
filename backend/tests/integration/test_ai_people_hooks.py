"""Owner item 3 (2026-11-08): AI usage lists a person's Claude Code sessions from hooks plugin
records alone (no telemetry), for Last 7 days, across a day boundary, with the AI rollup for
older days built or not; a resent record counts once. Activity's session
rows since ADR-0054 (the People tab is gone). Synthetic data."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration.test_claude_hooks import _otlp
from tests.integration.test_claude_hooks import lab as hooks_lab  # noqa: F401  # fixture
from tests.integration.test_hooks_rollup import _record
from tests.integration.test_otlp import send


@pytest.fixture
def lab(hooks_lab: dict[str, Any]) -> dict[str, Any]:  # noqa: F811  # wraps the fixture
    return hooks_lab


def _people(lab: dict[str, Any], start: datetime) -> dict[str, list[dict[str, Any]]]:
    """Activity's Claude Code session rows by person."""
    app = lab["app"]
    app.state.page_cache.clear()
    app.state.ai_usage.cache = None
    res = lab["admin"].get("/api/ai/activity", params={"start": start.isoformat()})
    assert res.status_code == 200, res.text
    out: dict[str, list[dict[str, Any]]] = {}
    for r in res.json()["rows"]:
        if r["kind"] == "session":
            out.setdefault(r["person"], []).append(r)
    return out


def _ingest(lab: dict[str, Any], now: datetime, records: list[dict[str, Any]]) -> None:
    app = lab["app"]
    app.state.ingest._clock = lambda: now
    app.state.ai_rollup._clock = lambda: now
    assert send(lab, _otlp(records)).status_code < 300
    app.state.ingest.run_once()


def _now() -> datetime:
    # Today at 12:00 UTC, never the clock's own time: records a few minutes after `now - 5
    # days` must not cross UTC midnight unless a test means them to (failed at 23:56 UTC).
    return datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)


@pytest.mark.parametrize("built", [False, True])
def test_hooks_only_person_five_days_old_shows_for_last_7_days(
    lab: dict[str, Any], built: bool
) -> None:
    now = _now()
    at = now - timedelta(days=5)
    _ingest(lab, now, [_record(at + timedelta(minutes=i), i) for i in range(1, 6)])
    if built:
        lab["app"].state.ai_rollup.run()
        lab["app"].state.ai_rollup.refresh_today(max_age_s=0)
    people = _people(lab, (now - timedelta(days=7)).replace(second=0))
    rows = people.get("dana@example.com")
    assert rows is not None, people
    (row,) = rows  # one session
    assert (row["sources"], row["activity"]) == (["Hooks"], 5)


@pytest.mark.parametrize("built", [False, True])
def test_a_session_across_utc_midnight_counts_once_and_the_range_edge_holds(
    lab: dict[str, Any], built: bool
) -> None:
    now = _now()
    midnight = (now - timedelta(days=5)).replace(hour=0, minute=0, second=0)
    start = (now - timedelta(days=7)).replace(second=0)
    records = [
        _record(midnight - timedelta(minutes=2), 1, session_id="s-night"),
        _record(midnight + timedelta(minutes=2), 2, session_id="s-night"),
        # Just before the range starts: not in Last 7 days.
        _record(start - timedelta(minutes=5), 3, session_id="s-old", user="erin@example.com"),
    ]
    _ingest(lab, now, records)
    if built:
        lab["app"].state.ai_rollup.run()
    people = _people(lab, start)
    assert set(people) == {"dana@example.com"}
    assert [r["activity"] for r in people["dana@example.com"]] == [2]  # one session


def test_a_resent_record_counts_once(lab: dict[str, Any]) -> None:
    """Test records are not use either: test_plugin_test_record.py, with a real one."""
    now = _now()
    at = now - timedelta(days=5)
    one = _record(at, 7)
    _ingest(lab, now, [one, one])  # the same install and seq twice: one copy
    people = _people(lab, (now - timedelta(days=7)).replace(second=0))
    assert set(people) == {"dana@example.com"}
    assert [r["activity"] for r in people["dana@example.com"]] == [1]
