"""AI usage numbers (ADR-0015 rows 2, 6, 8): server-built SQL over the caller's events view.

Every query here is fixed text plus catalog domains (each checked against a strict
domain pattern before it is written into SQL) and runs through the engine and its guard
like any other, so people see only sources they may read.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.ai import flags
from app.ai.addresses import ORG, PERSON, address_ctes, address_sql, join_addr, match_scope
from app.ai.catalog import DOMAIN, NON_USAGE, Catalog, Service, Status
from app.ai.drill import EVENT_COLUMNS, columns
from app.ai.identity import IdentityMap
from app.ai.test_records import HOOKS
from app.core import clock
from app.core.ids import BROWSER_TEMPLATE
from app.engine.ai_hosts import ANS, JSON_HOST, JSON_KEYS, NOT_ONWARD, ONE_KIND, counted_row
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.persons import person_sql
from app.templates.validator import Template

TIMEOUT_S = 20.0
NO_MCP_NAMES = ("", "custom", "mcp_tool", "third-party")

# The host DNS, proxy, and firewall templates leave in `unmapped` (a macro, `ai_hosts`).
_JSON_HOST = JSON_HOST
# DNS Activity rows whose question name is not in `unmapped`: Windows DNS, Unbound, and
# PowerDNS map it to `message`, and a mapped field leaves `unmapped`. Read after the JSON,
# so a resolver shape that keeps the name in `unmapped` and other text in `message` still
# gives the name.
DNS_NAME = "(CASE WHEN class_uid = 4003 THEN nullif(message, '') END)"
_CANDIDATES = ("nullif(dst_endpoint_hostname, '')", _JSON_HOST, DNS_NAME)
# The destination host of an event, from the column or the fields DNS, proxy, and
# firewall templates leave in unmapped, with any URL scheme, path, and port removed. A
# plain host name in the column (the usual case) or a plain DNS name skips the regex.
_SLOW_HOST = (
    "rtrim(lower(regexp_extract(coalesce(" + ", ".join(_CANDIDATES) + "),"
    " '^(?:[A-Za-z][A-Za-z0-9+.-]*://)?([^/:?#\\s]+)', 1)), '.')"
)
HOST_EXPR = (
    "(CASE WHEN nullif(dst_endpoint_hostname, '') IS NOT NULL"
    " AND strpos(dst_endpoint_hostname, '/') = 0 AND strpos(dst_endpoint_hostname, ':') = 0"
    " THEN rtrim(lower(dst_endpoint_hostname), '.')"
    # A plain DNS question name in `message`, with no host in the JSON: no regex.
    " WHEN nullif(dst_endpoint_hostname, '') IS NULL AND class_uid = 4003"
    " AND nullif(message, '') IS NOT NULL AND strpos(message, '/') = 0"
    " AND strpos(message, ':') = 0 AND strpos(message, ' ') = 0"
    " AND " + _JSON_HOST + " IS NULL THEN rtrim(lower(message), '.')"
    " ELSE " + _SLOW_HOST + " END)"
)
# Hosts are matched to catalog domains once per distinct host (longest domain wins), then
# events join that small table by exact host: far cheaper than matching every event.
HOST_MATCH_SQL = """hosts AS (SELECT DISTINCT host FROM {src} WHERE host IS NOT NULL),
hm AS (
  SELECT host, arg_max(service_id, length(domain)) AS service_id
  FROM hosts JOIN cat ON host = domain OR ends_with(host, '.' || domain)
  GROUP BY host
)"""
WHO_EXPR = "nullif(actor_user_name, '')"
MACHINE_EXPR = (
    f"coalesce(nullif(src_endpoint_hostname, ''), {address_sql('src_endpoint_ip')},"
    " device_hostname)"
)
MCP_EXPR = (
    "coalesce(json_extract_string(unmapped, '$.attr.mcp_server_name'),"
    " json_extract_string(unmapped, '$.mcp_server_name'))"
)


@dataclass(slots=True)
class ServiceUse:
    service: Service
    events: int
    people: list[str]  # the names seen, in order; counted by `identity.people`
    machines: int
    first_seen: str | None
    last_seen: str | None
    top_machines: list[str] = field(default_factory=list)


@dataclass(slots=True)
class McpUse:
    name: str
    status: Status
    calls: int
    people: list[str]  # the names seen; counted by `identity.people`
    machines: int
    installs: int
    clients: list[str]
    first_seen: str | None
    last_seen: str | None
    sources: list[str]


def _values(pairs: list[tuple[str, str]]) -> str:
    rows = []
    for sid, domain in pairs:
        if not DOMAIN.fullmatch(domain) or not sid.replace("_", "").isalnum():
            continue  # never written into SQL unless it is a plain id and domain
        rows.append(f"('{sid}', '{domain}')")
    return ", ".join(rows) or "('none', 'none.invalid')"


# Public name for other server-built SQL (the investigator's AI flow) that needs the list.
catalog_values = _values


# Rows that can name a host, cheap columns first. `unmapped` is read only outside Identity
# and Access Management events (class 3xxx: sign-ins, whose `unmapped` is large and never
# holds a web, DNS, or firewall destination); a sign-in with a destination host in its
# column is still read.
# The browser extension's records are left out by template (ADR-0056 row 6): a visit is
# the browser's own report, kept apart, never counted again as network use, and never
# standing in for network evidence (a forged row raises no AI watch alert, T97).
NOT_BROWSER = f"template_id IS DISTINCT FROM '{BROWSER_TEMPLATE}'"
# A row that can count as AI use: not the browser extension's, and never a DNS server's
# own onward query (D294; `ai_hosts.dns_line`).
USE_ROW = f"({NOT_BROWSER} AND {NOT_ONWARD})"
_NOT_IAM = "coalesce(class_uid NOT BETWEEN 3000 AND 3999, true)"
_NAMES_HOST = (
    "(nullif(dst_endpoint_hostname, '') IS NOT NULL OR " + DNS_NAME + " IS NOT NULL"
    " OR (" + _NOT_IAM + " AND " + _JSON_HOST + " IS NOT NULL))"
)
_ANY_HOST = f"({USE_ROW} AND {_NAMES_HOST})"
_KEYED = ("json", "kv", "cef", "leef")  # payloads whose keys pass to `unmapped` as they come
_GROUP = re.compile(r"\(\?P<([A-Za-z_][A-Za-z0-9_]*)>")


def names_a_host(t: Template) -> bool:
    """`_NAMES_HOST` read from a template, not its rows: whether its rows can name a host
    AI usage reads. It maps `dst_endpoint_hostname`; it can write DNS Activity (the
    question name); or it can write a row that is not a sign-in (class 3xxx; `class_by`
    and `lookup` classes included) and leave one of `json_host`'s keys in `unmapped`: any
    key of a keyed feed (CEF, LEEF, JSON, key=value), whose keys the template does not
    list, or a regex group, CSV column, or XML field of that name."""
    m = t.mapping
    if "dst_endpoint_hostname" in m.fields or m.can_write(4003):
        return True
    classes = {m.class_uid, *(m.class_by.values.values() if m.class_by else ())}
    if m.lookup is None and all(3000 <= c < 4000 for c in classes):
        return False  # sign-ins only: `_NAMES_HOST` never reads their `unmapped`
    p = t.payload
    if p.format in _KEYED:
        return True
    names: set[str] = set()
    if p.regex is not None:
        names = {g for pattern in p.regex.patterns for g in _GROUP.findall(pattern)}
    elif p.csv is not None:
        names = set(p.csv.columns)
    elif p.xml is not None:
        names = set(p.xml.fields)
    return bool(names & set(JSON_KEYS))


# The distinct hosts to match to the catalog: every query that joins them reads its rows
# by `_ANY_HOST` again, so the list leaves `USE_ROW` out (shorter SQL, the same answer).
_HOST_ROW = f"({NOT_BROWSER} AND {_NAMES_HOST})"
# Events reduced to one row per service, person, machine, address, and hour (F46). The
# daily AI rollup (ADR-0035 Part 1) stores exactly these rows per source and closed day.
# A DNS row's `n` is its lookups (D294): distinct names and seconds for the one client
# the group holds, from one line kind (`ans`, then `ONE_KIND`); other rows count events.
# The FILTER keeps the distinct set to DNS rows (a CASE alone still built it for every row).
N_EXPR = (
    "CASE WHEN ans IS NULL THEN count(*)"
    " ELSE count(DISTINCT (hm.host, date_trunc('second', coalesce(time, time_observed))))"
    " FILTER (WHERE class_uid = 4003) END"
)
_HOUR_ROWS = f"""{WHO_EXPR} AS who0, nullif(src_endpoint_hostname, '') AS shost,
         nullif(src_endpoint_ip, '') AS ip, device_hostname AS dev,
         date_trunc('hour', coalesce(time, time_observed)) AS t, {ANS} AS ans,
         {N_EXPR} AS n, min(coalesce(time, time_observed)) AS first_t,
         max(coalesce(time, time_observed)) AS last_t"""
_USE_COLS = "who0, shost, ip, dev, t, n, first_t, last_t"


# The records a Logs link opens for a count (D294): DNS records of the line kind the count
# read for that source and day, in the Logs range. Two records of one lookup in one second
# are one lookup and two records.
LINK_ROW = counted_row("{{start}}", "{{end}}")

# The address page's AI services (P4): only rows from one address, a bound placeholder.
FROM_IP = "src_endpoint_ip = {{ip}}"


def _match_ctes(pairs: list[tuple[str, str]], only: str = "") -> str:
    """Catalog domains, the distinct hosts of the events `where` selects, and which
    service each host is. `only` is a fixed condition from this module (FROM_IP)."""
    return f"""cat(service_id, domain) AS (VALUES {_values(pairs)}),
hosts AS (
  SELECT DISTINCT {HOST_EXPR} AS host FROM events
  WHERE {_HOST_ROW}{only}
),
hm AS (
  SELECT host, arg_max(service_id, length(domain)) AS service_id
  FROM hosts JOIN cat ON host = domain OR ends_with(host, '.' || domain)
  WHERE host IS NOT NULL
  GROUP BY host
)"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


def rollup_build_sql(pairs: list[tuple[str, str]]) -> str:
    """One source's closed day as rollup rows, with the source's classification as the
    events had it (ADR-0035 row 4)."""
    return f"""
WITH {_match_ctes(pairs)}
SELECT source_id, classification, service_id, {_USE_COLS} FROM (
  SELECT source_id, classification, hm.service_id, {_HOUR_ROWS}
  FROM events JOIN hm ON {HOST_EXPR} = hm.host
  WHERE {_ANY_HOST}
  GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9
  QUALIFY {ONE_KIND}
)
LIMIT 1000000"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


def first_services_sql(pairs: list[tuple[str, str]]) -> str:
    """When each service was first seen in the events in scope: for a closed day too large
    for the rollup, so the first-seen index still has it (F63)."""
    return f"""
WITH {_match_ctes(pairs)}
SELECT hm.service_id, min(coalesce(time, time_observed)) AS first_t
FROM events JOIN hm ON {HOST_EXPR} = hm.host
WHERE {_ANY_HOST}
GROUP BY 1
LIMIT 5000"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


def use_from(lo: str) -> str:
    """Rows from the range's start, `lo` (fixed text: the bound `$start`, or `{{start}}` in
    Search): a query that matches addresses to people reads `LOOK_BACK` before its range
    for who had an address (`addresses.match_scope`) and counts use only in the range."""
    return f" AND coalesce(time, time_observed) >= {lo}"


def _use_ctes(
    pairs: list[tuple[str, str]],
    rollup: bool,
    only: str = "",
    org: str = "$id_org",
    whole_day: bool = False,
    detail: bool = False,
    lo: str = "$start",
) -> str:
    """Events reduced to service, person, machine, address, and hour, with rows that name
    only an address given the person and machine that had it at the time, from logon and
    User-ID events (ADR-0020 row 1). Ends in `r`, one row per service, person, machine,
    and hour. A machine, service, or built-in account is no person (`person_sql`, D292):
    its row is read as one with no name, so it is the person's who had its address at the
    time, or counts for its machine.

    The person behind an address is named only when one person held it from the row's
    first event to its last (ADR-0048 C1, T5; `address_ctes`). `rm` is `r` with how each
    row's person was found: `level` (attributed, possible, none), `how` (row: the row's
    own user; else the kind of the match), and the match's columns as `addr_w` has them.
    A possible row has no `who`, so nothing counts it as a person (C6, D115); its machine
    counts as a device. With `detail`, `rm` also has the match's source and end (`msrc`,
    `mstop`: `address_ctes`), for AI usage Activity only.

    Shaped for memory (install finding F46): hosts are matched to the catalog once per
    distinct host, events are reduced to one row per service, person, machine, address,
    and hour before anything else, and the address lookup joins that small result. No
    step holds a row per event, so a week of busy DNS fits a small per-query budget.

    With `rollup`, the days listed in `$covered` ("source|YYYY-MM-DD") come from the daily
    AI rollup and only the rest is read from events (ADR-0035 rows 3 and 8). The engine
    leaves those days' files out of `events` altogether (`skip_days`), so closed days are
    never scanned again, not even to be filtered out (F63). `org`: the organization
    domains a machine's sign-ins are keyed with (`address_ctes`). `lo`: where use rows
    start (`use_from`; empty: wherever the scope starts)."""
    from_rollup = (
        """
  UNION ALL
  SELECT service_id, source_id, who0, shost, ip, dev, t, NULL, n, first_t, last_t FROM ai_rollup
  WHERE (source_id || '|' || strftime(t, '%Y-%m-%d')) IN (SELECT unnest($covered))
    AND t >= $fact_lo AND t <= $fact_hi
  UNION ALL
  SELECT service_id, source_id, who0, shost, ip, dev, t, NULL, n, first_t, last_t FROM ai_today
  WHERE (source_id || '|' || label) IN (SELECT unnest($covered))
    AND t >= $fact_lo AND t <= $fact_hi"""
        if rollup
        else ""
    )
    # One address's rows hold part of its source's day: the line kind is the whole day's.
    day = f" AND {counted_row(lo or None)}" if whole_day else ""
    only = (use_from(lo) if lo else "") + only
    return f"""{_match_ctes(pairs, only)},
hj AS (
  SELECT hm.service_id, source_id, {_HOUR_ROWS}
  FROM events JOIN hm ON {HOST_EXPR} = hm.host
  WHERE {_ANY_HOST}{only}{day}
  GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
  QUALIFY {ONE_KIND}{from_rollup}
),
-- Names that are no person's (D292), tested once per name, not once per row: a busy
-- month has hundreds of names and hundreds of thousands of rows.
np AS (
  SELECT who0 AS w FROM (SELECT DISTINCT who0 FROM hj)
  WHERE who0 IS NOT NULL AND {person_sql("who0")} IS NULL
),
hp AS (
  SELECT * REPLACE (CASE WHEN who0 IN (SELECT w FROM np) THEN NULL ELSE who0 END AS who0,
                    {address_sql("ip")} AS ip)  -- a loopback address is no address (D293)
  FROM hj
),
{
        address_ctes(
            "hp", "who0 IS NULL OR shost IS NULL", kept=rollup, org=org, own="who0", detail=detail
        )
    },
rm AS (
  SELECT service_id, hp.source_id, n, first_t, last_t, hp.t, coalesce(who0, addr_w.who) AS who,
         coalesce(shost, addr.rhost, hp.ip, dev) AS machine, hp.ip AS ip,
         CASE WHEN who0 IS NULL THEN coalesce(level, 'none') ELSE 'attributed' END AS level,
         CASE WHEN who0 IS NULL THEN how ELSE 'row' END AS how,
         mat, mcapped, mnames, mcount, mwhy, mdev{", msrc, mstop" if detail else ""}
  FROM hp {join_addr("hp")}
),
r AS (SELECT service_id, source_id, n, first_t, last_t, t, who, machine, ip FROM rm)"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


# The page fills these with the window's bounds (ADR-0039); AI use is counted by hour.
_DRILL_BOUNDS = "t >= TIMESTAMPTZ '{from}' AND t < TIMESTAMPTZ '{to}'"
_DRILL_SELECT = {
    # One row per service: what the services card and a chart day count.
    "services": (
        f"SELECT service_id, sum(n)::BIGINT AS events, count(DISTINCT {PERSON}) AS people,\n"
        "       count(DISTINCT machine) AS devices, min(first_t) AS first_seen,"
        " max(last_t) AS last_seen\nFROM u\nWHERE {bounds}\nGROUP BY 1 ORDER BY events DESC, 1"
    ),
    # One row per person, with the names they were seen under: the people card.
    "people": (
        f"SELECT {PERSON} AS person, list(DISTINCT who ORDER BY who) AS names,\n"
        "       list(DISTINCT service_id ORDER BY service_id) AS services,\n"
        "       sum(n)::BIGINT AS events, max(last_t) AS last_seen\nFROM u\n"
        f"WHERE {PERSON} IS NOT NULL AND {{bounds}}\nGROUP BY 1 ORDER BY events DESC, 1"
    ),
    # Devices seen with no person in the window: the people card's "more devices" line.
    "devices": (
        "SELECT machine AS device, list(DISTINCT service_id ORDER BY service_id) AS services,\n"
        "       sum(n)::BIGINT AS events, max(last_t) AS last_seen\nFROM u\n"
        "WHERE machine IS NOT NULL AND {bounds}\nGROUP BY 1\nHAVING count(who) = 0\n"
        "ORDER BY events DESC, 1"
    ),
}


def drill_pairs(table: list[tuple[str, str]], ids: set[str]) -> list[tuple[str, str]]:
    """The catalog rows a drill needs: the services' own domains, and any more specific
    domain of another service under them (it takes the match, as in the full catalog)."""
    mine = [d for sid, d in table if sid in ids]
    return [(sid, d) for sid, d in table if sid in ids or any(d.endswith("." + m) for m in mine)]


def drill_sql(table: list[tuple[str, str]], ids: set[str], kind: str) -> str:
    """Search SQL for an AI Watch number (ADR-0039): the same use rows as the card, read
    from events (Search has no rollup), for these services only so the query stays
    readable. Copilot's conversations are among its rows as they are among the card's."""
    wanted = "[" + ", ".join("'" + i.replace("'", "''") + "'" for i in sorted(ids)) + "]"
    bounds = f"list_contains({wanted}, service_id) AND {_DRILL_BOUNDS}"
    select = _DRILL_SELECT[kind].replace("{bounds}", bounds)
    # `u`: the use rows the numbers count (`Usage.days`), Copilot's conversations included.
    more = f" UNION ALL {COPILOT_USE}" if COPILOT in ids else ""
    use = _use_ctes(drill_pairs(table, ids), False, org=ORG, lo="").strip()
    return f"WITH {use},\nu AS (SELECT * FROM r{more})\n{select}"  # noqa: S608  # fixed SQL text


def events_sql(table: list[tuple[str, str]], service_id: str, ip: str, named: bool = True) -> str:
    """Logs SQL for the events one address counted toward one AI service (the address
    page, P4): the rows `answer_sql(from_ip=True)` counts for it, one per event (for DNS,
    the records of the line kind it counts, `LINK_ROW`: two in one second are one lookup). Logs
    takes SQL text, so the address is written in as a quoted literal, as every entity
    handoff to Logs is: only a parsed address without a scope id, quotes doubled anyway;
    `service_id` only as a plain catalog id. The guard still checks the result. Not
    `named`, the rows show no person column (`drill.columns`)."""
    if "%" in ip:
        raise ValueError("an address with a scope id")
    lit = "'" + str(ipaddress.ip_address(ip)).replace("'", "''") + "'"
    if not service_id.replace("_", "").isalnum():
        raise ValueError("not a catalog service id")
    only = f" AND src_endpoint_ip = {lit}"
    return f"""WITH {_match_ctes(drill_pairs(table, {service_id}), only)}
SELECT {columns(EVENT_COLUMNS, named)}
FROM events JOIN hm ON {HOST_EXPR} = hm.host
WHERE {_ANY_HOST}{only} AND hm.service_id = '{service_id}'
  AND {LINK_ROW}
ORDER BY coalesce(time, time_observed) DESC"""  # noqa: S608  # checked above


def services_sql(pairs: list[tuple[str, str]], rollup: bool = False) -> str:
    """Use per service (see `_use_ctes`)."""
    return f"""
WITH {_use_ctes(pairs, rollup)}
SELECT service_id, sum(n)::BIGINT AS events,
       list(DISTINCT who ORDER BY who) FILTER (WHERE who IS NOT NULL) AS people,
       count(DISTINCT machine) AS machines, min(first_t) AS first_seen,
       max(last_t) AS last_seen,
       list_slice(list(DISTINCT machine ORDER BY machine) FILTER (WHERE machine IS NOT NULL), 1, 5)
FROM r
-- Ties by id, so the 500 kept and their order are the same on every load (fix list S6).
GROUP BY 1 ORDER BY 2 DESC, 1
LIMIT 500"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


def _name(text: str) -> str:
    """A catalog name as a SQL string literal: printable characters only, quotes doubled."""
    return "'" + "".join(c for c in text if c.isprintable())[:80].replace("'", "''") + "'"


def answer_sql(services: Sequence[Any], from_ip: bool = False) -> str:
    """AI services in use, for the query library's "Which AI services are people using?"
    (fix list 2026-11-16 item 20): the use rows the AI usage Services list counts
    (`_use_ctes`, every source that names a destination host), from events, with the
    catalog's names (columns named as the page names them: events, people, machines),
    non-usage hosts left out as the page leaves them out, and the sources
    each service was seen in; one row per service id, as the page lists them, so two
    services with one name stay two rows. `services` are catalog entries (`Service` or the shipped
    `ServiceDef`). People are counted by person (`PERSON`, D205), as the pages count
    them. With `from_ip`, only the rows whose source address is `{{ip}}` (P4)."""
    pairs = [(s.id, d) for s in services for d in s.domains]
    names = ", ".join(
        f"('{s.id}', {_name(s.name)})"
        for s in services
        if s.kind != NON_USAGE and s.id.replace("_", "").isalnum()
    )
    only = f" AND {FROM_IP}" if from_ip else ""
    return f"""WITH {_use_ctes(pairs, False, only, ORG, from_ip, lo="{{start}}").strip()},
names(service_id, service) AS (VALUES {names or "('none', 'none')"})
SELECT any_value(names.service) AS service, sum(n)::BIGINT AS events,
       count(DISTINCT {PERSON}) AS people, count(DISTINCT machine) AS machines,
       max(last_t) AS last_seen,
       array_to_string(list(DISTINCT r.source_id ORDER BY r.source_id), ', ') AS sources,
       r.service_id
FROM r JOIN names ON r.service_id = names.service_id
GROUP BY r.service_id
ORDER BY events DESC, r.service_id"""  # noqa: S608  # fixed SQL text; domains checked, names quoted


DAILY_ROWS = 500_000  # rows `daily_sql` returns at most; a caller at it says it may undercount


def daily_sql(pairs: list[tuple[str, str]], rollup: bool = False) -> str:
    """Use per service, person, machine, and UTC day: what AI Watch's cards and 30-day
    chart are counted from (ADR-0035 rows 10, 12). Person and machine stay apart, so a
    count never adds people and devices together (owner, 2026-10-22). `period` says which
    window the hour falls in: 2 from `$cur`, 1 from `$prev`, else 0, so the cards can count
    a rolling 24 hours that does not start at midnight (D221)."""
    return f"""
WITH {_use_ctes(pairs, rollup)}
SELECT service_id, who, machine, CAST(timezone($tz, t) AS DATE) AS day,
       sum(n)::BIGINT AS events, max(last_t) AS last_seen, min(first_t) AS first_seen,
       CASE WHEN last_t >= $cur THEN 2 WHEN last_t >= $prev THEN 1 ELSE 0 END AS period
FROM r
GROUP BY 1, 2, 3, 4, 8
LIMIT {DAILY_ROWS}"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


COPILOT = "microsoft_copilot"  # the catalog service a Copilot conversation counts under (D284)
COPILOT_WHERE = "template_id = 'm365_management_activity' AND message = 'CopilotInteraction'"
# Copilot's conversations as use rows (`r`'s columns), one per interaction with a thread:
# what an AI Watch drill reads besides the network use, so its rows are the card's.
COPILOT_USE = f"""SELECT '{COPILOT}' AS service_id, source_id, 1::BIGINT AS n, time AS first_t,
  time AS last_t, time AS t, {WHO_EXPR} AS who, CAST(NULL AS VARCHAR) AS machine,
  CAST(NULL AS VARCHAR) AS ip
FROM events WHERE {COPILOT_WHERE} AND nullif(ai_thread_id, '') IS NOT NULL"""  # noqa: S608  # fixed SQL text
# Microsoft 365 Copilot conversations (D284): the CopilotInteraction records per thread,
# person, app, and day (the viewer's), with `period` as `daily_sql` has it (2 from `$cur`,
# 1 from `$prev`), and the earliest interaction read since `$base` for First seen. One
# query for both: AI usage Activity's conversation rows add up its days in the window,
# and every panel and AI Watch number counts the same days (`Usage.days`), so they always
# agree (owner, 2026-11-21). Microsoft's marks are chips, never scored.
COPILOT_SQL = f"""
WITH c AS (
  SELECT {WHO_EXPR} AS who, nullif(ai_app_host, '') AS app, nullif(ai_thread_id, '') AS thread,
         time AS t, ai_jailbreak, ai_xpia, ai_resource_count, nullif(src_endpoint_ip, '') AS ip
  FROM events
  WHERE {COPILOT_WHERE}
    AND time >= $base AND time < $end
),
g AS (
  SELECT who, app, thread, CAST(timezone($tz, t) AS DATE) AS day,
         CASE WHEN t >= $cur THEN 2 WHEN t >= $prev THEN 1 ELSE 0 END AS period,
         count(*)::BIGINT AS n, min(t) AS first_t, max(t) AS last_t,
         coalesce(bool_or(ai_jailbreak), false) AS jailbreak,
         coalesce(bool_or(ai_xpia), false) AS xpia,
         sum(ai_resource_count)::BIGINT AS resources,
         list(DISTINCT ip ORDER BY ip) FILTER (WHERE ip IS NOT NULL) AS ips
  FROM c WHERE thread IS NOT NULL
  GROUP BY 1, 2, 3, 4, 5
)
SELECT e.earliest, g.* FROM (SELECT min(t) AS earliest FROM c WHERE thread IS NOT NULL) e
LEFT JOIN g ON true
ORDER BY g.last_t DESC NULLS LAST, g.thread, g.who
LIMIT {DAILY_ROWS}"""  # noqa: S608  # fixed SQL text


@dataclass(slots=True)
class UseDays:
    """The daily use rows (`daily_sql`'s shape) with Copilot's conversation days among them,
    the sources read, and Copilot's own rows (`COPILOT_SQL`) for AI usage's conversation
    rows."""

    rows: list[list[Any]]
    sources: list[str]
    copilot: list[list[Any]]
    network: int = 0  # how many of `rows` come first from network use; the rest are Copilot's


def review_sql(pairs: list[tuple[str, str]], rollup: bool = False) -> str:
    """Per service: the sources it was seen in, its people, and its machines, for the AI
    watch's review items (ADR-0035 row 11). `seen` pairs each machine with no person with
    the address it was seen at, so an item names both."""
    return f"""
WITH {_use_ctes(pairs, rollup)},
-- Devices with no person, newest first: an item cut at 20 keeps the latest (owner,
-- 2026-11-14).
dev AS (
  SELECT service_id, machine, max(last_t) AS last_t FROM r
  WHERE machine IS NOT NULL AND who IS NULL GROUP BY 1, 2
)
SELECT service_id, list(DISTINCT source_id) AS sources,
       list(DISTINCT who) FILTER (WHERE who IS NOT NULL) AS people,
       (SELECT list(dev.machine ORDER BY dev.last_t DESC, dev.machine) FROM dev
        WHERE dev.service_id = r.service_id) AS devices,
       list(DISTINCT machine) FILTER (WHERE machine IS NOT NULL AND who IS NOT NULL) AS matched,
       list(DISTINCT [machine, ip])
         FILTER (WHERE machine IS NOT NULL AND ip IS NOT NULL AND who IS NULL) AS seen
FROM r
GROUP BY 1
LIMIT 500"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


# MCP servers seen by Claude Code telemetry, the MCP inventory, and the hooks plugin
# (D151, owner 2026-11-01). Presence (first and last seen, people, machines) joins the
# three by server name. Calls come from one source per session: telemetry when it saw the
# session, otherwise the hook records, so a session both report is never counted twice. A
# hook record sent twice (offline queue) is one record (`_ONE_COPY` in ai/sessions.py).
_HOOK_ONE_COPY = f"""hooks AS (
  SELECT * FROM events
  WHERE {HOOKS}
    AND json_extract_string(unmapped, '$.attr.mcp_server_name') IS NOT NULL
  QUALIFY json_extract_string(unmapped, '$.attr.seq') IS NULL OR row_number() OVER (
    PARTITION BY json_extract_string(unmapped, '$.attr.install_id'),
                 json_extract_string(unmapped, '$.attr.seq')
    ORDER BY time_observed, event_id) = 1
)"""  # noqa: S608  # fixed SQL text
_MCP_ROWS = f"""{_HOOK_ONE_COPY},
t AS (
  SELECT {MCP_EXPR} AS name, {WHO_EXPR} AS who, device_hostname AS machine,
         coalesce(time, time_observed) AS ts, 'telemetry' AS src,
         CASE WHEN message = 'claude_code.tool_result' THEN 1 ELSE 0 END AS call,
         CAST(NULL AS VARCHAR) AS client, source_id, classification,
         json_extract_string(unmapped, '$.attr.session_id') AS session
  FROM events
  WHERE template_id = 'claude_code_otel' AND {MCP_EXPR} IS NOT NULL
  UNION ALL
  SELECT message, {WHO_EXPR}, device_hostname, coalesce(time, time_observed), 'inventory', 0,
         coalesce(json_extract_string(unmapped, '$.client'),
                  json_extract_string(unmapped, '$.attr.client')), source_id, classification,
         NULL
  FROM events WHERE template_id = 'mcp_inventory' AND message IS NOT NULL
  UNION ALL
  SELECT json_extract_string(unmapped, '$.attr.mcp_server_name'), {WHO_EXPR}, device_hostname,
         coalesce(time, time_observed), 'hooks',
         CASE WHEN message = 'claude_hooks.pre_tool_use' THEN 1 ELSE 0 END, NULL, source_id,
         classification, json_extract_string(unmapped, '$.attr.session_id')
  FROM hooks
),
tele AS (SELECT DISTINCT session FROM t WHERE src = 'telemetry' AND session IS NOT NULL)"""  # noqa: S608  # fixed SQL text

# One closed day's MCP rows, for the rollup's mcp.parquet (D151).
MCP_DAY_SQL = f"""
WITH {_MCP_ROWS}
SELECT name, src, session, who, machine, client, sum(call)::BIGINT, min(ts), max(ts),
       source_id, any_value(classification)
FROM t WHERE name IS NOT NULL
GROUP BY name, src, session, who, machine, client, source_id
LIMIT 200000"""  # noqa: S608  # fixed SQL text


def mcp_sql(rollup: bool) -> str:
    """MCP servers in use (see MCP_SQL). With `rollup`, closed days listed in
    `$mcp_days` ("source|day") come from the rollup's MCP rows, and only the rest (today,
    days not built yet) from events (owner, 2026-11-01: the AI inventory read every hook
    record)."""
    if not rollup:
        return MCP_SQL
    return f"""
WITH {_MCP_ROWS},
u AS (
  SELECT name, src, session, who, machine, client, call AS calls, ts AS first_t, ts AS last_t
  FROM t
  UNION ALL
  SELECT name, src, session, who, machine, client, calls, first_t, last_t FROM ai_mcp
  WHERE (source_id || '|' || day) IN (SELECT unnest($mcp_days))
),
tele_all AS (SELECT DISTINCT session FROM u WHERE src = 'telemetry' AND session IS NOT NULL)
SELECT name,
       coalesce(sum(calls) FILTER (WHERE src <> 'hooks' OR session IS NULL
                                   OR session NOT IN (SELECT session FROM tele_all)), 0),
       list(DISTINCT who) FILTER (WHERE who IS NOT NULL) AS people,
       count(DISTINCT machine) AS machines,
       count(DISTINCT CASE WHEN src = 'inventory' THEN machine END) AS installs,
       list(DISTINCT client) FILTER (WHERE client IS NOT NULL) AS clients,
       min(first_t) AS first_seen, max(last_t) AS last_seen, list(DISTINCT src) AS sources
FROM u WHERE lower(name) NOT IN {NO_MCP_NAMES}
-- Ties by name, so servers with the same calls keep their order between loads (PR 639).
GROUP BY 1 ORDER BY 2 DESC, len(people) DESC, 1
LIMIT 500"""  # noqa: S608  # fixed SQL text


MCP_SQL = f"""
WITH {_MCP_ROWS}
SELECT name,
       coalesce(sum(call) FILTER (WHERE src <> 'hooks' OR session IS NULL
                                  OR session NOT IN (SELECT session FROM tele)), 0) AS calls,
       list(DISTINCT who) FILTER (WHERE who IS NOT NULL) AS people,
       count(DISTINCT machine) AS machines,
       count(DISTINCT CASE WHEN src = 'inventory' THEN machine END) AS installs,
       list(DISTINCT client) FILTER (WHERE client IS NOT NULL) AS clients,
       min(ts) AS first_seen, max(ts) AS last_seen, list(DISTINCT src) AS sources
FROM t WHERE lower(name) NOT IN {NO_MCP_NAMES}
GROUP BY 1 ORDER BY 2 DESC, len(people) DESC, 1
LIMIT 500"""  # noqa: S608  # fixed SQL text

# Per MCP server: the sources it was seen in, its people, and its machines (with and
# without a person), for the AI watch's review items (ADR-0035 row 11, D116). Hook-only
# servers are included, so one added through a hooks-only client is reviewed (D151).
REVIEW_MCP_SQL = f"""
WITH {_MCP_ROWS},
dev AS (  -- devices with no person, newest first (as in review_sql)
  SELECT name, machine, max(ts) AS last_t FROM t
  WHERE machine IS NOT NULL AND who IS NULL AND lower(name) NOT IN {NO_MCP_NAMES}
  GROUP BY 1, 2
)
SELECT name, list(DISTINCT source_id) AS sources,
       list(DISTINCT who) FILTER (WHERE who IS NOT NULL) AS people,
       (SELECT list(dev.machine ORDER BY dev.last_t DESC, dev.machine) FROM dev
        WHERE dev.name = t.name) AS devices,
       list(DISTINCT machine) FILTER (WHERE machine IS NOT NULL AND who IS NOT NULL) AS matched
FROM t WHERE lower(name) NOT IN {NO_MCP_NAMES}
GROUP BY 1
LIMIT 500"""  # noqa: S608  # fixed SQL text


def fact_range(scope: QueryScope, upto: datetime) -> dict[str, datetime]:
    """The hours of rollup facts a range reads (they are per hour): a day only partly in
    range keeps its hours in range, so the first day of a week is not counted whole, and
    today's build before the start is left out (2026-11-01)."""
    lo = (scope.start or datetime(1970, 1, 1, tzinfo=UTC)).astimezone(UTC)
    # The UTC hour, as the facts are kept: a start at +05:30 is not cut at its own :00.
    return {"fact_lo": lo.replace(minute=0, second=0, microsecond=0), "fact_hi": upto}


class Usage:
    def __init__(
        self,
        engine: QueryEngine,
        catalog: Catalog,
        rollup: Any = None,
        identities: Callable[[], IdentityMap] = IdentityMap,
    ) -> None:
        self._engine = engine
        self._catalog = catalog
        # Identities in force (`IdentityStore.load`): the organization domains and the alias
        # lists, bound as `$id_org`, `$id_from`, `$id_to` for the same-person test only
        # (`address_ctes`, D299). Applied to the names on the caller's own rows, the whole
        # map gives what `page_map` gives on them, so one answer serves every caller.
        self._identities = identities
        # The daily AI rollup (ADR-0035 row 8): ranges of 2 days or more read closed days
        # from it. `Any` to avoid an import cycle (app.ai.rollup imports this module).
        self._rollup = rollup
        # The page cache (`app.api.cache.PageCache`): AI usage and the inventory ask the
        # same questions, so they share answers for 60 s (owner, 2026-11-01: /ai then
        # /ai/inventory ran it twice). Emptied by any change in the app, like the pages.
        self.cache: Any = None

    def _memo(self, key: tuple[Any, ...], compute: Any) -> Any:
        if self.cache is None:
            return compute()
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        value = compute()
        self.cache.put(key, value)
        return value

    @staticmethod
    def _scope_key(scope: QueryScope) -> tuple[Any, ...]:
        return (
            None if scope.sources is None else tuple(sorted(scope.sources)),
            scope.start,
            scope.end,
        )

    def _rows(self, sql: str, scope: QueryScope) -> list[list[Any]]:
        return self._engine.run(sql, scope, timeout_s=TIMEOUT_S, page=True).rows

    def all_services(self, scope: QueryScope) -> tuple[list[ServiceUse], list[str]]:
        """Every catalog match, non-usage hosts included, plus the sources read."""
        key = ("usage.all_services", self._catalog_key(), *self._scope_key(scope))
        return self._memo(key, lambda: self._all_services(scope))  # type: ignore[no-any-return]  # what _all_services returns

    def _catalog_key(self) -> Any:
        """The catalog and the rollup's state: a rebuilt day or today's build is a new key."""
        rollup = self._rollup
        if rollup is None:
            return None
        return (rollup.catalog_key(), getattr(rollup, "generation", 0))

    def _all_services(self, scope: QueryScope) -> tuple[list[ServiceUse], list[str]]:
        known = {s.id: s for s in self._catalog.services()}
        result = self._run_use(services_sql, scope, "ai_use.services", head=True)
        out = []
        for sid, events, people, machines, first, last, top_m in result.rows:
            if sid in known:
                out.append(ServiceUse(
                    known[sid], int(events), [str(p) for p in people or []], int(machines),
                    first, last, list(top_m or []),
                ))  # fmt: skip
        # Equal counts by name, as the page lists them, never in the order rows arrived
        # (fix list S6: services with the same events swapped places between loads).
        out.sort(key=lambda u: (-u.events, u.service.name.lower(), u.service.id))
        return out, result.sources

    def run(
        self, build: Any, scope: QueryScope, name: str, params: dict[str, Any] | None = None
    ) -> Any:
        """A use query built by `build(pairs, rollup=...)` elsewhere (AI usage Activity's
        windows), read as every use query is: closed days from the rollup."""
        return self._run_use(build, scope, name, params)

    def _run_use(
        self,
        build: Any,
        scope: QueryScope,
        name: str = "ai_use",
        params: dict[str, Any] | None = None,
        head: bool = False,
    ) -> Any:
        """Run a use query, reading closed days from the rollup for ranges of 2 days or
        more when it has them (ADR-0035 row 8). A range with a start and no end (the AI
        usage page sends only a start) uses the rollup's closed days too, and still reads
        everything after the start, events stamped ahead of the clock included.

        With `head`, the day the range starts in (inside an hour) is read from the rollup
        too, from the next whole hour, where the rollup has it fresh with its identities
        (`AiRollup.head`); only the rest of the start's own hour, and its identities, come
        from events. The rollup keeps use and identities by the hour (the identities by
        each hour's first and last time), so the answer is the one events give.

        Who had an address is read from `LOOK_BACK` before the range (`match_scope`): from
        the rollup's identity file of the day before when the range reads the rollup."""
        upto = scope.end or clock.now()
        wide, lo = match_scope(scope)
        bound = {**self._identities().sql_values(), **lo, **(params or {})}
        covered: list[str] = []
        keys: list[str] = []
        first: list[str] = []
        after = None
        if self._rollup is not None and scope.start is not None:
            if upto - scope.start >= timedelta(days=2):
                covered = self._rollup.covered(replace(scope, end=upto))
                if head:
                    first = self._rollup.head(replace(scope, end=upto))
            # Today so far, for any range that reaches today (D136).
            part = self._rollup.today(replace(scope, end=upto))
            keys = covered + first + (part[0] if part else [])
            after = (part[1], part[2]) if part else None
            if keys:
                prior = self._rollup.before(scope)
                covered, keys = covered + prior, keys + prior
        if keys:
            hours = fact_range(scope, upto)
            cut = None
            if first:  # the start's hour is the head's; the rollup's hours begin after it
                hours["fact_lo"] += timedelta(hours=1)
                cut = (first, hours["fact_lo"])
            return self._engine.run(
                build(self._catalog.domain_table(), rollup=True),
                wide,
                {"covered": keys, **hours, **bound},
                timeout_s=TIMEOUT_S,
                rollup=True,
                skip_days=covered + first,
                name=name,
                after=after,
                page=True,
                head=cut,
            )
        return self._engine.run(
            build(self._catalog.domain_table()), wide, bound, timeout_s=TIMEOUT_S,
            name=name, page=True,
        )  # fmt: skip

    def people_pending(self, scope: QueryScope) -> tuple[int, int]:
        """(days still being re-checked for who had an address, days read from the rollup)
        in the range: until a day is re-checked, its AI use shows without people."""
        upto = scope.end or clock.now()
        if self._rollup is None or scope.start is None or upto - scope.start < timedelta(days=2):
            return 0, 0
        covered = self._rollup.covered(replace(scope, end=upto))
        pending = {c.split("|")[1] for c in covered if self._rollup.pending([c])}
        return len(pending), len({c.split("|")[1] for c in covered})

    def first_seen(self, sources: list[str] | None) -> dict[str, datetime]:
        """When each service, MCP server, and agent was first seen in the first-seen record
        and the closed days the rollup has indexed ("service:<id>", "mcp:<name>",
        "agent:<key>"); empty without the rollup (F63, ADR-0058 decision row 3)."""
        return {} if self._rollup is None else dict(self._rollup.first_seen(sources))

    def record_began(self) -> date | None:
        """The first day the first-seen record holds, for the monthly report's note."""
        began: date | None = None if self._rollup is None else self._rollup.record_began()
        return began

    def review(self, scope: QueryScope) -> list[list[Any]]:
        """(service id, sources, people, devices without a person, devices with one,
        [device, address] pairs without a person), with Copilot's conversation people among
        Copilot's (`copilot_days`, the rows its counts read), so its review item names the
        people AI Watch and the Inventory count, and Copilot seen only in conversations is
        reviewed too."""
        rows = [list(r) for r in self._run_use(review_sql, scope, "ai_use.review").rows]
        start = scope.start or clock.now()
        co = self.copilot_days(scope, "UTC", start, start)
        who = sorted({str(d[1]) for d in co.rows if d[1]})
        if who:
            row = next((r for r in rows if r[0] == COPILOT), None)
            if row is None:
                row = [COPILOT, [], [], [], [], []]
                rows.append(row)
            row[1] = sorted({*(row[1] or []), *co.sources})
            row[2] = sorted({*(row[2] or []), *who})
        return rows

    def review_mcp(self, scope: QueryScope) -> list[list[Any]]:
        """(server name, sources, people, devices without a person, devices with one)."""
        return list(self._engine.run(REVIEW_MCP_SQL, scope, timeout_s=TIMEOUT_S, page=True).rows)

    def daily(
        self, scope: QueryScope, tz: str, cur: datetime, prev: datetime
    ) -> tuple[list[list[Any]], list[str]]:
        """(service id, person, machine, day, events, last seen, first seen, period) rows,
        and the sources read. Days are the viewer's (`tz`); period 2 is from `cur`, 1 from
        `prev` (hours, so a rolling window counts by the hour)."""
        params = {"tz": tz, "cur": cur, "prev": prev}
        result = self._run_use(daily_sql, scope, "ai_use.daily", params)
        return result.rows, result.sources

    def days(self, scope: QueryScope, tz: str, cur: datetime, prev: datetime) -> UseDays:
        """`daily`, with Microsoft 365 Copilot's conversations among them (`copilot_days`):
        the one set of rows AI usage Activity's panels and AI Watch's cards, chart, and top
        services count, so Copilot counts like every other use (owner, 2026-11-21)."""
        rows, read = self.daily(scope, tz, cur, prev)
        co = self.copilot_days(scope, tz, cur, prev)
        return UseDays(rows + co.rows, sorted(set(read) | set(co.sources)), co.copilot, len(rows))

    def copilot_days(self, scope: QueryScope, tz: str, cur: datetime, prev: datetime) -> UseDays:
        """Microsoft 365 Copilot's conversations (`COPILOT_SQL`) as daily rows of its
        service (no device: a conversation always names its person), and the conversation
        rows themselves; none when the catalog has no Copilot service. The earliest
        interaction read is one more row with no events and no period, for First seen. The
        Inventory adds these rows to Copilot's use as `days` does. Kept in the page cache as
        the other use answers are, so the Inventory and the rail's count share one read."""
        key = ("usage.copilot_days", self._catalog_key(), tz, cur, prev, *self._scope_key(scope))
        return self._memo(key, lambda: self._copilot_days(scope, tz, cur, prev))  # type: ignore[no-any-return]  # what _copilot_days returns

    def _copilot_days(self, scope: QueryScope, tz: str, cur: datetime, prev: datetime) -> UseDays:
        if not any(s.id == COPILOT and s.kind != NON_USAGE for s in self._catalog.services()):
            return UseDays([], [], [])
        end = scope.end or clock.now()
        params = {"base": scope.start, "cur": cur, "prev": prev, "end": end, "tz": tz}
        res = self._engine.run(COPILOT_SQL, scope, params, timeout_s=TIMEOUT_S, page=True)
        copilot = [r for r in res.rows if r[3] is not None]
        days = [[COPILOT, who, None, day, n, last, first, period]
                for _, who, _a, _t, day, period, n, first, last, *_ in copilot]  # fmt: skip
        earliest = flags.moment(res.rows[0][0]) if res.rows else None
        if earliest is not None:
            day = earliest.astimezone(ZoneInfo(tz)).date()
            days.append([COPILOT, None, None, day, 0, res.rows[0][0], res.rows[0][0], 0])
        return UseDays(days, list(res.sources), copilot)

    def unreviewed_use(self, scope: QueryScope) -> list[tuple[str | None, str | None]]:
        """(person, machine) pairs seen using an AI service nobody has reviewed yet, on the
        network (People and devices ranking, D195)."""
        ids = sorted(
            s.id for s in self._catalog.services()
            if s.status == "unreviewed" and s.kind != NON_USAGE
        )  # fmt: skip
        if not ids:
            return []
        wanted = "[" + ", ".join("'" + i.replace("'", "''") + "'" for i in ids) + "]"

        def build(pairs: list[tuple[str, str]], rollup: bool = False) -> str:
            return (
                f"WITH {_use_ctes(pairs, rollup)}\n"
                f"SELECT DISTINCT who, machine FROM r WHERE list_contains({wanted}, service_id)"
                " LIMIT 100000"
            )

        # The start's day from the rollup's whole hours too, as AI usage reads it (owner,
        # 2026-11-17: reading that day's DNS from events was most of the People & devices ranking).
        result = self._run_use(build, scope, "ai_use.unreviewed_people", head=True)
        return [
            (None if w is None else str(w), None if m is None else str(m)) for w, m in result.rows
        ]

    def mcp(self, scope: QueryScope) -> list[McpUse]:
        """MCP servers in use, with the names of their people: the Inventory counts them
        once across names (`alice` from the inventory and `alice@example.com` from
        telemetry are one person, QA F4)."""
        return self.mcp_and_sources(scope)[0]

    def _mcp_rows(self, scope: QueryScope) -> tuple[list[list[Any]], list[str]]:
        """MCP_SQL's rows: closed days the rollup has MCP rows for come from there, the rest
        (today, days not built yet) from events (D151)."""
        days: list[str] = []
        if self._rollup is not None and scope.start is not None:
            days = self._rollup.mcp_covered(replace(scope, end=scope.end or clock.now()))
        if not days:
            res = self._engine.run(MCP_SQL, scope, timeout_s=TIMEOUT_S, name="ai_mcp", page=True)
        else:
            res = self._engine.run(
                mcp_sql(True), scope, {"mcp_days": days}, timeout_s=TIMEOUT_S, rollup=True,
                skip_days=days, name="ai_mcp", page=True,
            )  # fmt: skip
        return list(res.rows), list(res.sources)

    def mcp_and_sources(self, scope: QueryScope) -> tuple[list[McpUse], list[str]]:
        """`mcp`, and the sources read for it."""
        key = ("usage.mcp+read", self._catalog_key(), *self._scope_key(scope))
        return self._memo(key, lambda: self._mcp(scope))  # type: ignore[no-any-return]  # what _mcp returns

    def _mcp(self, scope: QueryScope) -> tuple[list[McpUse], list[str]]:
        rules = self._catalog.mcp_rules()
        out = []
        rows, read = self._mcp_rows(scope)
        for row in rows:
            name, calls, people, machines, installs, clients, first, last, sources = row
            out.append(
                McpUse(
                    name=str(name),
                    status=self._catalog.mcp_status(str(name), rules),
                    calls=int(calls or 0),
                    people=sorted(str(p) for p in people or []),
                    machines=int(machines),
                    installs=int(installs),
                    clients=sorted(str(c) for c in (clients or [])),
                    first_seen=first,
                    last_seen=last,
                    sources=sorted(str(s) for s in (sources or [])),
                )
            )
        return out, read
