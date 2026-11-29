"""MCP servers from the hooks plugin's records (`Usage.mcp`, the Inventory's MCP rows), and
the hook and telemetry record helpers other tests share."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.ai.usage import McpUse
from app.engine.duckdb import QueryScope
from app.ingest.writer import LakeWriter
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import make_lab

NOW = datetime(2026, 10, 30, tzinfo=UTC)
HOOK = "a failed tool call from the Windows plugin names the Claude account"


def _mcp(lab: dict[str, Any], days: int = 7) -> list[McpUse]:
    """The MCP servers' rows for the window (`Usage.mcp`), as the Inventory reads them."""
    rows: list[McpUse] = lab["app"].state.ai_usage.mcp(
        QueryScope(None, NOW - timedelta(days=days), NOW)
    )
    return rows


def _hook(event: str, session: str, when: str, **attr: Any) -> dict[str, Any]:
    a = {"event_name": event, "session_id": session, "tool_name": "Bash"} | attr
    return _row("claude_hooks", HOOK, "hooks", time=when, event=event, attr=a)


def _otel(event: str, session: str, when: str, who: str, **attr: Any) -> dict[str, Any]:
    a = {"event_name": event.removeprefix("claude_code."), "user_email": who,
         "session_id": session} | attr  # fmt: skip
    return _row(
        "claude_code_otel", "tool result from an MCP server", "claude",
        time=when, event=event, attr=a,
    )  # fmt: skip


def test_a_placeholder_name_is_no_mcp_server(tmp_path: Path) -> None:
    """PR 639 review: a placeholder name (`custom`) is no MCP server, so it is never an
    unreviewed one either."""
    lab = make_lab(tmp_path)
    LakeWriter(lab["app"].state.engine._lake).write([
        _hook("claude_hooks.pre_tool_use", "s-1", "2026-10-29T10:00:00+00:00",
              tool_name="mcp__custom__x", mcp_server_name="custom"),
        _hook("claude_hooks.pre_tool_use", "s-1", "2026-10-29T10:02:00+00:00",
              tool_name="mcp__notes__add", mcp_server_name="notes"),
    ])  # fmt: skip
    assert [(m.name, m.status) for m in _mcp(lab)] == [("notes", "unreviewed")]


def test_mcp_servers_tied_on_calls_keep_their_order(tmp_path: Path) -> None:
    """PR 639: servers with the same calls and people swapped places between loads. The
    old order (calls, then the people list) put z-notes (bob) before a-notes (alice);
    ties now go by name, every time."""
    lab = make_lab(tmp_path)
    LakeWriter(lab["app"].state.engine._lake).write([
        _hook("claude_hooks.pre_tool_use", "s-z", "2026-10-29T10:00:00+00:00",
              tool_name="mcp__z-notes__add", mcp_server_name="z-notes", user="bob"),
        _hook("claude_hooks.pre_tool_use", "s-a", "2026-10-29T10:01:00+00:00",
              tool_name="mcp__a-notes__add", mcp_server_name="a-notes", user="alice"),
    ])  # fmt: skip
    rows = _mcp(lab)
    assert [(m.name, m.calls, len(m.people)) for m in rows] == [
        ("a-notes", 1, 1),
        ("z-notes", 1, 1),
    ]
    for _ in range(3):
        assert [m.name for m in _mcp(lab)] == ["a-notes", "z-notes"]
