"""Sessions and Claude accounts read one window, the time chosen (PR 639 review), through
the endpoints: an exact start and end on the server's clock, an open or missing side
clamped to 90 days, an explicit pair wider than that read as its last 90 days, and each
caller on their own sources."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from app.ingest.writer import LakeWriter
from tests.integration.test_ai_usage import lab  # noqa: F401  # the fixture
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import NOW

HOOK = "a failed tool call from the Windows plugin names the Claude account"
PATHS = ("/api/ai/sessions", "/api/agents/accounts")


def _h(session: str, when: datetime, who: str = "erin@example.com") -> dict[str, Any]:
    a = {"event_name": "claude_hooks.pre_tool_use", "session_id": session,
         "claude_account_email": who, "os_user": who.split("@")[0], "tool_name": "Bash"}  # fmt: skip
    return _row(
        "claude_hooks", HOOK, "claude",
        time=when.isoformat(), event="claude_hooks.pre_tool_use", attr=a,
    )  # fmt: skip


def _get(client: Any, path: str, **params: Any) -> Any:
    return client.get(path, params={k: v.isoformat() if isinstance(v, datetime) else v
                                    for k, v in params.items()})  # fmt: skip


def _sessions(env: dict[str, Any], **params: Any) -> list[str]:
    res = _get(env["admin"], "/api/ai/sessions", **params)
    assert res.status_code == 200, res.text
    return sorted(s["session_id"] for s in res.json() if s["session_id"].startswith("w-"))


def test_the_window_on_the_servers_clock(
    lab: dict[str, Any],  # noqa: F811
    pin_now: Callable[[datetime], None],
) -> None:
    pin_now(NOW)
    LakeWriter(lab["app"].state.engine._lake).write([
        _h("w-hour", NOW - timedelta(minutes=30)),
        _h("w-week", NOW - timedelta(days=5)),
        _h("w-old", NOW - timedelta(days=89, hours=12)),
    ])  # fmt: skip
    a = lab["admin"]
    # A start exactly 90 days back and an open end: read, never refused for the clock.
    for path in PATHS:
        assert _get(a, path, start=NOW - timedelta(days=90)).status_code == 200, path
    assert _sessions(lab, start=NOW - timedelta(days=90)) == ["w-hour", "w-old", "w-week"]
    # An open end and a start further back than 90 days: clamped to 90, not refused.
    for path in PATHS:
        assert _get(a, path, start=NOW - timedelta(days=200)).status_code == 200, path
    # A missing start: `days` before the end asked for.
    assert _sessions(lab, days=7, end=NOW - timedelta(days=1)) == ["w-week"]
    # Exactly an hour.
    assert _sessions(lab, start=NOW - timedelta(hours=1)) == ["w-hour"]
    # An explicit pair wider than 90 days: its last 90 days are read, and said; only an end
    # before the start is refused.
    lo, hi = NOW - timedelta(days=120), NOW - timedelta(days=10)
    want = ((hi - timedelta(days=90)).isoformat(), hi.isoformat())
    acc = _get(a, "/api/agents/accounts", start=lo, end=hi).json()
    assert (acc["read_start"], acc["read_end"]) == want
    assert _get(a, "/api/ai/sessions", start=lo, end=hi).status_code == 200
    rows = _get(a, "/api/ai/sessions", start=NOW - timedelta(days=200)).json()
    assert {(r["read_start"], r["read_end"]) for r in rows} == {
        ((NOW - timedelta(days=90)).isoformat(), NOW.isoformat())
    }
    for path in PATHS:
        back = _get(a, path, start=NOW, end=NOW - timedelta(days=1))
        assert back.status_code == 400, path
    # The list says its own total before the cap, the same on every row.
    rows = _get(a, "/api/ai/sessions", start=NOW - timedelta(days=90)).json()
    assert {(r["total"], r["with_steps"]) for r in rows} == {(len(rows), len(rows))}
    # With a person, the totals count that person's sessions only.
    LakeWriter(lab["app"].state.engine._lake).write([
        _h("w-frank", NOW - timedelta(minutes=20), who="frank@example.com"),
    ])  # fmt: skip
    mine = _get(a, "/api/ai/sessions", start=NOW - timedelta(days=90), person="erin@example.com")
    assert mine.status_code == 200, mine.text
    got = mine.json()
    assert "w-frank" not in {r["session_id"] for r in got}
    assert {(r["total"], r["with_steps"]) for r in got} == {(len(got), len(got))}


def test_each_caller_reads_their_own_sources(
    lab: dict[str, Any],  # noqa: F811
    pin_now: Callable[[datetime], None],
) -> None:
    pin_now(NOW)
    LakeWriter(lab["app"].state.engine._lake).write([_h("w-hour", NOW - timedelta(minutes=30))])
    start = NOW - timedelta(days=7)
    # ana reads the Linux source only: no session, no account.
    assert [s["session_id"] for s in _get(lab["ana"], "/api/ai/sessions", start=start).json()] == []
    assert _get(lab["ana"], "/api/agents/accounts", start=start).json()["rows"] == []
    assert "w-hour" in _sessions(lab, start=start)
