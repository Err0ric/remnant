"""AI agents and how they change (ADR-0020 rows 2 and 3).

An agent is something that acts with AI on someone's behalf:

- Claude Code for a person (telemetry, or the hooks plugin of ADR-0026), with every
  machine it ran on, newest first, each with its own last seen and events (owner,
  2026-11-03: one machine's activity showed under another's name);
- an MCP client on a machine, owned by the person whose profile holds it (MCP inventory);
- an Anthropic API key (usage reports).

Each agent has items it uses: tools, MCP servers, models. Over the last 30 days the
first 29 are its baseline. An item first used in the last 24 hours by an agent that was
active before is a change; so is an hour busier than three times its usual busiest hour
(when it usually does at least a few things an hour). A new agent is listed as new, not
as a change. Deterministic SQL over the caller's events view.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ai import flags
from app.ai.internal_tools import counted
from app.ai.people_view import tie
from app.ai.test_records import NOT_TEST
from app.ai.usage import MCP_EXPR, NO_MCP_NAMES, WHO_EXPR
from app.engine.duckdb import QueryEngine, QueryScope

BASELINE_DAYS = 30
RECENT = timedelta(hours=24)
TIMEOUT_S = 20.0
# MCP inventory client ids (scripts/endpoint) as people know them; Claude Code telemetry
# and the inventory's claude_code are one client.
CLIENT_NAMES = {
    "claude_code": "Claude Code",
    "claude_desktop": "Claude Desktop",
    "vscode": "VS Code",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
}

_CLIENT = (
    "coalesce(json_extract_string(unmapped, '$.client'),"
    " json_extract_string(unmapped, '$.attr.client'))"
)

HOOK_MCP = "json_extract_string(unmapped, '$.attr.mcp_server_name')"

# One row per (agent, item) use: kind, agent key, label, owner, machine, item kind, item.
# Each read of `events` below pins `template_id` at the top level of its WHERE (`=` or
# `IN`, ANDed): the engine then reads only the sources whose files can hold those templates,
# by their Parquet statistics (`narrow.pinned_templates`, `QueryEngine._holding`), instead
# of 30 days of every source. Written so on purpose: a pin inside parentheses or an OR is
# not one the engine can read, and the query would scan every source again.
ITEMS_SQL = f"""
WITH u AS (
  SELECT 'Claude Code' AS kind,
         'cc|' || coalesce({WHO_EXPR}, device_hostname, '?') AS agent,
         'Claude Code on ' || coalesce(device_hostname, 'unknown machine') AS label,
         {WHO_EXPR} AS owner, device_hostname AS machine,
         CASE WHEN {MCP_EXPR} IS NOT NULL THEN 'MCP server' ELSE 'Tool' END AS item_kind,
         coalesce({MCP_EXPR}, json_extract_string(unmapped, '$.attr.tool_name')) AS item,
         coalesce(time, time_observed) AS t
  FROM events WHERE template_id = 'claude_code_otel'
  UNION ALL
  SELECT 'Claude Code', 'cc|' || coalesce({WHO_EXPR}, device_hostname, '?'),
         'Claude Code on ' || coalesce(device_hostname, 'unknown machine'),
         {WHO_EXPR}, device_hostname, 'Model',
         json_extract_string(unmapped, '$.attr.model'), coalesce(time, time_observed)
  FROM events WHERE template_id = 'claude_code_otel'
    AND json_extract_string(unmapped, '$.attr.model') IS NOT NULL
  UNION ALL
  SELECT 'Claude Code', 'cc|' || coalesce({WHO_EXPR}, device_hostname, '?'),
         'Claude Code on ' || coalesce(device_hostname, 'unknown machine'),
         {WHO_EXPR}, device_hostname,
         CASE WHEN {HOOK_MCP} IS NOT NULL THEN 'MCP server' ELSE 'Tool' END,
         CASE WHEN message = 'claude_hooks.pre_tool_use'
              THEN coalesce({HOOK_MCP}, json_extract_string(unmapped, '$.attr.tool_name')) END,
         coalesce(time, time_observed)
  -- Every hook record is Claude Code use: a session start or a prompt alone makes the agent
  -- (owner, 2026-11-02); only tool calls name items.
  FROM events WHERE template_id = 'claude_hooks' AND {NOT_TEST}
  UNION ALL
  SELECT 'MCP client',
         'mcp|' || coalesce(device_hostname, '?') || '|'
           || coalesce({_CLIENT}, 'MCP client'),
         coalesce({_CLIENT}, 'MCP client') || ' on '
           || coalesce(device_hostname, 'unknown machine'),
         {WHO_EXPR}, device_hostname, 'MCP server', message, coalesce(time, time_observed)
  FROM events WHERE template_id = 'mcp_inventory'
  UNION ALL
  SELECT 'API key', 'key|' || json_extract_string(unmapped, '$.api_key_id'),
         'API key ' || json_extract_string(unmapped, '$.api_key_id'),
         CAST(NULL AS VARCHAR), CAST(NULL AS VARCHAR), 'Model',
         json_extract_string(unmapped, '$.model'), coalesce(time, time_observed)
  FROM events WHERE template_id = 'anthropic_reports' AND message = 'anthropic.usage'
    AND json_extract_string(unmapped, '$.api_key_id') IS NOT NULL
)
-- Each machine an agent ran on, from the records that machine sent.
, m AS (
  SELECT agent, machine, max(t) AS last, count(*) FILTER (WHERE t >= $recent) AS n
  FROM u WHERE machine IS NOT NULL GROUP BY 1, 2
), ms AS (
  SELECT agent,
         list([machine, CAST(last AS VARCHAR), CAST(n AS VARCHAR)] ORDER BY last DESC, machine)
           AS machines
  FROM m GROUP BY 1
), g AS (
SELECT kind, agent, any_value(label) AS label,
       list(DISTINCT owner) FILTER (WHERE owner IS NOT NULL) AS owners,
       min(t) AS first_seen, max(t) AS last_seen,
       count(*) FILTER (WHERE t >= $recent) AS recent,
       list(DISTINCT [item_kind, item]) FILTER (
         WHERE item IS NOT NULL AND lower(item) NOT IN {NO_MCP_NAMES} AND {counted("item")}
       ) AS all_items,
       list(DISTINCT [item_kind, item]) FILTER (
         WHERE item IS NOT NULL AND t < $recent AND lower(item) NOT IN {NO_MCP_NAMES}
           AND {counted("item")}
       ) AS old_items
FROM u GROUP BY 1, 2
)
SELECT g.kind, g.agent, g.label, g.owners, ms.machines, g.first_seen, g.last_seen, g.recent,
       g.all_items, g.old_items
FROM g LEFT JOIN ms ON ms.agent = g.agent
ORDER BY g.last_seen DESC
LIMIT 2000"""  # noqa: S608  # fixed SQL text

HOURLY_SQL = f"""
WITH u AS (
  SELECT 'cc|' || coalesce(nullif(actor_user_name, ''), device_hostname, '?') AS agent,
         date_trunc('hour', coalesce(time, time_observed)) AS h
  FROM events WHERE template_id = 'claude_code_otel'
  UNION ALL
  SELECT 'cc|' || coalesce(nullif(actor_user_name, ''), device_hostname, '?'),
         date_trunc('hour', coalesce(time, time_observed))
  FROM events WHERE template_id = 'claude_hooks' AND {NOT_TEST}
  UNION ALL
  SELECT 'key|' || json_extract_string(unmapped, '$.api_key_id'),
         date_trunc('hour', coalesce(time, time_observed))
  FROM events WHERE template_id = 'anthropic_reports' AND message = 'anthropic.usage'
)
SELECT agent,
       max(n) FILTER (WHERE h < $recent) AS usual,
       max(n) FILTER (WHERE h >= $recent) AS peak
FROM (SELECT agent, h, count(*) AS n FROM u WHERE agent IS NOT NULL GROUP BY 1, 2)
GROUP BY 1
LIMIT 2000"""  # noqa: S608  # fixed SQL text


@dataclass(slots=True)
class AgentMachine:
    name: str
    last_seen: str
    events_24h: int


@dataclass(slots=True)
class AgentStatus:
    kind: str
    agent: str
    label: str
    owners: list[str]
    machine: str | None  # the machine it ran on last
    first_seen: str
    last_seen: str
    events_24h: int
    state: str  # new | changed | usual
    new_items: list[dict[str, str]] = field(default_factory=list)
    usual_peak: int | None = None
    recent_peak: int | None = None
    machines: list[AgentMachine] = field(default_factory=list)  # newest first


def _iso(v: Any) -> str:
    return v.isoformat() if isinstance(v, datetime) else str(v)


def agents(engine: QueryEngine, allowed: list[str] | None, now: datetime) -> list[AgentStatus]:
    now = now.astimezone(UTC)
    recent = now - RECENT
    scope = QueryScope(allowed, now - timedelta(days=BASELINE_DAYS), now)
    params = {"recent": recent}
    rows = engine.run(ITEMS_SQL, scope, params, timeout_s=TIMEOUT_S, page=True).rows
    hourly = {
        str(a): (int(u) if u is not None else None, int(p) if p is not None else None)
        for a, u, p in engine.run(HOURLY_SQL, scope, params, timeout_s=TIMEOUT_S, page=True).rows
    }
    out = []
    for kind, agent, label, owners, machine_rows, first, last, n24, all_items, old_items in rows:
        machines = [AgentMachine(str(m), str(t), int(n or 0)) for m, t, n in (machine_rows or [])]
        machine = machines[0].name if machines else None
        label = _label(str(kind), str(agent), str(label), sorted(map(str, owners or [])), machines)
        first_t = first if isinstance(first, datetime) else datetime.fromisoformat(str(first))
        is_new = first_t.astimezone(UTC) >= recent
        old = {(str(k), str(v)) for k, v in (old_items or [])}
        fresh = [] if is_new else sorted({(str(k), str(v)) for k, v in (all_items or [])} - old)
        usual, peak = hourly.get(str(agent), (None, None))
        spike = not is_new and flags.busy_hour(usual, peak)
        state = "new" if is_new else "changed" if fresh or spike else "usual"
        out.append(
            AgentStatus(
                kind=str(kind),
                agent=str(agent),
                label=str(label),
                owners=sorted(str(o) for o in (owners or [])),
                machine=str(machine) if machine else None,
                first_seen=_iso(first),
                last_seen=_iso(last),
                events_24h=int(n24 or 0),
                state=state,
                new_items=[{"kind": k, "name": v} for k, v in fresh],
                usual_peak=usual,
                recent_peak=peak if spike else None,
                machines=machines,
            )
        )
    return sorted(out, key=lambda a: (ORDER[a.state], a.label))


ORDER = {"changed": 0, "new": 1, "usual": 2}


def _label(
    kind: str,
    agent: str,
    label: str,
    owners: list[str],
    machines: list[AgentMachine],
    hidden: bool = False,
) -> str:
    """`hidden`: the agent has owners the viewer may not see (D242)."""
    machine = machines[0].name if machines else "unknown machine"
    names = ", ".join(m.name for m in machines) or "unknown machine"
    if kind == "Claude Code" and owners:  # one per person, on every machine it ran on
        return f"Claude Code, {', '.join(owners)}: {names}"
    if kind == "Claude Code" and hidden:
        return f"Claude Code: {names}"
    if kind == "Claude Code":  # no person: one per machine
        return f"Claude Code on {names}"
    if kind == "MCP client":
        client = agent.split("|", 2)[-1]
        return f"{CLIENT_NAMES.get(client, client)} MCP setup on {machine}"
    return label


def masked(rows: list[AgentStatus]) -> list[tuple[AgentStatus, AgentStatus]]:
    """Agents for a viewer without View people in AI usage (D242), each with the agent it
    came from: no owners, a Claude Code label by its machines only ("Claude Code: WS-1"),
    and a Claude Code key by place, since the key holds the person's name. Counts stay.
    Ordered by what is shown, then by a keyed hash, never by the hidden name."""
    shown = []
    for a in rows:
        label = _label(a.kind, a.agent, a.label, [], a.machines, hidden=bool(a.owners))
        shown.append((replace(a, owners=[], label=label), a))
    shown.sort(key=lambda r: (ORDER[r[0].state], r[0].label, tie(r[1].agent)))
    return [
        (replace(a, agent=f"cc|row-{i}") if a.kind == "Claude Code" else a, orig)
        for i, (a, orig) in enumerate(shown)
    ]
