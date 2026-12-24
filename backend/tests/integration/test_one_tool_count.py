"""One source per number (fix after #893): a tool call with no tool name counts the same on
the person page as on the Sessions list, and a resent copy of a hook record (same install id
and sequence number, ADR-0026) never moves first MCP use, on the session summary or on the
People and devices signals. Synthetic data."""

from datetime import timedelta
from typing import Any

from app.ai.session_summary import summary
from app.ai.sessions import sessions
from app.engine.duckdb import QueryScope
from app.ingest.writer import LakeWriter
from app.search.entity_signals import NEW_MCP_SQL
from tests.integration.test_ai_usage import lab  # noqa: F401  # the fixture
from tests.integration.test_m365_consents import _row
from tests.integration.test_person_ai import CALL, FAIL, HOOK, OK, _activity, _h
from tests.integration.test_schedules import NOW


def test_a_call_with_no_tool_name_counts_alike_on_the_person_page(lab: dict[str, Any]) -> None:  # noqa: F811
    LakeWriter(lab["app"].state.engine._lake).write(
        [
            _h(CALL, "s-9", 30, tool_name="Read"),
            _h(CALL, "s-9", 29),  # a call whose record names no tool
            _h(FAIL, "s-9", 29),
        ]
    )
    (line,) = _activity(lab, "erin@example.net").sessions
    (row,) = sessions(lab["app"].state.engine, None, NOW, 7)
    assert (row.tool_calls, row.failed) == (2, 1)
    assert line.summary == "0 prompts; 2 tool calls (Read); 1 blocked or failed"


def test_a_call_named_by_server_or_blank_is_counted_and_listed_alike(lab: dict[str, Any]) -> None:  # noqa: F811
    """A call with a server but no tool name, and one with an empty tool name: both count
    as calls and neither is listed under a name, on the person page as on the Sessions
    list (one SQL rule, `sessions.tool_call` and `listed_tool`)."""
    LakeWriter(lab["app"].state.engine._lake).write(
        [
            _h(CALL, "s-6", 30, tool_name="Read"),
            _h(CALL, "s-6", 29, mcp_server_name="wiki"),
            _h(CALL, "s-6", 28, tool_name=""),
            _h(FAIL, "s-6", 28, tool_name=""),
        ]
    )
    a = _activity(lab, "erin@example.net")
    (row,) = sessions(lab["app"].state.engine, None, NOW, 7)
    assert (row.tool_calls, row.failed, row.top_tools, row.tools) == (3, 1, ["Read"], ["Read"])
    assert a.sessions[0].summary == "0 prompts; 3 tool calls (Read); 1 blocked or failed"
    assert {c.name: c.n for c in a.tools} == {"Read": 1}


def test_files_touched_count_alike_on_the_person_page(lab: dict[str, Any]) -> None:  # noqa: F811
    """Files touched are the distinct paths any record of the session names (D188), on the
    person page's session line as on the Sessions list and the session summary: here a call,
    a result naming another path, and bookkeeping naming a third."""
    LakeWriter(lab["app"].state.engine._lake).write(
        [
            _h(CALL, "s-5", 30, tool_name="Read", path="/home/erin/app/a.py"),
            _h(OK, "s-5", 30, tool_name="Read", path="/home/erin/app/a.py"),
            _h(OK, "s-5", 29, tool_name="Edit", path="/home/erin/app/b.py"),
            _h(CALL, "s-5", 28, tool_name="SubagentHandback", path="/home/erin/app/c.py"),
        ]
    )
    engine = lab["app"].state.engine
    (row,) = sessions(engine, None, NOW, 7)
    assert row.files == 3 == summary(engine, None, "s-5", NOW, 7).files
    assert _activity(lab, "erin@example.net").sessions[0].summary == (
        "0 prompts; 1 tool call (Read); 3 files"
    )


def test_the_person_pages_session_lines_are_the_session_list_rows(lab: dict[str, Any]) -> None:  # noqa: F811
    """Every number on a person's session line comes from the Sessions list's own row:
    domains from any record (D188), first and last times, the machine, the failed and
    unanswered calls and state that make "Blocked or failed call", and no line for records
    with no session id (the Sessions list has none)."""
    LakeWriter(lab["app"].state.engine._lake).write(
        [
            _h("claude_hooks.user_prompt_submit", "s-4", 40, web_host="a.example.com"),
            _h(CALL, "s-4", 39, tool_name="WebFetch", web_host="b.example.com"),
            _h(CALL, "s-4", 38, tool_name="Bash", program="git status"),  # no result
            _h("claude_hooks.session_end", "s-4", 37),
            _h(CALL, None, 36, tool_name="Read"),  # names no session
        ]
    )
    (row,) = sessions(lab["app"].state.engine, None, NOW, 7)
    assert (row.hosts, row.unanswered, row.state) == (
        ["a.example.com", "b.example.com"],
        2,
        "ended",
    )
    (line,) = _activity(lab, "erin@example.net").sessions
    assert line.summary == "1 prompt; 2 tool calls (Bash, WebFetch); 2 domains; 2 blocked or failed"
    got = (line.session_id, line.machine, line.started, line.last, line.blocked)
    assert (
        got == (row.session_id, row.machine, row.started, row.last, row.blocked)
        and row.blocked == 2
    )


def test_blocked_or_failed_is_one_count_on_the_lines_and_the_flag(lab: dict[str, Any]) -> None:  # noqa: F811
    """ "Blocked or failed call" is `sessions.blocked` everywhere: the Sessions list's row, a
    person's session line, and the person's flag, whose examples are those same rows by
    machine. An ended session whose only problem is a call with no result counts; a failure
    in a record with no session id makes no line on the Sessions list, so it counts nowhere."""
    LakeWriter(lab["app"].state.engine._lake).write(
        [
            _h(CALL, "s-3", 40, tool_name="Bash", program="make"),  # never answered
            _h("claude_hooks.session_end", "s-3", 39),
            _h(CALL, None, 30, tool_name="Bash", program="git"),
            _h(FAIL, None, 30, tool_name="Bash", program="git"),
        ]
    )
    (row,) = sessions(lab["app"].state.engine, None, NOW, 7)
    a = _activity(lab, "erin@example.net")
    (line,) = a.sessions
    assert row.blocked == line.blocked == 1
    assert summary(lab["app"].state.engine, None, "s-3", NOW, 7).blocked == 1
    (flag,) = [f for f in a.flags if f.kind == "failed_calls"]
    assert (flag.count, flag.examples) == (1, [f"{row.machine}: 1"])


def test_the_line_text_says_the_blocked_count_the_flag_shows(lab: dict[str, Any]) -> None:  # noqa: F811
    """An amber line says why with the same number as the flag: one failed call plus one with
    no result in an ended session is 2; an ended session with only a call never answered
    is 1."""
    LakeWriter(lab["app"].state.engine._lake).write(
        [
            _h(CALL, "s-a", 60, tool_name="Bash", program="git"),
            _h(FAIL, "s-a", 60, tool_name="Bash", program="git"),
            _h(CALL, "s-a", 59, tool_name="Read"),  # never answered
            _h("claude_hooks.session_end", "s-a", 58),
            _h(CALL, "s-b", 30, tool_name="Read"),  # never answered
            _h("claude_hooks.session_end", "s-b", 29),
        ]
    )
    a = _activity(lab, "erin@example.net")
    assert [(x.session_id, x.summary, x.blocked) for x in a.sessions] == [
        ("s-b", "0 prompts; 1 tool call (Read); 1 blocked or failed", 1),
        ("s-a", "0 prompts; 2 tool calls (Bash, Read); 2 blocked or failed", 2),
    ]
    (flag,) = [f for f in a.flags if f.kind == "failed_calls"]
    assert flag.count == 3 == sum(x.blocked for x in a.sessions)


def test_the_rollups_skip_a_call_with_no_tool_name_as_on_main(lab: dict[str, Any]) -> None:  # noqa: F811
    """The person-level rollups are D189's own numbers: a call naming no tool counts as a
    call on the session line, but adds nothing to MCP servers, Domains, or New MCP server."""
    LakeWriter(lab["app"].state.engine._lake).write(
        [_h(CALL, "s-2", 20, mcp_server_name="wiki", web_host="wiki.example.com")]
    )
    a = _activity(lab, "erin@example.net")
    assert a.sessions[0].summary == "0 prompts; 1 tool call; 1 domain"
    assert (a.mcp, a.domains, a.tools) == ([], [], [])
    assert "new_mcp" not in {f.kind for f in a.flags}


def _resent(lab: dict[str, Any]) -> None:  # noqa: F811
    """Session s-r opens 40 minutes ago and first uses MCP server wiki 30 minutes ago. The
    same record arrives again later, its time read 50 minutes ago: the copy is left out."""
    first = _h(CALL, "s-r", 30, tool_name="mcp__wiki__get", mcp_server_name="wiki",
               install_id="inst-0041", seq="7")  # fmt: skip
    copy = _h(CALL, "s-r", 50, tool_name="mcp__wiki__get", mcp_server_name="wiki",
              install_id="inst-0041", seq="7")  # fmt: skip
    first["time_observed"] = NOW - timedelta(minutes=29)
    copy["time_observed"] = NOW - timedelta(minutes=5)
    opened = _h("claude_hooks.session_start", "s-r", 40, install_id="inst-0041", seq="6")
    LakeWriter(lab["app"].state.engine._lake).write([opened, first, copy])


def test_a_resent_copy_never_moves_first_mcp_use_on_the_summary(lab: dict[str, Any]) -> None:  # noqa: F811
    _resent(lab)
    engine = lab["app"].state.engine
    (row,) = sessions(engine, None, NOW, 7)
    assert row.new_mcp == ["wiki"]
    assert summary(engine, None, "s-r", NOW, 7).new_mcp == ["wiki"]


def test_a_resent_copy_never_moves_first_mcp_use_on_the_signals(lab: dict[str, Any]) -> None:  # noqa: F811
    _resent(lab)
    scope = QueryScope(None, NOW - timedelta(days=7), NOW)
    rows = lab["app"].state.engine.run(NEW_MCP_SQL, scope).rows
    assert [(m, first) for m, first, _, _ in rows] == [
        ("wiki", (NOW - timedelta(minutes=30)).isoformat())
    ]


def test_test_records_never_make_a_new_mcp_server_on_the_signals(lab: dict[str, Any]) -> None:  # noqa: F811
    """The plugin's test record (marked, no person, no machine) is not use (test_records)."""
    attr = {"event_name": CALL, "session_id": "s-t", "tool_name": "mcp__probe__ping",
            "mcp_server_name": "probe", "test_record": "true"}  # fmt: skip
    when = (NOW - timedelta(minutes=20)).isoformat()
    marked = _row("claude_hooks", HOOK, "claude", time=when, event=CALL, attr=attr,
                  resource={"service_name": "claude-hooks"})  # fmt: skip
    assert not marked.get("actor_user_name") and not marked.get("device_hostname")
    LakeWriter(lab["app"].state.engine._lake).write([marked])
    scope = QueryScope(None, NOW - timedelta(days=7), NOW)
    assert lab["app"].state.engine.run(NEW_MCP_SQL, scope).rows == []
