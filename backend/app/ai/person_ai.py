"""One person's AI activity (owner, 2026-11-03; D189): what they use AI for, on one page.

Accounts (the Claude accounts the hooks plugin reported, by tier), devices, the AI services
the network saw for them, their Claude Code sessions newest first with a one-line summary,
rollups for the range (tools, files written or edited, commands by first word, web domains,
MCP servers), and flags (a personal account, blocked or failed tool calls, writes outside a
session's working folder, shell commands, an MCP server new in the range).

Metadata only, as the hooks plugin sends it: tool names, paths, hosts, program names, and
sizes. Never prompt or tool content. Deterministic SQL over the caller's own view; the
person is matched under every form of the name (`person_match`, the timeline's condition).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ai import drill, flags
from app.ai.accounts import Account
from app.ai.addresses import match_scope
from app.ai.identity import IdentityMap, key_sql, person_match
from app.ai.sessions import (
    _ONE_COPY,
    MCP_FIRST_SQL,
    _a,
    listed_tool,
    sessions,
    tool_call,
)
from app.ai.usage import _use_ctes, fact_range
from app.core.errors import ParamInvalidError
from app.engine.duckdb import QueryEngine, QueryScope

TIMEOUT_S = 20.0
MAX_ROWS = 20_000  # hook records for one person in the range; the rollups say when cut
TOP = 25  # rows per rollup
WRITE_TOOLS = frozenset({"write", "edit", "multiedit", "notebookedit"})
SHELL_TOOLS = frozenset({"bash", "powershell"})


@dataclass(slots=True)
class Count:
    name: str
    n: int


@dataclass(slots=True)
class ServiceSeen:
    service_id: str
    name: str
    events: int
    last_seen: str | None


@dataclass(slots=True)
class SessionLine:
    """One of the person's sessions: the Sessions list's own row (`sessions.sessions`), so
    every number agrees with it."""

    session_id: str
    machine: str | None
    started: str
    last: str
    summary: str
    blocked: int  # "Blocked or failed call": `sessions.blocked`, as the list's row


@dataclass(slots=True)
class Flag:
    kind: str  # personal_account | failed_calls | outside_folder | shell | new_mcp
    text: str
    count: int
    examples: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PersonAi:
    person: str
    start: str
    end: str
    accounts: list[Account] = field(default_factory=list)
    devices: list[str] = field(default_factory=list)
    services: list[ServiceSeen] = field(default_factory=list)
    sessions: list[SessionLine] = field(default_factory=list)
    tools: list[Count] = field(default_factory=list)
    files: list[Count] = field(default_factory=list)  # written or edited, by path
    commands: list[Count] = field(default_factory=list)  # by first word
    domains: list[Count] = field(default_factory=list)
    mcp: list[Count] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    cut: bool = False  # more hook records than MAX_ROWS: rollups count the first ones
    sources: list[str] = field(default_factory=list)


def _iso(v: Any) -> str | None:
    if v is None:
        return None
    return v.astimezone(UTC).isoformat() if isinstance(v, datetime) else str(v)


def _norm(path: str) -> str:
    """A path to compare by folder: forward slashes, no trailing slash, case kept except on
    Windows drive paths, which compare without case."""
    p = path.replace("\\", "/").rstrip("/")
    return p.lower() if len(p) > 1 and p[1] == ":" else p


def outside(path: str | None, cwd: str | None) -> bool:
    """True when a written path is not under the session's working folder. A relative path
    is under it; no folder reported means nothing is assumed."""
    if not path or not cwd:
        return False
    p, c = _norm(path), _norm(cwd)
    absolute = p.startswith("/") or (len(p) > 1 and p[1] == ":")
    if not absolute:
        return False
    return not (p == c or p.startswith(c + "/"))


def first_word(program: str | None) -> str | None:
    if not program:
        return None
    word = program.strip().split()[0] if program.strip() else ""
    return word.rsplit("/", 1)[-1].rsplit("\\", 1)[-1][:64] or None


def _counts(c: Counter[str]) -> list[Count]:
    return [Count(k, n) for k, n in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP]]


def hooks_sql(mine: str) -> str:
    return f"""
WITH {_ONE_COPY}
SELECT {_a("session_id")}, coalesce(time, time_observed) AS t,
       {_a("tool_name")}, {_a("mcp_server_name")}, {_a("path")}, {_a("cwd")},
       {_a("program")}, {_a("web_host")}, device_hostname,
       {tool_call()}, {listed_tool()}
FROM hooks
WHERE {mine}
ORDER BY t
LIMIT {MAX_ROWS + 1}"""  # noqa: S608  # the person condition binds its values (`person_match`)


def activity(
    engine: QueryEngine,
    allowed: list[str] | None,
    ident: IdentityMap,
    catalog_pairs: list[tuple[str, str]],
    service_names: dict[str, str],
    accounts: list[Account],
    person: str,
    now: datetime,
    days: int,
    rollup: Any = None,
    *,
    aliases: dict[str, Any],
    idle_minutes: int = 120,
) -> PersonAi:
    """`aliases`: the alias lists for the same-person test of the address match, the whole
    map's (`IdentityStore.match_aliases`), as AI usage binds them; `ident` (the caller's)
    says which names are the person's."""
    if not person.strip():
        raise ParamInvalidError("Give a person")
    keys = ident.keys_for(person)
    mine, mine_bound = person_match(ident, keys)
    end = now.astimezone(UTC)
    start = end - timedelta(days=days)
    scope = QueryScope(allowed, start, end)
    out = PersonAi(person=ident.key(person), start=start.isoformat(), end=end.isoformat())
    sources: set[str] = set()
    key_set = set(keys)

    # Accounts the plugin reported for this person (any form of the name).
    out.accounts = [a for a in accounts if a.email and ident.key(a.email) in key_set]

    # AI services the network saw for them: the same use rows as AI usage.
    org = drill.lits(ident.domains or [""])
    key_who = key_sql("who").replace("$id_org", org)
    skip, covered, after = rollup.plan(scope) if rollup is not None else ([], [], None)
    wide, lo = match_scope(scope)  # who had an address, from before the range too
    bound = {**aliases, **lo, "keys": keys}
    if covered:
        bound |= {"covered": covered, **fact_range(scope, end)}
    res = engine.run(
        # Catalog values are checked upstream.
        f"WITH {_use_ctes(catalog_pairs, bool(covered), org=org)}\n"
        "SELECT service_id, sum(n), max(last_t),"
        " list(DISTINCT machine) FILTER (WHERE machine IS NOT NULL)"
        f" FROM r WHERE list_contains($keys, {key_who})"
        " GROUP BY 1 ORDER BY 3 DESC LIMIT 100",
        wide,
        bound,
        timeout_s=TIMEOUT_S, intel=False, rollup=bool(covered), skip_days=skip or (),
        name="person_ai.services", after=after, page=True,
    )  # fmt: skip
    sources.update(res.sources)
    devices: set[str] = set()
    for sid, n, last, devs in res.rows:
        out.services.append(
            ServiceSeen(str(sid), service_names.get(str(sid), str(sid)), int(n or 0), _iso(last))
        )
        devices.update(str(d) for d in devs or [])

    # Their Claude Code records from the hooks plugin.
    hooks = engine.run(
        hooks_sql(mine),
        scope,
        mine_bound,
        timeout_s=TIMEOUT_S,
        name="person_ai.hooks",
        page=True,
    )
    sources.update(hooks.sources)
    rows = hooks.rows[:MAX_ROWS]
    out.cut = len(hooks.rows) > MAX_ROWS
    # First use of each MCP server by anyone in the range; one whose first use ever (with
    # the rollup's index) is inside the range is new (`flags.new_mcp`).
    firsts = {
        str(m): t
        for m, t, _, _ in engine.run(
            MCP_FIRST_SQL, scope, timeout_s=TIMEOUT_S, name="person_ai.mcp_first", page=True
        ).rows
    }

    tools: Counter[str] = Counter()
    files: Counter[str] = Counter()
    commands: Counter[str] = Counter()
    domains: Counter[str] = Counter()
    mcp: Counter[str] = Counter()
    away: Counter[str] = Counter()
    shell = 0
    cwd: dict[str, Any] = {}  # each session's folder: the first one reported
    for sid, _t, tool, server, path, folder, program, host, machine, call, name in rows:
        if machine:
            devices.add(str(machine))
        here = cwd.setdefault(str(sid), folder) or folder
        cwd[str(sid)] = here
        # The rollups (D189) read counted calls that name a tool (`sessions.tool_call` and
        # `listed_tool`); a call naming no tool counts only on its session line.
        if call and name:
            tools[name] += 1
            if server:
                mcp[str(server)] += 1
            low = str(tool or "").lower()
            if low in WRITE_TOOLS and path:
                files[str(path)] += 1
                if outside(str(path), here):
                    away[str(path)] += 1
            if low in SHELL_TOOLS:
                shell += 1
                word = first_word(program)
                if word:
                    commands[word] += 1
            if host:
                domains[str(host)] += 1

    # The session lines: the Sessions list's rows for this person's records.
    index = rollup.first_seen(allowed) if rollup is not None else {}
    for r in sessions(
        engine, allowed, end, days, idle_minutes, start, end, index, MAX_ROWS, mine, mine_bound
    ):
        top = f" ({', '.join(r.top_tools)})" if r.top_tools else ""
        parts = [
            f"{r.prompts} {'prompt' if r.prompts == 1 else 'prompts'}",
            f"{r.tool_calls} tool {'call' if r.tool_calls == 1 else 'calls'}{top}",
        ]
        if r.files:
            parts.append(f"{r.files} {'file' if r.files == 1 else 'files'}")
        if r.hosts:
            parts.append(f"{len(r.hosts)} {'domain' if len(r.hosts) == 1 else 'domains'}")
        if r.blocked:  # the amber line's and the flag's own number
            parts.append(f"{r.blocked} blocked or failed")
        out.sessions.append(
            SessionLine(
                r.session_id, r.machine, r.started, r.last, "; ".join(parts), r.blocked,
            )
        )  # fmt: skip

    out.tools, out.files, out.commands = _counts(tools), _counts(files), _counts(commands)
    out.domains, out.mcp = _counts(domains), _counts(mcp)
    out.devices = sorted(devices)

    # Flags.
    personal = [a for a in out.accounts if a.tier == "personal"]
    if personal:
        on = sorted({d for a in personal for d in a.devices})
        out.flags.append(
            Flag(
                "personal_account",
                "Personal Claude account on a machine sending to the company plugin",
                len(personal),
                [f"{a.email} on {', '.join(a.devices) or 'an unknown machine'}" for a in personal]
                if on else [str(a.email) for a in personal],
            )
        )  # fmt: skip
    # The session lines' own counts, with the machines they ran on as examples.
    by_machine: Counter[str] = Counter()
    for line in out.sessions:
        if line.blocked:
            by_machine[line.machine or "unknown machine"] += line.blocked
    if by_machine:
        out.flags.append(
            Flag("failed_calls", "Blocked or failed tool calls", by_machine.total(),
                 [f"{m}: {c}" for m, c in by_machine.most_common(5)])
        )  # fmt: skip
    if away:
        out.flags.append(
            Flag("outside_folder", "Writes outside the session's working folder",
                 sum(away.values()), [p for p, _ in away.most_common(5)])
        )  # fmt: skip
    if shell:
        out.flags.append(
            Flag("shell", "Shell commands", shell, [w for w, _ in commands.most_common(5)])
        )
    new = sorted(flags.new_mcp(index, {m: firsts[m] for m in mcp if m in firsts}, start))
    if new:
        out.flags.append(Flag("new_mcp", "MCP servers first used in this range", len(new), new))
    out.sources = sorted(sources)
    return out
