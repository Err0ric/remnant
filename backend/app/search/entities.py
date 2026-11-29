"""Entity risk and the investigator graph (ADR-0016 rows 4, 5, 7).

Every number comes from the caller's `events` view through the engine and its guard, with
values bound as parameters. Rule matches live in the metadata database; only matches on
sources the caller may read are used, and only events still in the caller's view and time
range are counted.
"""

from __future__ import annotations

import ipaddress
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from app.ai.catalog import NON_USAGE, Catalog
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
)
from app.core import clock
from app.core.errors import ParamInvalidError
from app.core.timing import in_context, phase
from app.engine.ai_hosts import ANS, ONE_KIND, counted_row
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.persons import person_sql
from app.engine.signin_classes import ACCESS_OUTCOME, M365_CLASS, SignInClass
from app.meta.db import MetaDB
from app.search import entity_signals, targeted
from app.search.addresses import (
    NO_ADDRESS,
    OBS_SQL,
    address_ctes,
    address_sql,
    join_addr,
    lookup,
)
from app.search.identity import IdentityMap, key_sql, persons_name

if TYPE_CHECKING:
    from app.ai.rollup import AiRollup

EntityKind = Literal["user", "ip", "host"]
GraphKind = Literal["user", "ip", "host", "mcp", "service"]
TIMEOUT_S = 20.0
MAX_MATCHES = 20_000
MAX_CARDS = 60
PER_LANE = 15
WEIGHTS = {"critical": 10, "high": 5, "medium": 2}  # anything else: 1
FLAG_POINTS = 3
# The other signals (D195, weights proposed pending the owner's review). Counts that can
# run into thousands (password spraying) are capped so they rank without drowning the rest.
SIGNAL_POINTS = {
    "failed_signins": 1, "mail_rules": 5, "consents": 3, "ai_flags": 3, "attacks": 1,
    "alerts": 5,
}  # fmt: skip
SIGNAL_CAP = {"failed_signins": 25, "attacks": 25}
RANKED = 100  # rows per kind

COLUMN: dict[EntityKind, str] = {
    "user": "actor_user_name",
    "ip": "src_endpoint_ip",
    "host": "device_hostname",
}
# Graph filters: an IP or host matches on either side of the event.
WHERE: dict[str, str] = {
    "user": "actor_user_name = $v",
    "ip": "(src_endpoint_ip = $v OR dst_endpoint_ip = $v)",
    "host": "(device_hostname = $v OR src_endpoint_hostname = $v)",
}


def quote(value: str) -> str:
    """A SQL string literal for the Search handoff. The SQL still goes through the guard
    on a read-only connection; doubling quotes keeps the value one literal."""
    return "'" + value.replace("'", "''") + "'"


def lit_list(values: list[str]) -> str:
    """A SQL list literal of quoted strings, for Search handoff SQL."""
    return "[" + ", ".join(quote(v) for v in values) + "]"


def user_filter_sql(m: IdentityMap, keys: list[str]) -> str:
    """Literal SQL selecting every name that counts as one of these person keys."""
    return (
        key_sql("actor_user_name")
        .replace("$id_org", lit_list(m.domains or [""]))
        .join(["list_contains(" + lit_list(keys) + ", ", ")"])
    )


def user_where(keys: list[str]) -> str:
    """The events of everyone with these person keys (needs `$keys` and `$id_org`). A key is
    part of the lower-cased name it came from (D136), so a plain substring test drops other
    people's rows before any name is normalized; the key test then decides."""
    near = " OR ".join(f"contains(lower(actor_user_name), {quote(k)})" for k in keys)
    return f"(({near or 'true'}) AND list_contains($keys, {key_sql('actor_user_name')}))"


def search_sql(where: str) -> str:
    return (
        "SELECT time, severity_id, source_id, device_hostname, actor_user_name, message,"
        " event_id\nFROM events\nWHERE " + where + "\nORDER BY coalesce(time, time_observed) DESC"
    )


# --- rule matches -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Match:
    event_id: str
    level: str
    rule: str


def visible_matches(meta: MetaDB, allowed: list[str] | None) -> list[Match]:
    """Newest rule matches on sources the caller may read, one per rule and event."""
    with meta.connect() as con:
        rows = con.execute(
            "SELECT m.event_id, m.source_id, v.level, v.title, v.rule_id FROM rule_matches m"
            " JOIN rule_runs r ON r.run_id = m.run_id"
            " JOIN rule_versions v ON v.sha256 = r.sha256"
            " ORDER BY m.rowid DESC LIMIT ?",
            (MAX_MATCHES * 2,),
        ).fetchall()
    permitted = None if allowed is None else set(allowed)
    seen: set[tuple[str, str]] = set()
    out: list[Match] = []
    for r in rows:
        if permitted is not None and r["source_id"] not in permitted:
            continue
        key = (str(r["rule_id"]), str(r["event_id"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(Match(str(r["event_id"]), str(r["level"]).lower(), str(r["title"])))
        if len(out) >= MAX_MATCHES:
            break
    return out


# --- entity risk ------------------------------------------------------------------------


@dataclass(slots=True)
class Risk:
    kind: EntityKind
    value: str
    score: int = 0
    critical: int = 0
    high: int = 0
    medium: int = 0
    low: int = 0
    flagged_runs: int = 0
    events: int = 0
    rules: list[str] = field(default_factory=list)
    search_sql: str = ""
    names: list[str] = field(default_factory=list)  # users: the logged names merged here
    # D195: the other signals, each its own column, and the points each part adds.
    failed_signins: int = 0
    mail_rules: int = 0
    consents: int = 0
    attacks: int = 0
    alerts: int = 0
    ai_flags: list[str] = field(default_factory=list)
    parts: dict[str, int] = field(default_factory=dict)


RISK_SQL = """
WITH m AS (SELECT unnest($ids) AS id, unnest($levels) AS lv, unnest($rules) AS rule),
e AS (
  SELECT e.event_id, e.actor_user_name AS u, e.src_endpoint_ip AS ip, e.device_hostname AS h,
         m.lv, m.rule
  FROM events e JOIN m ON e.event_id = m.id
),
x AS (
  SELECT 'user' AS kind, u AS value, lv, rule, event_id FROM e WHERE nullif(u, '') IS NOT NULL
  UNION ALL
  SELECT 'ip', ip, lv, rule, event_id FROM e WHERE nullif(ip, '') IS NOT NULL
  UNION ALL
  SELECT 'host', h, lv, rule, event_id FROM e WHERE nullif(h, '') IS NOT NULL
)
SELECT kind, value,
       count(*) FILTER (WHERE lv = 'critical') AS critical,
       count(*) FILTER (WHERE lv = 'high') AS high,
       count(*) FILTER (WHERE lv = 'medium') AS medium,
       count(*) FILTER (WHERE lv NOT IN ('critical', 'high', 'medium')) AS low,
       count(DISTINCT event_id) AS events,
       list_slice(list(DISTINCT rule ORDER BY rule), 1, 5) AS rules
FROM x GROUP BY 1, 2
LIMIT 5000"""


def _flagged(
    meta: MetaDB, allowed: list[str] | None, scope: QueryScope
) -> dict[tuple[str, str], int]:
    """Flagged schedule runs in the range whose sample names an entity, per entity. Only
    runs that read nothing outside the caller's sources count."""
    with meta.connect() as con:
        rows = con.execute(
            "SELECT started_at, sources_in_scope, columns, sample FROM schedule_runs"
            " WHERE flagged = 1 AND sample IS NOT NULL ORDER BY started_at DESC LIMIT 500"
        ).fetchall()
    permitted = None if allowed is None else set(allowed)
    out: dict[tuple[str, str], int] = {}
    for r in rows:
        started = datetime.fromisoformat(r["started_at"])
        if (scope.start and started < scope.start) or (scope.end and started >= scope.end):
            continue
        read = set(json.loads(r["sources_in_scope"] or "[]"))
        if permitted is not None and not read <= permitted:
            continue
        try:
            columns = list(json.loads(r["columns"] or "[]"))
            sample = list(json.loads(r["sample"] or "[]"))
        except ValueError:
            continue
        named: set[tuple[str, str]] = set()
        for kind, col in COLUMN.items():
            if col not in columns:
                continue
            i = columns.index(col)
            named |= {(kind, str(row[i])) for row in sample if len(row) > i and row[i]}
        for key in named:
            out[key] = out.get(key, 0) + 1
    return out


class Users(NamedTuple):
    total: int  # people, one per Identities key
    at_least: bool  # a lower bound: only the busiest names were read
    accounts: list[Risk]  # machine and service accounts, ranked as the users are
    accounts_total: int
    accounts_at_least: bool = False  # as `at_least`, for the accounts


def entity_risk(
    engine: QueryEngine,
    meta: MetaDB,
    allowed: list[str] | None,
    scope: QueryScope,
    ident: IdentityMap | None = None,
    usage: Any = None,
    ai_people: bool = True,
) -> tuple[dict[EntityKind, list[Risk]], int, list[str], targeted.Split, Users]:
    """Every user, source IP, and host seen in the range (the busiest of each), ranked by
    a score whose parts are rule matches, flagged runs, and the D195 signals, then by
    events; the number of matches considered; sources read; the targeted usernames,
    which are left out of the users (D212); and `Users`: how many people there are (one
    per Identities key, as the user rows are merged; the rows stop at RANKED), whether
    that is a lower bound (only the busiest SEEN_PER_KIND names are read), and the machine
    and service accounts, which are not people (`identity.named_person`, D292) and are
    ranked apart. Without `ai_people` (View people in AI usage, D242) a person's row
    carries no AI Watch flag and counts no AI Watch alert; machines and addresses keep
    theirs."""
    ident = ident or IdentityMap()
    # Each part is named in the Server-Timing header (review item 7).
    with phase("rule_matches"):
        matches = visible_matches(meta, allowed)
    found: dict[tuple[str, str], Risk] = {}
    read: list[str] = [] if scope.sources is None else list(scope.sources)
    signals, read, capped = entity_signals.collect(engine, meta, allowed, scope, ident, usage)
    with phase("alerts"):
        alerts = entity_signals.alert_names(meta, allowed, scope, ai_people)
    for (kind, value), sig in signals.items():
        if kind not in COLUMN:
            continue
        found[(kind, value)] = Risk(
            kind=kind,
            value=value,
            events=sig.events,
            failed_signins=sig.failed_signins,
            mail_rules=sig.mail_rules,
            consents=sig.consents,
            attacks=sig.attacks,
            ai_flags=list(sig.ai_flags) if ai_people or kind != "user" else [],
        )
    if matches:
        with phase("rule_match_query"):
            result = engine.run(
                RISK_SQL,
                scope,
                {
                    "ids": [m.event_id for m in matches],
                    "levels": [m.level for m in matches],
                    "rules": [m.rule for m in matches],
                },
                timeout_s=TIMEOUT_S,
                page=True,
            )
        read = sorted(set(read) | set(result.sources))
        for kind, value, crit, high, med, low, _events, rules in result.rows:
            risk = found.setdefault((kind, str(value)), Risk(kind=kind, value=str(value)))
            risk.critical, risk.high, risk.medium, risk.low = (
                int(crit),
                int(high),
                int(med),
                int(low),
            )
            risk.rules = [str(x) for x in rules or []]
    with phase("flagged_runs"):
        flagged = _flagged(meta, allowed, scope)
    for (kind, value), n in flagged.items():
        risk = found.setdefault((kind, value), Risk(kind=kind, value=value))  # type: ignore[arg-type]  # kind comes from COLUMN keys
        risk.flagged_runs = n
    with phase("people_split"):
        spl = targeted.split(engine, scope, ident)
    read = sorted(set(read) | set(spl.sources))
    merged = [
        r
        for r in _merge_users([r for r in found.values() if r.kind == "user"], ident)
        if ident.key(r.names[0] if r.names else r.value) not in spl.targeted
    ]
    people = [r for r in merged if _a_person(r, ident)]
    accounts = [r for r in merged if not _a_person(r, ident)]
    with phase("scoring"):
        out: dict[EntityKind, list[Risk]] = {
            "user": _rank(people, alerts),
            "ip": _rank(
                [r for r in found.values() if r.kind == "ip" and r.value not in NO_ADDRESS], alerts
            ),
            "host": _rank([r for r in found.values() if r.kind == "host"], alerts),
        }
        users = Users(
            len(people), "user" in capped, _rank(accounts, alerts), len(accounts),
            entity_signals.ACCOUNT in capped,
        )  # fmt: skip
    return out, len(matches), read, spl, users


def _a_person(row: Risk, ident: IdentityMap) -> bool:
    """A merged user row is a person's when any of its names is one, or is linked in
    Identities to one: an administrator who only signed in as Administrator is still
    themselves."""
    return any(persons_name(n, ident) for n in row.names)


def _rank(risks: list[Risk], alerts: list[set[str]]) -> list[Risk]:
    """Scored, best first, RANKED at most."""
    for risk in risks:
        risk.alerts = entity_signals.count_alerts(alerts, [risk.value, *risk.names])
        risk.parts = score_parts(risk)
        risk.score = sum(risk.parts.values())
        if not risk.search_sql:
            risk.search_sql = search_sql(f"{COLUMN[risk.kind]} = {quote(risk.value)}")
    return sorted(risks, key=lambda r: (-r.score, -r.events, r.value))[:RANKED]


def score_parts(r: Risk) -> dict[str, int]:
    """The points each signal adds (D195), only the ones that add any; the score is their
    sum, so the page can show where it came from."""
    rules = (
        WEIGHTS["critical"] * r.critical + WEIGHTS["high"] * r.high
        + WEIGHTS["medium"] * r.medium + r.low
    )  # fmt: skip
    counts = {
        "rule_matches": rules,
        "flagged_runs": FLAG_POINTS * r.flagged_runs,
        "failed_signins": r.failed_signins,
        "mail_rules": r.mail_rules,
        "consents": r.consents,
        "ai_flags": len(r.ai_flags),
        "attacks": r.attacks,
        "alerts": r.alerts,
    }
    parts = {}
    for name, n in counts.items():
        pts = n if name in ("rule_matches", "flagged_runs") else SIGNAL_POINTS[name] * n
        pts = min(pts, SIGNAL_CAP.get(name, pts))
        if pts:
            parts[name] = pts
    return parts


def _merge_users(rows: list[Risk], ident: IdentityMap) -> list[Risk]:
    """One row per person (ADR-0018): names that count as the same person are added up."""
    groups: dict[str, list[Risk]] = {}
    for r in rows:
        groups.setdefault(ident.key(r.value), []).append(r)
    out: list[Risk] = []
    for key, rs in groups.items():
        email = any(ident.org_email(r.value) for r in rs)
        total = Risk(kind="user", value=ident.display(key, email))
        for r in rs:
            total.critical += r.critical
            total.high += r.high
            total.medium += r.medium
            total.low += r.low
            total.events += r.events
            total.flagged_runs += r.flagged_runs
            total.rules = sorted(set(total.rules) | set(r.rules))[:5]
            total.failed_signins += r.failed_signins
            total.mail_rules += r.mail_rules
            total.consents += r.consents
            total.attacks += r.attacks
            total.ai_flags = sorted(set(total.ai_flags) | set(r.ai_flags))
        total.names = sorted({r.value for r in rs})
        total.search_sql = search_sql(user_filter_sql(ident, ident.keys_for(key)))
        out.append(total)
    return out


# --- graph ------------------------------------------------------------------------------


@dataclass(slots=True)
class Card:
    id: str
    lane: int
    label: str
    sublabel: str = ""
    events: int = 0
    matches: int = 0
    max_severity: int = 0
    badges: list[str] = field(default_factory=list)
    search_sql: str | None = None
    group: str = ""  # a heading inside the lane ("MCP servers"); empty for none
    hint: str = ""  # a real line behind a plain label, shown on hover


@dataclass(slots=True)
class Edge:
    source: str
    target: str
    events: int


@dataclass(slots=True)
class Graph:
    mode: Literal["entity", "ai"]
    lanes: list[str]
    cards: list[Card]
    edges: list[Edge]
    more: list[int]  # cards left out per lane
    sources: list[str]


# Lines that differ only in numbers (ports, pids, addresses, ttys) are one activity.
PATTERN = "regexp_replace(message, '[0-9]+', '#', 'g')"
# No message, or a message that is a whole delimited record (a template that mapped no
# message falls back to the payload, such as a vendor CSV line): the activity is named by
# its template instead, never by the masked record.
RECORD_LIKE = (
    "(coalesce(message, '') = '' OR length(message)"
    " - length(replace(replace(message, ',', ''), '|', '')) >= 8)"
)

# Sign-ins are one card per outcome, by the summary's rule (entity_summary), never by
# their text (a whole record is still named by its template, as below): "Accepted
# publickey ... port 41255" and "Disconnected from user ..." are a sign-in and a sign-out,
# not two kinds of sign-in attempt.
# A sign-in attempt: an authentication event that is not a sign-out (OCSF activity 2,
# Logoff: sshd's "Disconnected from user"), so a session's end is not a second sign-in.
# The one rule for every entity page's sign-in counts (entity_summary) and its lanes.
SIGNIN = "class_uid = 3002 AND coalesce(activity_id, 0) <> 2"


def signin_outcome(outcome: str) -> str:
    """Sign-in attempts with this outcome (D279's `access_outcome`): what an entity page's
    Succeeded and Failed numbers count (entity_summary) and its lane's outcome card holds."""
    return f"{SIGNIN} AND {ACCESS_OUTCOME} = '{outcome}'"


FAILED_SIGNIN = signin_outcome("failed")


def failed_class(cls: SignInClass) -> str:
    """A failed Microsoft 365 sign-in of this class (`class_sql`, read as `M365_CLASS`)."""
    return f"template_id = 'm365_signin' AND status_id = 2 AND {M365_CLASS} = '{cls}'"


# Only sign-in lines whose text carries numbers (ports, keys, ids) are named by outcome;
# a fixed line ("User-ID login") keeps its own words.
VARIES = "regexp_matches(coalesce(message, ''), '[0-9]')"
# The lane's sign-ins named by outcome: those, every failed sign-in (what Failed counts),
# and every Microsoft 365 sign-in, whose line is the app's name ("Microsoft Teams"), not
# what happened (PL14, the review of #723). Everything else is never one of them.
BY_OUTCOME = (
    f"({FAILED_SIGNIN} OR (class_uid = 3002 AND (template_id = 'm365_signin'"
    f" OR (NOT {RECORD_LIKE} AND {VARIES}))))"
)
NOT_BY_OUTCOME = f"NOT coalesce({BY_OUTCOME}, false)"
SIGNIN_LABELS = {
    "succeeded": "Sign-in succeeded",
    "failed": "Sign-in failed",
    "not counted": "Sign-in interrupted or expired",
    "other": "Other sign-in event",
    "signed out": "Sign-out",
}

ENTITY_SQL = """
SELECT source_id, class_uid,
       CASE WHEN {BY_OUTCOME} THEN {ACCESS_OUTCOME}
            WHEN {RECORD_LIKE} THEN ''
            ELSE left({PATTERN}, 60) END AS activity,
       CASE WHEN {RECORD_LIKE} AND {NOT_BY_OUTCOME} THEN template_id END AS tpl,
       coalesce(nullif(dst_endpoint_hostname, ''), nullif(dst_endpoint_ip, '')) AS target,
       count(*) AS n,
       count(*) FILTER (WHERE event_id IN (SELECT unnest($ids))) AS m,
       max(coalesce(severity_id, 0)) AS sev,
       -- The line itself when it never varies: "Office 365 Exchange Online", never the
       -- masked "Office # Exchange Online" (owner, 2026-11-08).
       CASE WHEN count(DISTINCT message) = 1 THEN left(min(message), 60) END AS example,
       left(arg_max(message, coalesce(time, time_observed)), 300) AS newest
FROM events
WHERE {where}
GROUP BY 1, 2, 3, 4, 5
ORDER BY n DESC
LIMIT 2000"""

# MCP inventory client ids (scripts/endpoint) as people know them; Claude Code telemetry
# and the inventory's claude_code are one client.
CLIENT_NAMES = {
    "claude_code": "Claude Code",
    "claude_desktop": "Claude Desktop",
    "vscode": "VS Code",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
}

CLASS_NAMES = {
    0: "Other",
    1001: "File activity",
    1006: "Scheduled job activity",
    2001: "Security finding",
    3005: "User access management",
    3006: "Group management",
    4002: "HTTP activity",
    4004: "DHCP activity",
    5001: "Device inventory",
    1007: "Process activity",
    2004: "Detection finding",
    3001: "Account change",
    3002: "Authentication",
    3003: "Authorize session",
    3004: "Entity management",
    4001: "Network activity",
    4003: "DNS activity",
    5020: "Software inventory",
    6003: "API activity",
}


class _Builder:
    """Collects cards and edges, then keeps the largest cards per lane."""

    def __init__(self, lanes: list[str]) -> None:
        self.lanes = lanes
        self.cards: dict[str, Card] = {}
        self.edges: dict[tuple[str, str], int] = {}

    def card(self, lane: int, key: str, label: str, n: int, m: int = 0, sev: int = 0) -> str:
        cid = f"{lane}:{key}"
        c = self.cards.get(cid)
        if c is None:
            c = self.cards[cid] = Card(id=cid, lane=lane, label=label)
        c.events += n
        c.matches += m
        c.max_severity = max(c.max_severity, sev)
        return cid

    def edge(self, a: str, b: str, n: int) -> None:
        self.edges[(a, b)] = self.edges.get((a, b), 0) + n

    def build(self, mode: Literal["entity", "ai"], sources: list[str]) -> Graph:
        keep: set[str] = set()
        more: list[int] = []
        for lane in range(len(self.lanes)):
            in_lane = sorted(
                (c for c in self.cards.values() if c.lane == lane),
                key=lambda c: (-c.matches, -c.events, c.label),
            )
            room = PER_LANE if lane else 5
            keep |= {c.id for c in in_lane[:room]}
            more.append(max(0, len(in_lane) - room))
        cards = [c for c in self.cards.values() if c.id in keep][:MAX_CARDS]
        kept = {c.id for c in cards}
        edges = [Edge(a, b, n) for (a, b), n in self.edges.items() if a in kept and b in kept]
        cards.sort(key=lambda c: (c.lane, -c.matches, -c.events, c.label))
        return Graph(mode, self.lanes, cards, edges, more, sources)


def entity_graph(
    engine: QueryEngine,
    meta: MetaDB,
    allowed: list[str] | None,
    scope: QueryScope,
    kind: Literal["user", "ip", "host"],
    value: str,
    ident: IdentityMap | None = None,
    template_names: dict[str, str] | None = None,
) -> Graph:
    """Entity -> Sources -> Activities -> Targets (ADR-0016 row 5). A user is everyone
    named as the same person (ADR-0018). `template_names` (id to name) labels the
    activities whose lines carry no readable message."""
    ident = ident or IdentityMap()
    ids = [m.event_id for m in visible_matches(meta, allowed)]
    params: dict[str, object] = {"ids": ids or [""]}
    where = WHERE[kind]
    label = value
    if kind == "user":
        keys = ident.keys_for(value)
        where = user_where(keys)
        params |= {"keys": keys, **ident.params()}
    else:
        params["v"] = value
        label = ident.display(ident.key(value), ident.org_email(value))
    result = engine.run(
        ENTITY_SQL.format(
            where=where,
            PATTERN=PATTERN,
            RECORD_LIKE=RECORD_LIKE,
            ACCESS_OUTCOME=ACCESS_OUTCOME,
            BY_OUTCOME=BY_OUTCOME,
            NOT_BY_OUTCOME=NOT_BY_OUTCOME,
        ),
        scope,
        params,
        timeout_s=TIMEOUT_S,
        page=True,
    )
    literal = (
        user_filter_sql(ident, params["keys"])  # type: ignore[arg-type]  # set just above for users
        if kind == "user"
        else WHERE[kind].replace("$v", quote(value))
    )
    b = _Builder(["Entity", "Sources", "Activities", "Targets"])
    root = b.card(0, "root", label, 0)
    b.cards[root].sublabel = {"user": "User", "ip": "IP address", "host": "Host"}[kind]
    if kind == "ip":
        # Who had the address most recently in the range (ADR-0020 row 1).
        at = scope.end or clock.now()
        try:
            holders = lookup(engine, QueryScope(scope.sources), value, at)
        except ParamInvalidError:
            holders = []
        names = [h.name for h in holders if h.kind == "user"][:1]
        names += [h.name for h in holders if h.kind == "host"][:1]
        if names:
            b.cards[root].sublabel = f"IP address · {', '.join(names)}"
    b.cards[root].search_sql = search_sql(literal)
    for source_id, class_uid, activity, tpl, target, n, m, sev, example, newest in result.rows:
        n, m, sev = int(n), int(m), int(sev or 0)
        b.cards[root].events += n
        b.cards[root].matches += m
        b.cards[root].max_severity = max(b.cards[root].max_severity, sev)
        s = b.card(1, str(source_id), str(source_id), n, m, sev)
        b.cards[s].search_sql = search_sql(f"{literal} AND source_id = {quote(str(source_id))}")
        cls = CLASS_NAMES.get(int(class_uid or 0), f"Class {class_uid}")
        if class_uid == 3002 and activity in SIGNIN_LABELS:
            a = b.card(2, f"3002|{activity}", SIGNIN_LABELS[str(activity)], n, m, sev)
            b.cards[a].hint = str(newest or "")
            match = f"{BY_OUTCOME} AND {ACCESS_OUTCOME} = {quote(str(activity))}"
        elif activity:
            a = b.card(2, f"{class_uid}|{activity}", str(example or activity), n, m, sev)
            match = f"left({PATTERN}, 60) = {quote(str(activity))} AND {NOT_BY_OUTCOME}"
        else:
            name = (template_names or {}).get(str(tpl or ""), "")
            a = b.card(2, f"{class_uid}|tpl:{tpl}", name or f"{cls} event", n, m, sev)
            klass = "class_uid IS NULL" if class_uid is None else f"class_uid = {int(class_uid)}"
            match = (
                f"template_id = {quote(str(tpl or ''))} AND {klass} AND {RECORD_LIKE}"
                f" AND {NOT_BY_OUTCOME}"
            )
        b.cards[a].sublabel = cls
        b.cards[a].group = b.cards[a].sublabel
        b.cards[a].search_sql = search_sql(f"{literal} AND {match}")
        b.edge(root, s, n)
        b.edge(s, a, n)
        if target:
            t = b.card(3, str(target), str(target), n, m, sev)
            b.cards[t].group = "IP addresses" if _is_ip(str(target)) else "Hosts"
            b.cards[t].search_sql = search_sql(
                f"{literal} AND (dst_endpoint_hostname"
                f" = {quote(str(target))} OR dst_endpoint_ip = {quote(str(target))})"
            )
            b.edge(a, t, n)
    for c in b.cards.values():
        if c.matches:
            c.badges.append(f"{c.matches} rule {'match' if c.matches == 1 else 'matches'}")
        if c.max_severity >= 4:
            c.badges.append("High severity")
    return b.build("entity", result.sources)


# AI flow: one row per (person, client, tool, destination) with counts. Claude Code
# telemetry, the MCP inventory, and network logs matched to the AI catalog.
def ai_sql(
    pairs_sql: str, where: str, pre: str = "true", by_machine: bool = False, org: str = "$id_org"
) -> str:
    """`pre` filters events early in each branch; `{m}` in it is that branch's machine.
    `by_machine`: each row also says its machine, as a ninth column (`_by_machine`). `org`:
    the organization domains, as `address_ctes` takes them."""
    cc_pre = pre.replace("{m}", "device_hostname")
    net_pre = pre.replace("{m}", MACHINE_EXPR)
    if pre != "true":
        # Rows that name only an address are kept when the address was this person's
        # (logon and User-ID events), so resolution below can name them (ADR-0020 row 1).
        theirs = "SELECT ip FROM addr_user WHERE list_contains($names, lower(who))"
        unnamed = f"{person_sql(WHO_EXPR)} IS NULL"  # as `netr` reads the row (D292)
        net_pre = f"(({net_pre}) OR ({unnamed} AND src_endpoint_ip IN ({theirs})))"
        # One person's rows hold part of a source's day: the line kind is the whole day's.
        net_pre += f" AND {counted_row()}"
    return f"""
WITH cat(service_id, domain) AS (VALUES {pairs_sql}),
{OBS_SQL},
cc AS (
  SELECT {WHO_EXPR} AS who, 'Claude Code' AS client,
         coalesce({MCP_EXPR},
                  json_extract_string(unmapped, '$.attr.tool_name')) AS tool,
         CASE WHEN message IN ('claude_code.api_request', 'claude_code.api_error')
              THEN 'api.anthropic.com' END AS dest,
         TRY_CAST(json_extract_string(unmapped, '$.attr.sensitive_total') AS BIGINT) AS sens,
         device_hostname AS machine, {MCP_EXPR} IS NOT NULL AS mcp
  FROM events WHERE template_id = 'claude_code_otel' AND {cc_pre}
),
inv AS (
  SELECT {WHO_EXPR} AS who,
         coalesce(json_extract_string(unmapped, '$.client'),
                  json_extract_string(unmapped, '$.attr.client'), 'MCP client') AS client,
         message AS tool, nullif(dst_endpoint_hostname, '') AS dest, 0 AS sens,
         device_hostname AS machine, true AS mcp
  FROM events WHERE template_id = 'mcp_inventory' AND {cc_pre}
),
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
  SELECT net.*, hm.service_id FROM net JOIN hm USING (host)
  QUALIFY ({ONE_KIND}) AND (ans IS NULL OR row_number() OVER (
    PARTITION BY source_id, who, shost, ip, dev, host, date_trunc('second', t), ans) = 1)
),
{address_ctes("netm", f"{person_sql('who')} IS NULL OR shost IS NULL", obs=False, org=org)},
netr AS (
  SELECT client, tool, sens, service_id, coalesce({person_sql("who")}, addr.rwho) AS who,
         coalesce(shost, addr.rhost, {address_sql("netm.ip")}, dev) AS machine
  FROM netm {join_addr("netm")}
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
WITH cc AS (
  SELECT {WHO_EXPR} AS who, 'Claude Code' AS client,
         coalesce({MCP_EXPR},
                  json_extract_string(unmapped, '$.attr.tool_name')) AS tool,
         CASE WHEN message IN ('claude_code.api_request', 'claude_code.api_error')
              THEN 'api.anthropic.com' END AS dest,
         TRY_CAST(json_extract_string(unmapped, '$.attr.sensitive_total') AS BIGINT) AS sens,
         device_hostname AS machine, {MCP_EXPR} IS NOT NULL AS mcp
  FROM events WHERE template_id = 'claude_code_otel'
),
inv AS (
  SELECT {WHO_EXPR} AS who,
         coalesce(json_extract_string(unmapped, '$.client'),
                  json_extract_string(unmapped, '$.attr.client'), 'MCP client') AS client,
         message AS tool, nullif(dst_endpoint_hostname, '') AS dest, 0 AS sens,
         device_hostname AS machine, true AS mcp
  FROM events WHERE template_id = 'mcp_inventory'
),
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
) -> tuple[list[Any], list[str]]:
    """The AI flow's rows with closed days from the rollup: Claude Code and MCP inventory
    from events (small, by template; `skip_days` would drop them), the rest from the
    rollup and the days it does not cover, both at once."""
    web_params = {**params, "covered": covered, **fact_range(scope, scope.end or clock.now())}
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
            scope,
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
) -> Graph:
    """People -> AI clients -> Tools and MCP servers -> Destinations (ADR-0016 row 5).
    People are merged by identity (ADR-0018). Without `names` (no View people in AI usage,
    D242) each person is a card keyed by place and labelled with the machine they used
    most (or "Hidden"), and a device card is keyed by its machine: no name in any id,
    label, or search."""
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
    org = lit_list(ident.domains or [""])
    if covered:
        rows, sources = _ai_rows_rolled(
            engine, catalog, scope, where, params, skip, covered, after, not names, org
        )
    else:
        pre = "true"
        if kind == "user" and value:
            # Their raw names come from a cheap distinct scan, so each branch keeps only
            # their events before any host parsing; the exact key test in `where` applies.
            pre = "list_contains($names, lower(coalesce(" + WHO_EXPR + ", {m})))"
            params["names"] = person_names(engine, scope, ident, value)
        result = engine.run(
            ai_sql(catalog_values(catalog.domain_table()), where, pre, not names, org),
            scope,
            params or None,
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
                search_sql(f"dst_endpoint_hostname = {quote(d)}")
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
        elif _is_ip(pkey):
            card.sublabel = "No user name in these logs"
        # A device or address with no person named is shown apart, never as a person
        # (owner, 2026-10-22): addresses, then machine names, each in their own group.
        card.group = (
            "People"
            if named_keys.get(pkey)
            else "Addresses"
            if _is_ip(pkey)
            else "Devices not matched to a person"
        )
        card.search_sql = search_sql(
            f"({user_filter_sql(ident, ident.keys_for(pkey))} OR device_hostname IN"
            f" ({', '.join(quote(r) for r in sorted(raw))}))"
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
            card.sublabel = "No user name in these logs" if _is_ip(device) else ""
            card.group = "Addresses" if _is_ip(device) else "Devices not matched to a person"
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
    lits = ", ".join(quote(m) for m in sorted(machines))
    return search_sql(
        f"(device_hostname IN ({lits}) OR src_endpoint_hostname IN ({lits})"
        f" OR src_endpoint_ip IN ({lits}))"
    )


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def to_json(obj: Any) -> Any:
    """Dataclasses to plain dicts for the API layer."""
    if isinstance(obj, list):
        return [to_json(x) for x in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return {k: to_json(getattr(obj, k)) for k in obj.__dataclass_fields__}
    return obj
