"""Agent sessions from the hooks plugin (ADR-0026 row 11a): each Claude Code or Cowork
session in order, from start through prompts and tool calls to stop. Deterministic SQL
over the caller's events view, so a person sees only sessions from sources they may read.
What a session touched is metadata (tool, path, host, program, sizes); prompt and tool
content appear only when the source keeps content, and never here."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ai import flags
from app.ai.internal_tools import counted, is_counted
from app.ai.test_records import NOT_TEST
from app.core.errors import NotFoundError, ParamInvalidError
from app.engine.duckdb import QueryEngine, QueryScope

TIMEOUT_S = 20.0
MAX_SESSIONS = 100
MAX_STEPS = 2000

# What kind of step a hook record is (BACKLOG P1, the session detail): derived here, at read
# time, from what the record already carries, and nowhere else; nothing is stored (P3 stays
# in the backlog). The event names are the hooks plugin's; one it does not send is "other".
STEP_TYPES = ("prompt", "tool_call", "tool_result", "file_access", "access", "other")


def has(expr: str) -> str:
    """SQL true when a field is there for step_type: not null and not empty."""
    return f"coalesce({expr}, '') <> ''"


def step_type(
    event: str,
    mcp_server: str | None,
    web_host: str | None,
    path: str | None,
    counted: bool = True,
) -> str:
    """One of STEP_TYPES. A prompt; a tool's result (failed or not); a tool call, which is
    an access when it names an MCP server or a web host, a file access when it names a
    path, and a plain tool call otherwise. A session start, a turn end, and a session end
    are "other", as is anything unknown: never a guess. Claude Code's own bookkeeping
    (`counted` false, D186) is "other" too, so the three tool call types add up to the
    session's Tool calls (fix list S3). A field is there when it is not empty; `has()` is
    the same test in SQL, for counts per type."""
    e = event.removeprefix("claude_hooks.")
    if e == "user_prompt_submit":
        return "prompt"
    if not counted:
        return "other"
    if e in ("post_tool_use", "post_tool_use_failure"):
        return "tool_result"
    if e != "pre_tool_use":
        return "other"
    if mcp_server or web_host:
        return "access"
    return "file_access" if path else "tool_call"


def _a(key: str) -> str:
    return f"json_extract_string(unmapped, '$.attr.{key}')"


# A queued batch can be sent twice when an answer is lost; the install id and sequence
# number name a record, so the copy is left out (ADR-0026 offline queue).
def one_copy(name: str = "hooks", where: str | None = None) -> str:
    """The CTE of hook records with each resent copy left out. With `where` (fixed SQL that
    every copy of a record matches alike, such as its session), only those records.
    `template_id` is pinned at the top level of the WHERE, never inside parentheses, so the
    engine reads only the sources that can hold hook records (`narrow.pinned_templates`):
    in parentheses, as `HOOKS` writes it, every source of the window was read (fix list
    item 15: the Sessions list on 30 days of a busy install)."""
    cond = f"template_id = 'claude_hooks' AND {NOT_TEST}" + (f" AND {where}" if where else "")
    return f"""{name} AS (
  SELECT * FROM events
  WHERE {cond}
  QUALIFY {_a("seq")} IS NULL OR row_number() OVER (
    PARTITION BY {_a("install_id")}, {_a("seq")} ORDER BY time_observed, event_id) = 1
)"""  # noqa: S608  # fixed SQL text


_ONE_COPY = one_copy()

# When each MCP server was first used anywhere in the range, and by whom, from the `hooks`
# CTE: the input of New MCP server on the session list, the session summary, the person
# page, and People and devices (`flags.first_ever` then drops those the rollup's index saw
# earlier). The one query: `MCP_FIRST_SQL` runs it alone.
MCP_FIRST = f"""SELECT {_a("mcp_server_name")} AS mcp, min(coalesce(time, time_observed)) AS first,
       list(DISTINCT nullif(actor_user_name, '')) FILTER (WHERE actor_user_name <> '') AS who,
       list(DISTINCT nullif(device_hostname, '')) FILTER (WHERE device_hostname <> '') AS hosts
  FROM hooks WHERE {_a("mcp_server_name")} IS NOT NULL GROUP BY 1"""  # noqa: S608  # fixed SQL text
MCP_FIRST_SQL = f"WITH {_ONE_COPY}\n{MCP_FIRST}\nORDER BY 1"


# What counts as a tool call, a failed one, and the name a call shows under in tool lists:
# the one rule of the Sessions list, the session summary, and the person page. A call with no
# tool name still counts (`counted()` is true for NULL) but is listed under no name.
def tool_call(tool: str = _a("tool_name"), message: str = "message") -> str:
    return f"({message} = 'claude_hooks.pre_tool_use' AND {counted(tool)})"


def failed_call(tool: str = _a("tool_name"), message: str = "message") -> str:
    return f"({message} = 'claude_hooks.post_tool_use_failure' AND {counted(tool)})"


def listed_tool(tool: str = _a("tool_name"), server: str = _a("mcp_server_name")) -> str:
    named = f"nullif({tool}, '') IS NOT NULL AND {counted(tool)}"
    return f"CASE WHEN {named} THEN coalesce({server}, {tool}) END"


def files_touched(path: str = _a("path")) -> str:
    """Files touched (D188): the distinct paths any record of the session names. The one
    count of the Sessions list, the session summary, and the person page's session line."""
    return f"count(DISTINCT {path}) FILTER (WHERE {path} IS NOT NULL)"


def sessions_sql(limit: int = MAX_SESSIONS, where: str | None = None) -> str:
    """The newest `limit` sessions of the window, one row each (D188). With `where` (fixed
    SQL every copy of a record matches alike, such as one person's names), only the
    sessions of those records: the person page's session lines. First MCP use still reads
    every hook record of the range."""
    rows = "hooks" if where is None else "mine"
    mine = "" if where is None else ",\n" + one_copy("mine", where)
    return f"""
WITH {_ONE_COPY}{mine},
-- Tool calls per session and tool, for the top three (D188).
tc AS (
  SELECT {_a("session_id")} AS sid, {listed_tool()} AS tool, count(*) AS n
  FROM {rows}
  WHERE {tool_call()} AND {listed_tool()} IS NOT NULL
  GROUP BY 1, 2
),
top AS (SELECT sid, list(tool ORDER BY n DESC, tool)[1:3] AS top FROM tc GROUP BY 1),
-- A session that used an MCP server for the first time has a new one (`first_used`).
mfirst AS ({MCP_FIRST}),
s AS (
SELECT {_a("session_id")} AS session_id,
       any_value(nullif(actor_user_name, '')) AS person,
       any_value(device_hostname) AS machine,
       min(coalesce(time, time_observed)) AS started,
       max(coalesce(time, time_observed)) AS last,
       count(*) FILTER (WHERE message = 'claude_hooks.user_prompt_submit') AS prompts,
       count(*) FILTER (WHERE {tool_call()}) AS tool_calls,
       list(DISTINCT {listed_tool()}) FILTER (WHERE {listed_tool()} IS NOT NULL) AS tools,
       list(DISTINCT {_a("web_host")}) FILTER (WHERE {_a("web_host")} IS NOT NULL) AS hosts,
       -- Ended: a session end, or for the first plugin (no session end event) a stop.
       bool_or(message = 'claude_hooks.session_end')
         OR (NOT bool_or({_a("plugin_variant")} IS NOT NULL)
             AND bool_or(message = 'claude_hooks.stop')) AS stopped,
       count(*) FILTER (WHERE {failed_call()}) AS failed,
       count(*) FILTER (
         WHERE message IN ('claude_hooks.post_tool_use', 'claude_hooks.post_tool_use_failure')
           AND {counted(_a("tool_name"))}
       ) AS results,
       {files_touched()} AS files,
       list(DISTINCT {_a("mcp_server_name")})
         FILTER (WHERE {_a("mcp_server_name")} IS NOT NULL) AS mcps,
       any_value(lower(nullif({_a("claude_account_email")}, ''))) AS account
FROM {rows}
WHERE {_a("session_id")} IS NOT NULL
GROUP BY 1
)
SELECT s.session_id, s.person, s.machine, s.started, s.last, s.prompts, s.tool_calls,
       s.tools, s.hosts, s.stopped, s.failed, coalesce(top.top, []) AS top,
       s.files, greatest(s.tool_calls - s.results, 0) AS unanswered,
       (SELECT list(m.mcp ORDER BY m.mcp) FROM mfirst m
        WHERE list_contains(s.mcps, m.mcp) AND m.first >= s.started) AS new_mcp,
       s.account,
       -- The window's sessions in all, and those with a prompt or a tool call, before the
       -- cap: the list says itself whether it was cut (PR 639 review).
       count(*) OVER () AS total,
       sum(CASE WHEN s.tool_calls > 0 OR s.prompts > 0 THEN 1 ELSE 0 END) OVER () AS with_steps
FROM s LEFT JOIN top ON top.sid = s.session_id
ORDER BY s.last DESC
LIMIT {int(limit)}"""  # noqa: S608  # fixed SQL text


SESSIONS_SQL = sessions_sql()

STEPS_SQL = f"""
WITH {_ONE_COPY}
SELECT coalesce(time, time_observed) AS t, message, {_a("role")}, {_a("tool_name")},
       {_a("mcp_server_name")}, {_a("mcp_tool_name")}, {_a("path")}, {_a("web_host")},
       {_a("program")}, TRY_CAST({_a("prompt_chars")} AS BIGINT),
       TRY_CAST({_a("tool_input_chars")} AS BIGINT),
       TRY_CAST({_a("tool_response_chars")} AS BIGINT), event_id,
       nullif(actor_user_name, ''), device_hostname,
       epoch(time_observed) - epoch(coalesce(time, time_observed)) AS late_s
FROM hooks
WHERE {_a("session_id")} = $session
ORDER BY t, event_id
LIMIT {MAX_STEPS}"""  # noqa: S608  # fixed SQL text; the session id is a parameter


@dataclass(slots=True)
class Session:
    session_id: str
    person: str | None
    machine: str | None
    started: str
    last: str
    prompts: int
    tool_calls: int
    tools: list[str] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)
    stopped: bool = False  # ended
    failed: int = 0  # tool calls that failed
    # ended (a stop record), idle (no record for the idle time and no stop: "Ended (no end
    # event)"), or open
    state: str = "open"
    # For the list (owner, 2026-11-03; D188): the three most used tools, files touched,
    # tool calls with no result, MCP servers first used in this session, and the Claude
    # account the plugin reported.
    top_tools: list[str] = field(default_factory=list)
    files: int = 0
    unanswered: int = 0
    new_mcp: list[str] = field(default_factory=list)
    account: str | None = None
    # The same on every row: the window's sessions, and those with a step, before the cap of
    # MAX_SESSIONS, so a list of the newest 100 can say "100 of 300".
    total: int = 0
    with_steps: int = 0
    blocked: int = 0  # `blocked()`, set by `sessions()`


@dataclass(slots=True)
class Step:
    time: str
    event: str
    role: str | None
    tool: str | None
    mcp_server: str | None
    mcp_tool: str | None
    path: str | None
    web_host: str | None
    program: str | None
    prompt_chars: int | None
    input_chars: int | None
    output_chars: int | None
    event_id: str
    late_s: int | None = None  # delivered this long after it happened, when over 5 minutes
    type: str = "other"  # step_type()
    # False for Claude Code's own bookkeeping (D186): not a tool call in any count, so never
    # a failed or unanswered call either. The same names as `counted()` in the SQL.
    counted: bool = True


@dataclass(slots=True)
class Timeline:
    session_id: str
    person: str | None
    machine: str | None
    steps: list[Step]


def _iso(v: Any) -> str:
    return v.astimezone(UTC).isoformat() if isinstance(v, datetime) else str(v)


def _state(stopped: bool, last: Any, now: datetime, idle_minutes: int) -> str:
    if stopped:
        return "ended"
    seen = last if isinstance(last, datetime) else None
    if seen is None and last is not None:
        try:
            seen = datetime.fromisoformat(str(last))
        except ValueError:
            seen = None
    if seen is not None and seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    if seen is not None and now - seen >= timedelta(minutes=idle_minutes):
        return "idle"
    return "open"


def sessions(
    engine: QueryEngine,
    allowed: list[str] | None,
    now: datetime,
    days: int,
    idle_minutes: int = 120,
    start: datetime | None = None,
    end: datetime | None = None,
    index: dict[str, datetime] | None = None,
    limit: int = MAX_SESSIONS,
    where: str | None = None,
    bound: dict[str, Any] | None = None,
) -> list[Session]:
    """`days` back from `now`, or exactly `start` to `end` (or now): the page's time.
    `index` is the AI rollup's first-seen index, for New MCP server (D283); `where` as in
    `sessions_sql`, with the values it binds in `bound` (`identity.person_match`)."""
    scope = QueryScope(
        allowed, start if start is not None else now - timedelta(days=days), end or now
    )
    rows = engine.run(sessions_sql(limit, where), scope, bound, timeout_s=TIMEOUT_S, page=True).rows
    out = [
        Session(
            str(sid),
            person,
            machine,
            _iso(started),
            _iso(last),
            int(prompts or 0),
            int(calls or 0),
            sorted(str(t) for t in (tools or [])),
            sorted(str(h) for h in (hosts or [])),
            bool(stopped),
            int(failed or 0),
            _state(bool(stopped), last, now, idle_minutes),
            [str(t) for t in (top or [])],
            int(files or 0),
            int(unanswered or 0),
            first_used(new_mcp, started, index or {}),
            str(account) if account else None,
            int(total or 0),
            int(with_steps or 0),
        )
        for (
            sid, person, machine, started, last, prompts, calls, tools, hosts, stopped, failed,
            top, files, unanswered, new_mcp, account, total, with_steps,
        ) in rows
    ]  # fmt: skip
    for r in out:
        r.blocked = blocked(r.failed, r.unanswered, r.state)
    return out


def blocked(failed: int, unanswered: int, state: str) -> int:
    """ "Blocked or failed call" (D188): failed calls, plus calls with no result once the
    session is not open (one still running may not have returned yet). The one rule of the
    Sessions list, the session summary, a person's session lines, and the person's flag."""
    return failed + (unanswered if state != "open" else 0)


def first_used(names: Any, started: Any, index: dict[str, datetime]) -> list[str]:
    """New MCP server for one session (D283): of the servers its query found first used in
    it, those the rollup's first-seen index did not see earlier (`flags.first_ever`). The
    session list and the session summary both call this."""
    at = flags.moment(started)
    return [
        str(m)
        for m in (names or [])
        if at is None or flags.is_new(flags.first_ever(index, f"mcp:{m}", at), at)
    ]


def timeline(
    engine: QueryEngine, allowed: list[str] | None, session_id: str, now: datetime, days: int
) -> Timeline:
    if not session_id or len(session_id) > 200:
        raise ParamInvalidError("Give a session id")
    scope = QueryScope(allowed, now - timedelta(days=days), now)
    rows = engine.run(
        STEPS_SQL, scope, {"session": session_id}, timeout_s=TIMEOUT_S, page=True
    ).rows
    if not rows:
        raise NotFoundError("No such session in the sources you can read")
    steps = [
        Step(
            _iso(t),
            str(msg).removeprefix("claude_hooks."),
            role,
            tool,
            srv,
            mtool,
            path,
            host,
            prog,
            pc,
            ic,
            oc,
            str(eid),
            int(late) if late is not None and late > 300 else None,
            step_type(str(msg), srv, host, path, is_counted(tool)),
            is_counted(tool),
        )
        for t, msg, role, tool, srv, mtool, path, host, prog, pc, ic, oc, eid, _, _, late in rows
    ]
    person = next((r[13] for r in rows if r[13]), None)
    machine = next((r[14] for r in rows if r[14]), None)
    return Timeline(session_id, person, machine, steps)
