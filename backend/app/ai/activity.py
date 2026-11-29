"""AI usage Activity (ADR-0054, D283): three panels and one table of scored rows.

Every number comes from the rules AI Watch uses: the daily use rows (`Usage.daily`, the AI
Watch chart's and tiles' function) for the panels and the volume baseline, with Copilot's
days from the rows its conversations add up (`COPILOT_SQL`), the rollup's
first-seen index for First seen (`flags.first_ever`), and `flags` for every flag and the
score. Rows are of four kinds: a Claude Code session from the hooks plugin (`sessions`);
Activity by hour, the use of one service by one person (or device) from DNS, proxy,
firewall, and sign-in sources, split where 30 minutes pass with none (from the hourly use
rows, so a gap inside one hour is not seen, and never called sessions, owner, 2026-11-21);
a Copilot conversation, one Microsoft 365 Copilot thread per person and app (D284); and
a browser session, the browser extension's own report of one AI website, from its
visits' own start and end times (ADR-0056 row 6, D291).
Names, counts, and times only: no prompt or answer text is read.
"""

from __future__ import annotations

import ipaddress
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.ai import flags
from app.ai.accounts import tier
from app.ai.catalog import NON_USAGE, Catalog
from app.ai.detections import JAILBREAK, XPIA
from app.ai.sessions import sessions
from app.ai.usage import (
    _ANY_HOST,
    COPILOT,
    DAILY_ROWS,
    HOST_EXPR,
    HOST_MATCH_SQL,
    Usage,
    _match_ctes,
    _use_ctes,
    catalog_values,
    drill_pairs,
)
from app.ai.watch_summary import SIGNALS_SQL, Use, tally
from app.alerts.items import AlertItem
from app.core.ids import BROWSER_TEMPLATE
from app.engine.ai_hosts import counted_row
from app.engine.duckdb import QueryEngine, QueryScope
from app.search.dashboard import zone
from app.search.drill import events as drill_events
from app.search.drill import lit
from app.search.identity import IdentityMap, page_map, people

MAX_ROWS = 5000  # rows scored; the newest are kept and the answer says when it cut
GAP = timedelta(minutes=30)
TOP_SERVICES = 6
CLAUDE_CODE = "anthropic_api"  # the catalog service a Claude Code session uses
STATUSES = ("approved", "unreviewed", "not_approved")
# The kind of source a row was read from, by its template (ADR-0054 row 4).
SOURCE_KIND = (
    ("claude_hooks", "Hooks"),
    ("claude_code_otel", "Telemetry"),
    (BROWSER_TEMPLATE, "Browser extension"),
    ("mcp_inventory", "Telemetry"),
    ("dns_", "DNS"),
    ("m365_", "Microsoft 365"),
    ("paloalto_threat", "Proxy"),
    ("paloalto_traffic", "Firewall"),
    ("fortinet_", "Firewall"),
    ("cisco_asa", "Firewall"),
    ("unifi", "Firewall"),
    ("windows_", "Sign-in"),
    ("linux_", "Sign-in"),
)


def source_kind(template: str | None, source_id: str) -> str:
    """DNS, Firewall, Proxy, Sign-in, Hooks, Telemetry, Browser extension, Microsoft 365;
    else the source's id."""
    for prefix, word in SOURCE_KIND:
        if (template or "").startswith(prefix):
            return word
    return source_id


MAX_SEEN = 50  # addresses and machines a row's drill names at most


def drill_address(value: str) -> str | None:
    """An address as a drill filters on it, or None: not an address, or one with an IPv6
    zone (`fe80::1%12`), which is never written into SQL. Callers split devices with it."""
    if "%" in value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def events_sql(
    table: list[tuple[str, str]], service_id: str, addresses: list[str], machines: list[str]
) -> str:
    """Logs SQL for one Activity by hour row (ADR-0054 row 4, ADR-0039): the events of its
    service from the addresses and machines its hours were read from, one per event, with
    `{from}` and `{to}`, so a wrong match can be checked against the raw lines (T92). It
    names no person: a viewer without View people in AI usage gets the same SQL (D242).
    Server-built (rule 13): addresses parsed, machines quoted, the service a catalog id."""
    if not service_id.replace("_", "").isalnum():
        raise ValueError("not a catalog service id")
    ips = sorted({a for a in map(drill_address, addresses) if a})[:MAX_SEEN]
    names = sorted({m for m in machines if m})[:MAX_SEEN]
    if not ips and not names:
        raise ValueError("no address or machine")
    conds = [f"src_endpoint_ip IN ({', '.join(map(lit, ips))})"] if ips else []
    if names:
        listed = ", ".join(map(lit, names))
        conds.append(f"src_endpoint_hostname IN ({listed}) OR device_hostname IN ({listed})")
    only = " AND (" + " OR ".join(conds) + ")"
    ts = "coalesce(time, time_observed)"
    return f"""WITH {_match_ctes(drill_pairs(table, {service_id}), only).strip()}
SELECT time, source_id, device_hostname, actor_user_name, src_endpoint_ip, message, event_id
FROM events JOIN hm ON {HOST_EXPR} = hm.host
WHERE {_ANY_HOST}{only} AND hm.service_id = '{service_id}'
  AND {ts} >= TIMESTAMPTZ '{{from}}' AND {ts} < TIMESTAMPTZ '{{to}}'
  AND {counted_row("TIMESTAMPTZ '{from}'", "TIMESTAMPTZ '{to}'")}
ORDER BY {ts} DESC"""  # noqa: S608  # checked and quoted above


def quotable(text: str) -> bool:
    """A thread id or app `thread_sql` takes: printable, with no braces."""
    return text.isprintable() and not any(c in text for c in "{}")


def thread_sql(
    threads: list[str],
    apps: list[str] | None = None,
    addresses: list[str] | None = None,
    also: str | None = None,
) -> str:
    """Logs SQL for Copilot conversations (D284): the interactions of their threads in their
    apps from the addresses they were read from, one per event, with `{from}` and `{to}`,
    so a thread several people share opens one person's part: one Activity row's, or every
    conversation an AI detection item is about (ADR-0055), with `also`, fixed SQL that keeps
    only its hits (`detections.hit_where`). It names no person (D242); the threads and apps
    are quoted, the addresses parsed."""
    apps = [a for a in apps or [] if a]
    if (
        not threads
        or not all(t and quotable(t) for t in threads)
        or not all(quotable(a) for a in apps)
    ):
        raise ValueError("not a thread id or app")
    where = f"message = 'CopilotInteraction' AND ai_thread_id IN ({', '.join(map(lit, threads))})"
    if apps:
        where += f" AND ai_app_host IN ({', '.join(map(lit, apps))})"
    ips = sorted({str(ipaddress.ip_address(a)) for a in addresses or [] if "%" not in a})
    if ips:
        where += f" AND src_endpoint_ip IN ({', '.join(map(lit, ips[:MAX_SEEN]))})"
    if also:
        where += f" AND {also}"
    return drill_events(where, "time, source_id, actor_user_name, ai_app_host, message, event_id")


# A detection's chip: rules 1 and 2 are Microsoft's own marks, already the row's chips
# (D284); every other rule's chip is its id.
CHIP = {JAILBREAK: "jailbreak", XPIA: "xpia"}


def _chips(row: Row, marks: list[AlertItem]) -> list[str]:
    """The chips of the AI detection items about this row (ADR-0055 row 4): the item names
    its rows (`row_keys`), a session by its id or a Copilot conversation by its thread, so an
    Activity by hour row, which is neither, never gets one; and its person (or device),
    service, and hour of the hit are the row's. From the items, never a second rule query;
    they add no score points."""
    out = []
    key = row.session_id or row.thread_id
    for m in marks:
        who = m.people[0] if m.people else m.devices[0] if m.devices else None
        mine = row.person == who if m.people else row.person is None and row.device == who
        if (
            m.rule is None or m.hit_hour is None or not mine or m.service != row.service_id
            or key is None or key not in m.row_keys
            or not row.first[:13] <= m.hit_hour <= row.last[:13]
        ):  # fmt: skip
            continue
        out.append(CHIP.get(m.rule, m.rule))
    return sorted(out)


def windows_sql(pairs: list[tuple[str, str]], rollup: bool = False) -> str:
    """Activity by hour: the hourly use rows (`_use_ctes`) of one service and one person,
    or one device when no person is matched, joined while less than 30 minutes pass
    between one hour's last event and the next hour's first. Newest first."""
    return f"""
WITH {_use_ctes(pairs, rollup)},
h AS (
  SELECT service_id, source_id, who, machine, ip, coalesce(who, machine) AS k, n, first_t, last_t
  FROM r WHERE last_t >= $start AND coalesce(who, machine) IS NOT NULL
),
g AS (
  SELECT *, CASE WHEN first_t - max(last_t) OVER (
                   PARTITION BY service_id, k ORDER BY first_t, last_t
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) < INTERVAL 30 MINUTE
            THEN 0 ELSE 1 END AS brk
  FROM h
),
w AS (
  SELECT *, sum(brk) OVER (PARTITION BY service_id, k ORDER BY first_t, last_t
                           ROWS UNBOUNDED PRECEDING) AS win
  FROM g
)
SELECT service_id, any_value(who) AS who, arg_max(machine, last_t) AS machine, k,
       min(first_t) AS first_t, max(last_t) AS last_t, sum(n)::BIGINT AS events,
       list(DISTINCT source_id ORDER BY source_id) AS sources,
       list(DISTINCT ip ORDER BY ip) FILTER (WHERE ip IS NOT NULL) AS ips,
       list(DISTINCT machine ORDER BY machine) FILTER (WHERE machine IS NOT NULL) AS machines
FROM w
GROUP BY service_id, k, win
ORDER BY last_t DESC, service_id, k
LIMIT {MAX_ROWS + 1}"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


# Browser rows (ADR-0056 row 6): the extension's records, by template only, so they never
# reach the hourly use rows (`usage.NOT_BROWSER`). The host is the receiver's plain host
# name; the person is the browser's account, else the row is its device's (the policy's
# device name, else the address the report came from). The count and the drill read these
# same expressions, so a row's drill opens the records it counts (and, on a device two
# accounts used in the same window, the other's too: the drill names no person, D242).
BROWSER_WHERE = (
    f"template_id = '{BROWSER_TEMPLATE}' AND nullif(dst_endpoint_hostname, '') IS NOT NULL"
)
B_HOST = "rtrim(lower(dst_endpoint_hostname), '.')"
B_WHO = "nullif(actor_user_name, '')"
B_DEVICE = "coalesce(nullif(device_hostname, ''), nullif(src_endpoint_ip, ''))"


def _browser_hosts(pairs: list[tuple[str, str]], only: str) -> str:
    """Catalog domains and which service each host of the records `only` selects is."""
    src = f"(SELECT {B_HOST} AS host FROM events WHERE {BROWSER_WHERE}{only})"  # noqa: S608  # fixed SQL text
    return f"cat(service_id, domain) AS (VALUES {catalog_values(pairs)}),\n" + (
        HOST_MATCH_SQL.format(src=src)
    )


def _num(event: str, key: str) -> str:
    return (f"sum(TRY_CAST(json_extract(unmapped, '$.{key}') AS BIGINT))"
            f" FILTER (WHERE message = 'browser.{event}')")  # fmt: skip


def _visit_time(key: str) -> str:
    """A record's start or end: a visit's own `start` and `end` (the record's `time` is its
    end), else the record's time (a prompt, upload, or paste is one moment)."""
    own = f"TRY_CAST(json_extract_string(unmapped, '$.{key}') AS TIMESTAMPTZ)"
    return f"coalesce(CASE WHEN message = 'browser.visit' THEN {own} END, time)"


def browser_sql(pairs: list[tuple[str, str]]) -> str:
    """The browser extension's records from `$base` to `$end` as browser sessions (owner,
    2026-11-23, ADR-0056 row 6): one person's (or device's) use of one service, from the
    visits' own start and end times, where a record starting 30 minutes or more after the
    latest end so far starts a new session (`win`). Per service, person (or device),
    device, and session: records, the first start and the last end, and counts only (active
    seconds, prompts, uploads, pastes, and their sizes), never text or file names.
    Activity's table adds up each session; the panels never count them (ADR-0056 row 6)."""
    when = " AND time >= $base AND time < $end"
    k = f"coalesce({B_WHO}, {B_DEVICE})"
    return f"""
WITH {_browser_hosts(pairs, when)},
e AS (
  SELECT hm.service_id, {B_WHO} AS who, {B_DEVICE} AS machine, {k} AS k,
         {_visit_time("start")} AS s, {_visit_time("end")} AS f,
         nullif(src_endpoint_ip, '') AS ip, source_id, message, unmapped
  FROM events JOIN hm ON {B_HOST} = hm.host
  WHERE {BROWSER_WHERE}{when} AND {k} IS NOT NULL
),
g AS (
  SELECT *, CASE WHEN s - max(f) OVER (PARTITION BY service_id, k ORDER BY s, f
                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) < INTERVAL 30 MINUTE
            THEN 0 ELSE 1 END AS brk
  FROM e
),
w AS (
  SELECT *, sum(brk) OVER (PARTITION BY service_id, k ORDER BY s, f
                           ROWS UNBOUNDED PRECEDING) AS win
  FROM g
)
SELECT service_id, who, machine, k, win, count(*)::BIGINT AS n, min(s) AS first_t,
       max(f) AS last_t,
       {_num("visit", "active_seconds")}, {_num("prompt", "count")},
       {_num("prompt", "total_chars")}, {_num("upload", "count")},
       {_num("upload", "total_bytes")}, {_num("paste", "count")}, {_num("paste", "total_chars")},
       list(DISTINCT ip ORDER BY ip) FILTER (WHERE ip IS NOT NULL) AS ips,
       list(DISTINCT source_id ORDER BY source_id) AS sources
FROM w
GROUP BY 1, 2, 3, 4, 5
ORDER BY last_t DESC, 1, 4
LIMIT {DAILY_ROWS}"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN


def browser_events_sql(
    table: list[tuple[str, str]], service_id: str, machines: list[str], named: bool
) -> str:
    """Logs SQL for one Browser row: the records of its service from its devices, with an
    account or without as the row is, one per record, with `{from}` and `{to}`: the
    expressions `browser_sql` counts with. It names no person (D242): a row with a person is
    found by its devices. Server-built (rule 13): machines quoted, the service a catalog id."""
    if not service_id.replace("_", "").isalnum():
        raise ValueError("not a catalog service id")
    names = sorted({m for m in machines if m})[:MAX_SEEN]
    if not names:
        raise ValueError("no machine")
    only = (f" AND {B_DEVICE} IN ({', '.join(map(lit, names))})"
            f" AND {B_WHO} IS {'NOT ' if named else ''}NULL")  # fmt: skip
    return f"""WITH {_browser_hosts(drill_pairs(table, {service_id}), only)}
SELECT time, source_id, device_hostname, actor_user_name, src_endpoint_ip, message, event_id
FROM events JOIN hm ON {B_HOST} = hm.host
WHERE {BROWSER_WHERE}{only} AND hm.service_id = '{service_id}'
  AND time >= TIMESTAMPTZ '{{from}}' AND time < TIMESTAMPTZ '{{to}}'
ORDER BY time DESC"""  # noqa: S608  # checked and quoted above


@dataclass(slots=True)
class Row:
    kind: str  # session | hourly | copilot | browser
    key: str  # never a name (D242): kind, service, first time, device
    person: str | None
    device: str | None
    service_id: str
    service: str
    status: str
    activity: int  # events, or tool calls for a session
    first: str
    last: str
    sources: list[str]
    flags: list[str]  # scored, in `flags.POINTS` order
    chips: list[str]  # shown, not scored: personal_account, blocked, jailbreak, xpia
    score: int
    session_id: str | None = None
    # Where an Activity by hour row's hours were read from, for its events in Logs.
    addresses: list[str] = field(default_factory=list)
    machines: list[str] = field(default_factory=list)
    seen_cut: bool = False  # more than MAX_SEEN of either: the drill names the first ones
    # A Copilot conversation: the app it ran in, its thread, the resources it read.
    app_host: str | None = None
    thread_id: str | None = None
    resources: int | None = None
    # A Browser row: active seconds while the tab had focus, and prompts, uploads, and
    # pastes with their characters or bytes, as counts only (ADR-0056 rows 3 and 6).
    active_seconds: int | None = None
    prompts: int | None = None
    prompt_chars: int | None = None
    uploads: int | None = None
    upload_bytes: int | None = None
    pastes: int | None = None
    paste_chars: int | None = None


BROWSER_COUNTS = ("active_seconds", "prompts", "prompt_chars", "uploads", "upload_bytes",
                  "pastes", "paste_chars")  # fmt: skip


@dataclass(slots=True)
class Day:
    day: str
    events: int
    people: int
    flagged: int
    before: int  # events on the same day of the window before


@dataclass(slots=True)
class Slice:
    service_id: str | None  # None: Other
    name: str
    status: str | None
    events: int
    people: int
    devices: int  # seen with no person matched, never added to `people`


@dataclass(slots=True)
class Activity:
    start: str
    end: str
    days: list[Day]
    services: list[Slice]
    approval: dict[str, dict[str, int]]  # status -> {"services": n, "people": n}
    rows: list[Row]
    cut: bool  # more rows than MAX_ROWS: the newest were scored
    hours: str  # the working hours in force, said in the popover
    sources: list[str] = field(default_factory=list)
    # The daily rows reached `Usage.daily`'s limit: the panels may undercount, and say so.
    panels_cut: bool = False
    # Sensitive-data signals sent to Claude Code in the window: the Dashboard AI Watch
    # card's rule (`SIGNALS_SQL`), for Needs attention.
    sensitive: int = 0


def _sensitive(
    engine: QueryEngine, allowed: list[str] | None, start: datetime, end: datetime
) -> int:
    res = engine.run(SIGNALS_SQL, QueryScope(allowed, start, end), {"start": start},
                     timeout_s=20.0, page=True)  # fmt: skip
    return int(res.rows[0][0] or 0) if res.rows else 0


def _utc(v: Any) -> datetime | None:
    t = flags.moment(v)
    return None if t is None else t.astimezone(UTC)


def _day(v: Any) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def activity(
    usage: Usage,
    catalog: Catalog,
    engine: QueryEngine,
    allowed: list[str] | None,
    start: datetime,
    end: datetime,
    tz: str,
    hours: flags.WorkingHours,
    org_domains: list[str],
    now: datetime,
    templates: dict[str, str | None] | None = None,
    marks: list[AlertItem] | None = None,
    ident: IdentityMap | None = None,
    role: str | None = None,
) -> Activity:
    """`templates`: each source's template, for the Source column's kind. `marks`: the AI
    detection items the caller may read (`AlertItems.marks`), each a chip on its row.
    `ident` and `role`: the Identities map and the caller's role, for counting people as
    AI Watch counts them (`page_map`, `watch_summary.tally`)."""
    kinds = templates or {}
    where = zone(tz)
    services = {s.id: s for s in catalog.services() if s.kind != NON_USAGE}
    span = end - start
    before = start - span
    base = min(before, start - timedelta(days=flags.OUTLIER_DAYS + 1))
    # The daily use rows with Copilot's conversations among them, as AI Watch reads them.
    use_days = usage.days(QueryScope(allowed, base, end), where.key, start, before)
    daily, read, copilot = use_days.rows, use_days.sources, use_days.copilot
    # The browser extension's records (ADR-0056 row 6), on Activity's table only, read from
    # the caller's browser sources only (none: no read). Never in the panels or a baseline:
    # the same visit is already counted from DNS, proxy, or firewall rows, so the panels
    # stay the Dashboard AI Watch tiles' numbers (D283).
    mine = [
        x for x, t in kinds.items() if t == BROWSER_TEMPLATE and (allowed is None or x in allowed)
    ]
    browser: list[list[Any]] = []
    if mine:
        # From a day before the window, so a session that runs into it keeps its own first
        # start (D291); never the baseline's days, which browser records do not feed. A
        # session is traced back at most this far.
        early = start - timedelta(days=1)
        params = {"base": early, "end": end}
        scope = QueryScope(sorted(mine), early, end)
        reports = engine.run(browser_sql(catalog.domain_table()), scope, params, timeout_s=20.0,
                             page=True)  # fmt: skip
        browser, read = reports.rows, sorted(set(read) | set(reports.sources))
    index = usage.first_seen(allowed)

    # Per service and person (or device) and day, for the volume baseline; the window's
    # and the window before's events and people per day, for the panels.
    per_day: dict[tuple[str, str], dict[date, int]] = defaultdict(lambda: defaultdict(int))
    first_in_rows: dict[str, datetime] = {}
    cur_events: dict[date, int] = defaultdict(int)
    cur_people: dict[date, set[str]] = defaultdict(set)
    prev_events: dict[date, int] = defaultdict(int)
    # Who used each service in the window, for the people and devices counts: AI Watch's
    # own (`Use`, `tally`), so a device counts only when no row of the services counted
    # names a person for it, as on the Dashboard (owner, 2026-10-22).
    by_service: dict[str, Use] = {}
    for i, (sid, who, machine, day_v, events, _last, first, period) in enumerate(daily):
        if sid not in services:
            continue
        d, n = _day(day_v), int(events or 0)
        k = who or machine
        # The volume baseline is network use only: Copilot's conversations are never an
        # outlier and never move one (owner, 2026-11-21).
        if k and i < use_days.network:
            per_day[(sid, str(k))][d] += n
        f = flags.moment(first)
        if f is not None and (sid not in first_in_rows or f < first_in_rows[sid]):
            first_in_rows[sid] = f
        if period == 2:
            cur_events[d] += n
            by_service.setdefault(sid, Use()).add(who, machine, n)
            if who:
                cur_people[d].add(str(who))
        elif period == 1:
            prev_events[d] += n
    # Copilot's days counted above, among the daily rows (`Usage.days`); its table rows add
    # up the same days in the window.
    threads: dict[tuple[Any, Any, Any], list[Any]] = {}
    for _, who, app, thread, _d, period, n, first_v, last_v, jb, xp, res_n, ips in copilot:
        if period != 2:
            continue
        n = int(n or 0)
        t = threads.setdefault((who, app, thread), [0, first_v, last_v, False, False, None, set()])
        t[0] += n
        t[1], t[2] = min(t[1], first_v), max(t[2], last_v)
        t[3], t[4] = t[3] or bool(jb), t[4] or bool(xp)
        t[5] = t[5] if res_n is None else (t[5] or 0) + int(res_n)
        t[6] |= {str(x) for x in ips or []}
    new_services = {
        sid
        for sid in services
        if flags.is_new(flags.first_ever(index, f"service:{sid}", first_in_rows.get(sid)), start)
    }

    def outlier(sid: str, k: str | None, events: int, last: datetime) -> bool:
        """The row's own events against the person's daily totals for the service on the 30
        days before its last active day (ADR-0054 row 6)."""
        if not k:
            return False
        days = per_day.get((sid, k), {})
        on = last.astimezone(where).date()
        earlier = [days.get(on - timedelta(days=i), 0) for i in range(1, flags.OUTLIER_DAYS + 1)]
        return flags.volume_outlier(events, earlier)

    def scored(sid: str, *extra: str) -> list[str]:
        got = {*extra, flags.approval(services[sid].status) or ""}
        got |= {"first_seen"} if sid in new_services else set()
        return [f for f in flags.POINTS if f in got]

    rows: list[Row] = []
    res = usage.run(windows_sql, QueryScope(allowed, start, end), "ai_activity.windows",
                    {"start": start})  # fmt: skip
    read = sorted(set(read) | set(res.sources))
    win_rows = res.rows
    cut = len(win_rows) > MAX_ROWS
    keys: dict[str, int] = defaultdict(int)
    for sid, who, machine, k, first_v, last_v, events, srcs, ips, machines in win_rows[:MAX_ROWS]:
        first, last = _utc(first_v), _utc(last_v)
        if sid not in services or first is None or last is None:
            continue
        extra = [
            *(["volume_outlier"] if outlier(sid, str(k), int(events or 0), last) else []),
            *(["after_hours"] if hours.outside(first, last) else []),
        ]
        got = scored(sid, *extra)
        # The key never holds the person (D242); a second row of the same service, start,
        # and device (two people on one machine) is numbered.
        key = f"h|{sid}|{first.isoformat()}|{machine}"
        keys[key] += 1
        read_from = sorted({source_kind(kinds.get(str(x)), str(x)) for x in srcs or []})
        rows.append(Row(
            "hourly", key if keys[key] == 1 else f"{key}|{keys[key]}", who, machine, sid,
            services[sid].name, services[sid].status, int(events or 0), first.isoformat(),
            last.isoformat(), read_from, got, [], flags.score(got), None,
            [str(x) for x in ips or []][:MAX_SEEN], [str(x) for x in machines or []][:MAX_SEEN],
            len(ips or []) > MAX_SEEN or len(machines or []) > MAX_SEEN,
        ))  # fmt: skip

    if CLAUDE_CODE in services:
        found = sessions(engine, allowed, now, 1, start=start, end=end, index=index,
                         limit=MAX_ROWS)  # fmt: skip
        cut = cut or bool(found and found[0].total > MAX_ROWS)
        cc = services[CLAUDE_CODE]
        for s in found:
            first, last = _utc(s.started), _utc(s.last)
            if first is None or last is None:
                continue
            extra = [
                *(["new_mcp"] if s.new_mcp else []),
                *(["after_hours"] if hours.outside(first, last) else []),
            ]
            got = scored(CLAUDE_CODE, *extra)
            personal = tier(s.account, None, org_domains, False, {})[0] == "personal"
            chips = [c for c, on in (("personal_account", personal), ("blocked", s.failed > 0))
                     if on]  # fmt: skip
            rows.append(Row(
                "session", f"s|{s.session_id}", s.person, s.machine, CLAUDE_CODE, cc.name,
                cc.status, s.tool_calls, first.isoformat(), last.isoformat(), ["Hooks"], got,
                chips, flags.score(got), s.session_id,
            ))  # fmt: skip
    newest = sorted(threads.items(), key=lambda p: (p[1][2], str(p[0][2])), reverse=True)
    cut = cut or len(newest) > MAX_ROWS or len(copilot) >= DAILY_ROWS
    for (who, app, thread), (n, first_v, last_v, jailbreak, xpia, resources, ips) in newest[
        :MAX_ROWS
    ]:
        first, last = _utc(first_v), _utc(last_v)
        if first is None or last is None:
            continue
        co = services[COPILOT]
        got = scored(COPILOT, *(["after_hours"] if hours.outside(first, last) else []))
        key = f"c|{thread}|{app}"
        keys[key] += 1
        chips = [c for c, on in (("jailbreak", jailbreak), ("xpia", xpia)) if on]
        rows.append(Row(
            "copilot", key if keys[key] == 1 else f"{key}|{keys[key]}", who, None, COPILOT,
            co.name, co.status, int(n or 0), first.isoformat(), last.isoformat(),
            ["Microsoft 365"], got, chips, flags.score(got), app_host=app, thread_id=thread,
            resources=None if resources is None else int(resources),
            addresses=sorted(ips)[:MAX_SEEN],
        ))  # fmt: skip
    # Browser sessions: each session's devices added up; one that ended before the window is
    # left out.
    wins: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    for sid, who, machine, k, win, n, first_v, last_v, *counts, ips, srcs in browser:
        if sid not in services:
            continue
        w = wins.setdefault((sid, k, win), {
            "who": who, "n": 0, "first": first_v, "last": last_v, "machine": machine,
            "machines": set(), "ips": set(), "srcs": set(), "counts": [None] * len(counts),
        })  # fmt: skip
        w["n"] += int(n or 0)
        w["first"] = min(w["first"], first_v)
        if last_v >= w["last"]:
            w["last"], w["machine"] = last_v, machine
        if machine is not None:
            w["machines"].add(str(machine))
        w["ips"] |= {str(x) for x in ips or []}
        w["srcs"] |= {str(x) for x in srcs or []}
        w["counts"] = [
            a if b is None else (a or 0) + int(b) for a, b in zip(w["counts"], counts, strict=True)
        ]
    ended = {key for key, w in wins.items() if (_utc(w["last"]) or start) < start}
    visits = sorted(((key, w) for key, w in wins.items() if key not in ended),
                    key=lambda p: (p[1]["last"], str(p[0][1])), reverse=True)  # fmt: skip
    cut = cut or len(visits) > MAX_ROWS or len(browser) >= DAILY_ROWS
    for (sid, _k, _w), w in visits[:MAX_ROWS]:
        first, last = _utc(w["first"]), _utc(w["last"])
        if first is None or last is None:
            continue
        got = scored(sid, *(["after_hours"] if hours.outside(first, last) else []))
        key = f"b|{sid}|{first.isoformat()}|{w['machine']}"
        keys[key] += 1
        counted = dict(zip(BROWSER_COUNTS, w["counts"], strict=True))
        rows.append(Row(
            "browser", key if keys[key] == 1 else f"{key}|{keys[key]}", w["who"], w["machine"],
            sid, services[sid].name, services[sid].status, w["n"], first.isoformat(),
            last.isoformat(), sorted({source_kind(kinds.get(x), x) for x in w["srcs"]}), got,
            ["files_uploaded"] if counted["uploads"] else [], flags.score(got),
            addresses=sorted(w["ips"])[:MAX_SEEN], machines=sorted(w["machines"])[:MAX_SEEN],
            seen_cut=len(w["ips"]) > MAX_SEEN or len(w["machines"]) > MAX_SEEN, **counted,
        ))  # fmt: skip
    for r in rows:
        r.chips = list(dict.fromkeys([*r.chips, *_chips(r, marks or [])]))
    # The newest MAX_ROWS of all kinds together, then by score and last active (the
    # times are UTC ISO text, so they sort as text).
    rows.sort(key=lambda r: r.last, reverse=True)
    cut = cut or len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    rows.sort(key=lambda r: -r.score)

    # Browser rows stay out of the panels (ADR-0056 row 6): their visits are counted there
    # from DNS, proxy, or firewall rows already.
    flagged: dict[date, int] = defaultdict(int)
    for r in rows:
        if r.score and r.kind != "browser":
            flagged[datetime.fromisoformat(r.last).astimezone(where).date()] += 1
    # One person under every form of their name (ADR-0018), over the names these rows show.
    seen = page_map(
        ident or IdentityMap(), role, (n for names in cur_people.values() for n in names)
    )
    first_day, last_day = start.astimezone(where).date(), end.astimezone(where).date()
    shift = first_day - before.astimezone(where).date()
    days = []
    d = first_day
    while d <= last_day:
        days.append(Day(d.isoformat(), cur_events[d], len(people(cur_people[d], seen)), flagged[d],
                        prev_events[d - shift]))  # fmt: skip
        d += timedelta(days=1)

    ranked = sorted(by_service.items(), key=lambda p: (-p[1].events, services[p[0]].name))
    slices = [
        Slice(sid, services[sid].name, services[sid].status, u.events, *tally([u], seen))
        for sid, u in ranked[:TOP_SERVICES]
    ]
    rest = [u for _, u in ranked[TOP_SERVICES:]]
    if rest:
        slices.append(Slice(None, "Other", None, sum(u.events for u in rest), *tally(rest, seen)))
    approval: dict[str, dict[str, int]] = {}
    for st in STATUSES:
        mine = [sid for sid in by_service if services[sid].status == st]
        n, devs = tally((by_service[sid] for sid in mine), seen)
        approval[st] = {"services": len(mine), "people": n, "devices": devs}
    said = ", ".join(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][i] for i in hours.days)
    return Activity(
        start.isoformat(), end.isoformat(), days, slices, approval, rows, cut,
        f"{said}, {flags.hm(hours.start)} to {flags.hm(hours.end)} ({hours.tz})", read,
        len(daily) >= DAILY_ROWS or len(copilot) >= DAILY_ROWS,
        _sensitive(engine, allowed, start, end),
    )  # fmt: skip
