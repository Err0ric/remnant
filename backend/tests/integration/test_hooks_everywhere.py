"""Owner 2026-11-02 (first real hooks record on the test install): a person seen only through
the hooks plugin counts as Claude Code use (an agent, in the Inventory); and a session with
no record for the idle time reads "Ended (no end event)"."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ai.agents import agents
from app.ingest.writer import LakeWriter
from tests.integration.test_ai_usage import inventory, lab  # noqa: F401  # the fixture
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import NOW

HOOK = "a failed tool call from the Windows plugin names the Claude account"


def _hook(event: str, session: str, minutes: int) -> dict[str, Any]:
    attr = {
        "event_name": event, "session_id": session, "claude_account_email": "erin@example.com",
        "os_user": "erin", "tool_name": "Bash",
    }  # fmt: skip
    when = (NOW - timedelta(minutes=minutes)).isoformat()
    return _row("claude_hooks", HOOK, "claude", time=when, event=event, attr=attr)


def _erin(lab: dict[str, Any], *rows: dict[str, Any]) -> None:  # noqa: F811
    LakeWriter(lab["app"].state.engine._lake).write(list(rows))


def test_a_hooks_only_person_counts_everywhere(
    lab: dict[str, Any],  # noqa: F811
    pin_now: Callable[[datetime], None],
) -> None:
    pin_now(datetime(2026, 10, 10, 13, 0, tzinfo=UTC))  # after this file's event dates
    # The owner's case: one manual SessionStart and nothing else.
    _erin(lab, _hook("claude_hooks.session_start", "h-1", 40))
    at = datetime(2026, 10, 10, 13, 0, tzinfo=UTC)
    rows = agents(lab["app"].state.engine, None, at)
    assert any(r.agent == "cc|erin@example.com" for r in rows), rows
    listed = {(i["type"], i["key"]) for i in inventory(lab["admin"])}
    assert ("agent", "cc|erin@example.com") in listed
    assert ("claude_account", "erin@example.com") in listed


def test_a_quiet_session_reads_ended_with_no_end_event(lab: dict[str, Any]) -> None:  # noqa: F811
    _erin(
        lab,
        _hook("claude_hooks.session_start", "quiet", 300),
        _hook("claude_hooks.session_start", "done", 200),
        _hook("claude_hooks.session_end", "done", 190),
    )
    got = {s["session_id"]: s for s in lab["admin"].get("/api/ai/sessions?days=90").json()}
    # The clock is real time, weeks after the lab's records: no record for over 2 hours.
    assert got["quiet"]["state"] == "idle" and not got["quiet"]["stopped"]
    assert got["done"]["state"] == "ended"
