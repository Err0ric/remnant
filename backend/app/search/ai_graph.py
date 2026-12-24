"""The investigator graph of AI use (ADR-0016 row 5): people, AI clients, tools and MCP
servers, destinations. Numbers come from the caller's `events` view, as `entities` says."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from app.ai import drill
from app.ai.addresses import OBS_SQL, address_ctes, address_sql, join_addr, match_scope
from app.ai.agents import CLIENT_NAMES
from app.ai.catalog import NON_USAGE, Catalog
from app.ai.identity import IdentityMap, key_sql, person_match
from app.ai.people_view import HIDDEN, tie
from app.ai.usage import (
    HOST_EXPR,
    HOST_MATCH_SQL,
    MACHINE_EXPR,
    MCP_EXPR,
    NO_MCP_NAMES,
    USE_ROW,
    WHO_EXPR,
    _use_ctes,
    catalog_values,
    fact_range,
    use_from,
)
from app.core import clock
from app.core.net import is_ip
from app.core.timing import in_context
from app.engine.ai_hosts import ANS, ONE_KIND, counted_row
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.persons import person_sql
from app.engine.sqltext import inline
from app.search.entities import TIMEOUT_S, search_sql
from app.search.entity_graph import Graph, _Builder

if TYPE_CHECKING:
    from app.ai.rollup import AiRollup


def _tool_ctes(only: str = "") -> str:
    """The AI flow's Claude Code and MCP inventory rows (CTEs `cc` and `inv`): small, by
    template. `only` is added to the WHERE of each."""
    return f"""cc AS (
  SELECT {WHO_EXPR} AS who, 'Claude Code' AS client,
         coalesce({MCP_EXPR},
                  json_extract_string(unmapped, '$.attr.tool_name')) AS tool,
         CASE WHEN message IN ('claude_code.api_request', 'claude_code.api_error')
              THEN 'api.anthropic.com' END AS dest,
         TRY_CAST(json_extract_string(unmapped, '$.attr.sensitive_total') AS BIGINT) AS sens,
         device_hostname AS machine, {MCP_EXPR} IS NOT NULL AS mcp
  FROM events WHERE template_id = 'claude_code_otel'{only}
),
inv AS (
  SELECT {WHO_EXPR} AS who,
         coalesce(json_extract_string(unmapped, '$.client'),
                  json_extract_string(unmapped, '$.attr.client'), 'MCP client') AS client,
         message AS tool, nullif(dst_endpoint_hostname, '') AS dest, 0 AS sens,
         device_hostname AS machine, true AS mcp
  FROM events WHERE template_id = 'mcp_inventory'{only}
)"""  # noqa: S608  # fixed text


# AI flow: one row per (person, client, tool, destination) with counts. Claude Code
# telemetry, the MCP inventory, and network logs matched to the AI catalog.
def ai_sql(
    pairs_sql: str, where: str, pre: str = "true", by_machine: bool = False, org: str = "$id_org"
) -> str:
    """`pre` filters events early in each branch; `{m}` in it is that branch's machine.
    `by_machine`: each row also says its machine, as a ninth column (`_by_machine`). `org`:
    the organization domains, as `address_ctes` takes them. Rows from `$start`, the range's
    start: the scope reads before it for who had an address (`match_scope`)."""
    cc_pre = pre.replace("{m}", "device_hostname") + use_from("$start")
    net_pre = pre.replace("{m}", MACHINE_EXPR)
    if pre != "true":
        # Rows that name only an address are kept when the address was this person's
        # (logon and User-ID events), so resolution below can name them (ADR-0020 row 1).
        theirs = "SELECT ip FROM addr_user WHERE list_contains($names, lower(who))"
        unnamed = f"{person_sql(WHO_EXPR)} IS NULL"  # as `netr` reads the row (D292)
        net_pre = f"(({net_pre}) OR ({unnamed} AND src_endpoint_ip IN ({theirs})))"
        # One person's rows hold part of a source's day: the line kind is the whole day's.
        net_pre += f" AND {counted_row('$start')}"
    net_pre += use_from("$start")
    # A row here is one event: its first and last time are its own (`address_ctes`).
    lookup = address_ctes(
        "netm", "pwho IS NULL OR shost IS NULL", False, org=org, first="t", last="t", own="pwho"
    )
    return f"""
WITH cat(service_id, domain) AS (VALUES {pairs_sql}),
{OBS_SQL},
{_tool_ctes(f" AND {cc_pre}")},
net AS (
  SELECT {WHO_EXPR} AS who, 'Browser or app' AS client, CAST(NULL AS VARCHAR) AS tool,
         {HOST_EXPR} AS host, 0 AS sens, nullif(src_endpoint_hostname, '') AS shost,
         nullif(src_endpoint_ip, '') AS ip, device_hostname AS dev,
         coalesce(time, time_observed) AS t, source_id, {ANS} AS ans
  FROM events
  WHERE template_id NOT IN ('claude_code_otel', 'mcp_inventory') AND {USE_ROW} AND {net_pre}
),
{HOST_MATCH_SQL.format(src="net")},
-- A DNS lookup once, from one line kind, as AI usage counts it (`usage._HOUR_ROWS`, D294).
netm AS (
  SELECT net.*, hm.service_id, {person_sql("who")} AS pwho FROM net JOIN hm USING (host)
  QUALIFY ({ONE_KIND}) AND (ans IS NULL OR row_number() OVER (
    PARTITION BY source_id, who, shost, ip, dev, host, date_trunc('second', t), ans) = 1)
),
{lookup},
netr AS (
  SELECT client, tool, sens, service_id, coalesce(pwho, addr_w.who) AS who,
         coalesce(shost, addr.rhost, {address_sql("netm.ip")}, dev) AS machine
  FROM netm {join_addr("netm", "t", "t")}
),
flow AS (
  SELECT coalesce(who, machine) AS person, who IS NOT NULL AS named, client, tool, dest, sens,
         mcp, machine FROM cc
  UNION ALL SELECT coalesce(who, machine), who IS NOT NULL, client, tool, dest, sens, mcp,
         machine
  FROM inv
  UNION ALL SELECT coalesce(who, machine), who IS NOT NULL, client, tool,
         'svc:' || service_id, sens, false, machine
  FROM netr
)
SELECT person, client, tool, dest, count(*) AS n, coalesce(sum(sens), 0) AS sens,
       bool_or(mcp) AS mcp, bool_or(named) AS named{_flow_end(where, by_machine)}
LIMIT 3000"""  # noqa: S608  # fixed text; catalog domains are checked before use


NAMES_SQL = """SELECT DISTINCT lower(trim(actor_user_name)) FROM events
WHERE nullif(trim(actor_user_name), '') IS NOT NULL LIMIT 200000"""


def person_names(
    engine: QueryEngine, scope: QueryScope, ident: IdentityMap, person: str
) -> list[str]:
    """Every logged name (lower case) that counts as this person, plus the person value
    itself for events that only carry a machine name or address."""
    keys = set(ident.keys_for(person))
    rows = engine.run(NAMES_SQL, scope, timeout_s=TIMEOUT_S, page=True).rows
    found = {str(n) for (n,) in rows if ident.key(str(n)) in keys}
    return sorted(found | keys | {person.strip().lower()})


def _flow_end(where: str, by_machine: bool) -> str:
    """The rest of the flow's SELECT after `named`: with `by_machine` the machine is a
    column and a group, so a viewer without View people in AI usage sees machines (D242)."""
    col, group = (", machine", ", 9") if by_machine else ("", "")
    return (
        f"{col}\nFROM flow\nWHERE person IS NOT NULL AND {where}\n"
        f"GROUP BY 1, 2, 3, 4{group}\nORDER BY n DESC"
    )


def _flow_select(where: str, by_machine: bool) -> str:
    return f"""
SELECT person, client, tool, dest, sum(w)::BIGINT AS n, coalesce(sum(sens), 0) AS sens,
       bool_or(mcp) AS mcp, bool_or(named) AS named{_flow_end(where, by_machine)}
LIMIT 3000"""


def ai_tools_sql(where: str, by_machine: bool = False) -> str:
    """The AI flow's Claude Code and MCP inventory rows: small, by template."""
    return f"""
WITH {_tool_ctes()},
flow AS (
  SELECT coalesce(who, machine) AS person, who IS NOT NULL AS named, client, tool, dest, sens,
         mcp, 1 AS w, machine FROM cc
  UNION ALL SELECT coalesce(who, machine), who IS NOT NULL, client, tool, dest, sens, mcp, 1,
         machine
  FROM inv
){_flow_select(where, by_machine)}"""  # noqa: S608  # fixed text


def ai_web_sql(
    pairs: list[tuple[str, str]],
    where: str,
    rollup: bool,
    by_machine: bool = False,
    org: str = "$id_org",
) -> str:
    """The AI flow's browser and app rows: the same use rows as AI usage (`_use_ctes`),
    so closed days come from the daily AI rollup instead of a scan of every event
    (owner re-time, 2026-11-01: the person graph read 30 days of DNS for each load)."""
    return f"""
WITH {_use_ctes(pairs, rollup, org=org)},
flow AS (
  SELECT coalesce(who, machine) AS person, who IS NOT NULL AS named,
         'Browser or app' AS client, CAST(NULL AS VARCHAR) AS tool,
         'svc:' || service_id AS dest, 0 AS sens, false AS mcp, n AS w, machine
  FROM r
){_flow_select(where, by_machine)}"""  # noqa: S608  # catalog domains checked in _values


def _ai_rows_rolled(
    engine: QueryEngine,
    catalog: Catalog,
    scope: QueryScope,
    where: str,
    params: dict[str, object],
    skip: list[str],
    covered: list[str],
    after: tuple[list[str], datetime] | None,
    by_machine: bool,
    org: str,
    aliases: dict[str, Any],
) -> tuple[list[Any], list[str]]:
    """The AI flow's rows with closed days from the rollup: Claude Code and MCP inventory
    from events (small, by template; `skip_days` would drop them), the rest from the
    rollup and the days it does not cover, both at once. `org` and `aliases`: Identities
    for the same-person test (`address_ctes`)."""
    wide, lo = match_scope(scope)  # who had an address, from before the range too
    hours = fact_range(scope, scope.end or clock.now())
    web_params = {**params, **aliases, **lo, "covered": covered, **hours}
    with ThreadPoolExecutor(max_workers=1) as pool:
        tools = pool.submit(
            in_context(engine.run),
            ai_tools_sql(where, by_machine),
            scope,
            params or None,
            timeout_s=TIMEOUT_S,
            name="graph.ai_tools",
            page=True,
        )
        web = engine.run(
            ai_web_sql(catalog.domain_table(), where, True, by_machine, org),
            wide,
            web_params,
            timeout_s=TIMEOUT_S,
            rollup=True,
            skip_days=skip,
            after=after,
            name="graph.ai_web",
            page=True,
        )
        found = tools.result()
    rows = sorted([*found.rows, *web.rows], key=lambda r: -int(r[4]))[:3000]
    return rows, sorted(set(found.sources) | set(web.sources))


def ai_graph(
    engine: QueryEngine,
    catalog: Catalog,
    scope: QueryScope,
    kind: Literal["user", "mcp", "service"] | None,
    value: str | None,
    ident: IdentityMap | None = None,
    rollup: AiRollup | None = None,
    names: bool = True,
    *,
    aliases: dict[str, Any],
) -> Graph:
    """People -> AI clients -> Tools and MCP servers -> Destinations (ADR-0016 row 5).
    People are merged by identity (ADR-0018). Without `names` (no View people in AI usage,
    D242) each person is a card keyed by place and labelled with the machine they used
    most (or "Hidden"), and a device card is keyed by its machine: no name in any id,
    label, or search. `aliases`: the alias lists for the same-person test of the address
    match, the whole map's (`IdentityStore.match_aliases`), as AI usage binds them."""
    ident = ident or IdentityMap()
    where = {
        None: "true",
        "user": f"list_contains($keys, {key_sql('person')})",
        "mcp": "tool = $v",
        "service": "dest = 'svc:' || $v",
    }[kind]
    params: dict[str, object] = {}
    if kind == "user" and value:
        params = {"keys": ident.keys_for(value), **ident.params()}
    elif kind:
        params["v"] = value
    # Browser and app use comes from the daily AI rollup when it has days in range, like
    # AI usage (owner re-time, 2026-11-01: the graph read 30 days of DNS on every load).
    planned = scope if scope.end is not None else replace(scope, end=clock.now())
    skip, covered, after = rollup.plan(planned) if rollup is not None else ([], [], None)
    # A machine's sign-ins name its person by key with the caller's domains (`address_ctes`).
    org = drill.lits(ident.domains or [""])
    if covered:
        rows, sources = _ai_rows_rolled(
            engine, catalog, scope, where, params, skip, covered, after, not names, org, aliases
        )
    else:
        wide, lo = match_scope(scope)  # who had an address, from before the range too
        pre = "true"
        if kind == "user" and value:
            # Their raw names come from a cheap distinct scan, so each branch keeps only
            # their events before any host parsing; the exact key test in `where` applies.
            pre = "list_contains($names, lower(coalesce(" + WHO_EXPR + ", {m})))"
            params["names"] = person_names(engine, wide, ident, value)
        result = engine.run(
            ai_sql(catalog_values(catalog.domain_table()), where, pre, not names, org),
            wide,
            {**params, **aliases, **lo},
            timeout_s=TIMEOUT_S,
            name="graph.ai_flow",
            page=True,
        )
        rows, sources = result.rows, result.sources
    seen_email: dict[str, bool] = {}
    raw_names: dict[str, set[str]] = {}
    named_keys: dict[str, bool] = {}  # person cards that a logged person name produced
    services = {s.id: s for s in catalog.services()}
    rules = catalog.mcp_rules()
    domains = sorted(catalog.domain_table(), key=lambda p: -len(p[1]))

    def as_service(host: str) -> str:
        """A raw destination host that is a catalog service becomes that service's card."""
        h = host.lower().rstrip(".")
        for sid, dom in domains:
            if h == dom or h.endswith("." + dom):
                hit = services.get(sid)
                return host if hit is not None and hit.kind == NON_USAGE else f"svc:{sid}"
        return host

    def ai_use(dest: Any) -> bool:
        """A vendor tag on another site is not AI use."""
        hit = services.get(str(dest)[4:]) if dest and str(dest).startswith("svc:") else None
        return hit is None or hit.kind != NON_USAGE

    rows = [r for r in rows if ai_use(r[3])]
    b = _Builder(["People", "AI clients", "Tools and MCP servers", "Destinations"])
    places = None if names else _places(rows, ident, b)
    for person, client, tool, dest, n, sens, mcp, named, *_machine in rows:
        n, sens = int(n), int(sens or 0)
        if places is not None:
            p = places.card(b, str(person), bool(named), n)
        else:
            pkey = ident.key(str(person))
            seen_email[pkey] = seen_email.get(pkey, False) or ident.org_email(str(person))
            raw_names.setdefault(pkey, set()).add(str(person))
            p = b.card(0, pkey, pkey, n)
            named_keys[pkey] = named_keys.get(pkey, False) or bool(named)
        cname = CLIENT_NAMES.get(str(client), str(client))
        c = b.card(1, cname.lower(), cname, n)
        b.edge(p, c, n)
        last = c
        if tool and str(tool).lower() not in NO_MCP_NAMES:
            t = b.card(2, str(tool), str(tool), n)
            if mcp:
                b.cards[t].group = "MCP servers"
            elif not b.cards[t].group:
                b.cards[t].group = "Built-in tools"
            status = catalog.mcp_status(str(tool), rules)
            if status == "not_approved" and "Not approved" not in b.cards[t].badges:
                b.cards[t].badges.append("Not approved")
            b.edge(c, t, n)
            last = t
        if dest:
            d = str(dest) if str(dest).startswith("svc:") else as_service(str(dest))
            label, sub, refused = d, "", False
            if d.startswith("svc:"):
                svc = services.get(d[4:])
                label = svc.name if svc else d[4:]
                sub = svc.vendor if svc else "AI service"
                refused = bool(svc and svc.status == "not_approved")
            dcard = b.card(3, d, label, n)
            b.cards[dcard].group = "AI services" if d.startswith("svc:") else "Other hosts"
            b.cards[dcard].sublabel = sub
            if refused and "Not approved" not in b.cards[dcard].badges:
                b.cards[dcard].badges.append("Not approved")
            b.cards[dcard].search_sql = (
                search_sql(f"dst_endpoint_hostname = {drill.lit(d)}")
                if not d.startswith("svc:")
                else None
            )
            b.edge(last, dcard, n)
        if sens:
            for cid in (p, c, last):
                if "Sensitive data" not in b.cards[cid].badges:
                    b.cards[cid].badges.append("Sensitive data")
    if places is not None:
        places.finish(b)
    for pkey, raw in raw_names.items():
        card = b.cards[f"0:{pkey}"]
        card.label = ident.display(pkey, seen_email[pkey])
        if len(raw) > 1:
            card.sublabel = f"{len(raw)} names"
        elif is_ip(pkey):
            card.sublabel = "No user name in these logs"
        # A device or address with no person named is shown apart, never as a person
        # (owner, 2026-10-22): addresses, then machine names, each in their own group.
        card.group = (
            "People"
            if named_keys.get(pkey)
            else "Addresses"
            if is_ip(pkey)
            else "Devices not matched to a person"
        )
        card.search_sql = search_sql(
            f"({inline(*person_match(ident, ident.keys_for(pkey)))} OR device_hostname IN"
            f" ({', '.join(drill.lit(r) for r in sorted(raw))}))"
        )
    return b.build("ai", sources)


class _Places:
    """Lane 0 of the AI flow for a viewer without View people in AI usage (D242): each
    person a card keyed `row-N` and labelled with the machine they used most (or
    "Hidden"), ordered by what is shown and then a keyed hash, never by the name; each
    device or address with no person a card keyed by itself."""

    def __init__(self, people: dict[str, tuple[str, list[str]]], ident: IdentityMap) -> None:
        self.people = people  # person key -> (card key, their machines, busiest first)
        self.ident = ident
        self.devices: set[str] = set()

    def card(self, b: _Builder, person: str, named: bool, n: int) -> str:
        if named:
            key, machines = self.people[self.ident.key(person)]
            return b.card(0, key, machines[0] if machines else HIDDEN, n)
        self.devices.add(person)
        return b.card(0, f"m:{person}", person, n)

    def finish(self, b: _Builder) -> None:
        for key, machines in self.people.values():
            card = b.cards[f"0:{key}"]
            card.group = "People"
            card.search_sql = _machines_sql(machines) if machines else None
        for device in self.devices:
            card = b.cards[f"0:m:{device}"]
            card.sublabel = "No user name in these logs" if is_ip(device) else ""
            card.group = "Addresses" if is_ip(device) else "Devices not matched to a person"
            card.search_sql = _machines_sql([device])


def _places(rows: list[Any], ident: IdentityMap, b: _Builder) -> _Places:
    """Each person's machines by events, and their card key by place (see `_Places`).
    The person cards are made here, in that order, so cards that tie keep it."""
    used: dict[str, dict[str, int]] = {}
    total: dict[str, int] = {}
    for person, _c, _t, _d, n, _s, _m, named, machine in rows:
        if named:
            pkey = ident.key(str(person))
            on = used.setdefault(pkey, {})
            total[pkey] = total.get(pkey, 0) + int(n)
            if machine:
                on[str(machine)] = on.get(str(machine), 0) + int(n)
    ranked = sorted(
        ((pkey, sorted(on, key=lambda m: (-on[m], m))) for pkey, on in used.items()),
        key=lambda r: (-total[r[0]], r[1][0] if r[1] else HIDDEN, tie(r[0])),
    )
    people = {pkey: (f"row-{i}", machines) for i, (pkey, machines) in enumerate(ranked)}
    for key, machines in people.values():
        b.card(0, key, machines[0] if machines else HIDDEN, 0)
    return _Places(people, ident)


def _machines_sql(machines: list[str]) -> str:
    """Search for the events of these machines or addresses, by no person's name."""
    lits = ", ".join(drill.lit(m) for m in sorted(machines))
    return search_sql(
        f"(device_hostname IN ({lits}) OR src_endpoint_hostname IN ({lits})"
        f" OR src_endpoint_ip IN ({lits}))"
    )
