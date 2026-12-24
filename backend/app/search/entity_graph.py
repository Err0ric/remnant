"""The investigator graph of one entity (ADR-0016 row 5): the lane cards and their builder,
which the AI flow (`ai_graph`) fills too, and the one sign-in rule of the entity pages."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from app.ai import drill
from app.ai.addresses import lookup
from app.ai.identity import IdentityMap, person_match
from app.core import clock
from app.core.errors import ParamInvalidError
from app.core.net import is_ip
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.signin_classes import ACCESS_OUTCOME, M365_CLASS, SignInClass
from app.engine.sqltext import inline
from app.meta.db import MetaDB
from app.search.entities import (
    TIMEOUT_S,
    WHERE,
    search_sql,
    visible_matches,
)

MAX_CARDS = 60
PER_LANE = 15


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


def by_outcome(named: bool = True) -> str:
    """The lane's sign-ins named by outcome: those, every failed sign-in (what Failed
    counts), and every Microsoft 365 sign-in, whose line is the app's name ("Microsoft
    Teams"), not what happened (PL14, the review of #723). Not `named` (an address's or a
    host's page without View people in AI usage), every sign-in line that is not a whole
    record: no card there is named by a line (owner, 2026-12-06). Nothing else is one."""
    line = f"(NOT {RECORD_LIKE} AND {VARIES})" if named else f"NOT {RECORD_LIKE}"
    return f"({FAILED_SIGNIN} OR (class_uid = 3002 AND (template_id = 'm365_signin' OR {line})))"


def not_by_outcome(named: bool = True) -> str:
    """Every event the lane does not name by outcome (`by_outcome`): the one rule for the
    cards named by a line or a template and for the summary's Succeeded not on Sign-in
    succeeded (entity_summary), so the two cannot drift."""
    return f"NOT coalesce({by_outcome(named)}, false)"


SIGNIN_LABELS = {
    "succeeded": "Sign-in succeeded",
    "failed": "Sign-in failed",
    "not counted": "Sign-in interrupted or expired",
    "other": "Other sign-in event",
    "signed out": "Sign-out",
}
# Network activity by its outcome (`ACCESS_OUTCOME`), on a lane that names no line: What
# it did's "Allowed" and "Denied".
CONNECTION_LABELS = {
    "allowed": "Connection allowed",
    "denied": "Connection denied",
    "other": "Other connection event",
}
NO_LINE = f"CASE WHEN class_uid = 4001 THEN {ACCESS_OUTCOME} END"

# The newest line; of several at one instant always the same one (the last by its text).
# The one expression for it: the graph's hint and the summary's example line.
NEWEST = "arg_max(message, (coalesce(time, time_observed), message))"

ENTITY_SQL = """
SELECT source_id, class_uid,
       CASE WHEN {BY_OUTCOME} THEN {ACCESS_OUTCOME}
            WHEN {RECORD_LIKE} THEN ''
            ELSE {LINE} END AS activity,
       CASE WHEN {RECORD_LIKE} AND {NOT_BY_OUTCOME} THEN template_id END AS tpl,
       coalesce(nullif(dst_endpoint_hostname, ''), nullif(dst_endpoint_ip, '')) AS target,
       count(*) AS n,
       count(*) FILTER (WHERE event_id IN (SELECT unnest($ids))) AS m,
       max(coalesce(severity_id, 0)) AS sev,
       -- The line itself when it never varies: "Office 365 Exchange Online", never the
       -- masked "Office # Exchange Online" (owner, 2026-11-08).
       CASE WHEN count(DISTINCT message) = 1 THEN left(min(message), 60) END AS example,
       left({NEWEST}, 300) AS newest
FROM events
WHERE {where}
GROUP BY 1, 2, 3, 4, 5
-- A total order: tied rows come back the same on every run, and the cut keeps the same.
ORDER BY n DESC, 1, 2, 3, 4, 5
LIMIT 2000"""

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


def class_name(class_uid: int | None) -> str:
    """An event class's name: What it did's kind (entity_summary) and an activity card's
    group, the one label of a class on an entity page."""
    return CLASS_NAMES.get(int(class_uid or 0), f"Class {class_uid}")


def activity_card(
    class_uid: int | None,
    activity: str | None,
    tpl: str | None,
    example: str | None,
    newest: str | None,
    template_names: dict[str, str],
    named: bool,
) -> tuple[str, str, str, str]:
    """One `ENTITY_SQL` row's activity card: its key, its label, its hint, and its events'
    condition. A sign-in by its outcome, its newest line on hover; a line by its own words,
    only when `named`; a whole record by its template's name. Not `named` (an address's or
    a host's page without View people in AI usage), never by a line's words, since a line
    can name a person (owner, 2026-12-06): a connection by its outcome as a sign-in is
    (What it did's "Denied" is "Connection denied"), any other line by its class, as What
    it did names it (`class_name`)."""
    cls = class_name(class_uid)
    klass = "class_uid IS NULL" if class_uid is None else f"class_uid = {int(class_uid)}"
    if class_uid == 3002 and activity in SIGNIN_LABELS:
        match = f"{by_outcome(named)} AND {ACCESS_OUTCOME} = {drill.lit(str(activity))}"
        return f"3002|{activity}", SIGNIN_LABELS[str(activity)], str(newest or ""), match
    if class_uid == 4001 and not named and activity in CONNECTION_LABELS:
        match = f"{klass} AND NOT {RECORD_LIKE} AND {ACCESS_OUTCOME} = {drill.lit(str(activity))}"
        return f"4001|{activity}", CONNECTION_LABELS[str(activity)], str(newest or ""), match
    if activity:
        match = f"left({PATTERN}, 60) = {drill.lit(activity)} AND {not_by_outcome(named)}"
        return f"{class_uid}|{activity}", str(example or activity), "", match
    if activity is None:  # not `named`, and no sign-in (`by_outcome`) or connection
        return f"{class_uid}|class", cls, "", f"{klass} AND NOT {RECORD_LIKE}"
    name = template_names.get(str(tpl or ""), "")
    match = (
        f"template_id = {drill.lit(str(tpl or ''))} AND {klass} AND {RECORD_LIKE}"
        f" AND {not_by_outcome(named)}"
    )
    return f"{class_uid}|tpl:{tpl}", name or f"{cls} event", "", match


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
                key=lambda c: (-c.matches, -c.events, c.label, c.id),
            )
            room = PER_LANE if lane else 5
            keep |= {c.id for c in in_lane[:room]}
            more.append(max(0, len(in_lane) - room))
        cards = [c for c in self.cards.values() if c.id in keep][:MAX_CARDS]
        kept = {c.id for c in cards}
        edges = [Edge(a, b, n) for (a, b), n in self.edges.items() if a in kept and b in kept]
        cards.sort(key=lambda c: (c.lane, -c.matches, -c.events, c.label, c.id))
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
    named: bool = True,
) -> Graph:
    """Entity -> Sources -> Activities -> Targets (ADR-0016 row 5). A user is everyone
    named as the same person (ADR-0018). `template_names` (id to name) labels the
    activities whose lines carry no readable message. Not `named` (an address's or a
    host's page without View people in AI usage): an address's card says the machine that
    had it, never the person, no activity is named by a line (`activity_card`), and no
    Logs link names or shows anyone (`drill.columns`)."""
    ident = ident or IdentityMap()
    ids = [m.event_id for m in visible_matches(meta, allowed, scope.start, scope.end)]
    params: dict[str, object] = {"ids": ids or [""]}
    where = WHERE[kind]
    label = value
    if kind == "user":
        keys = ident.keys_for(value)
        where, bound = person_match(ident, keys)
        params |= bound
        literal = inline(where, bound)
    else:
        params["v"] = value
        literal = WHERE[kind].replace("$v", drill.lit(value))
        label = ident.display(ident.key(value), ident.org_email(value))
    result = engine.run(
        ENTITY_SQL.format(
            where=where,
            # Not `named`, no line is a card: a connection by its outcome, else its class.
            LINE=f"left({PATTERN}, 60)" if named else NO_LINE,
            NEWEST=NEWEST,
            RECORD_LIKE=RECORD_LIKE,
            ACCESS_OUTCOME=ACCESS_OUTCOME,
            BY_OUTCOME=by_outcome(named),
            NOT_BY_OUTCOME=not_by_outcome(named),
        ),
        scope,
        params,
        timeout_s=TIMEOUT_S,
        page=True,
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
        names = [h.name for h in holders if h.kind == "user" and named][:1]
        names += [h.name for h in holders if h.kind == "host"][:1]
        if names:
            b.cards[root].sublabel = f"IP address · {', '.join(names)}"
    b.cards[root].search_sql = search_sql(literal, named)
    for source_id, class_uid, activity, tpl, target, n, m, sev, example, newest in result.rows:
        n, m, sev = int(n), int(m), int(sev or 0)
        b.cards[root].events += n
        b.cards[root].matches += m
        b.cards[root].max_severity = max(b.cards[root].max_severity, sev)
        s = b.card(1, str(source_id), str(source_id), n, m, sev)
        b.cards[s].search_sql = search_sql(
            f"{literal} AND source_id = {drill.lit(str(source_id))}", named
        )
        key, text, hint, match = activity_card(
            class_uid, activity, tpl, example, newest, template_names or {}, named
        )
        a = b.card(2, key, text, n, m, sev)
        b.cards[a].hint = hint
        b.cards[a].sublabel = class_name(class_uid)
        b.cards[a].group = b.cards[a].sublabel
        b.cards[a].search_sql = search_sql(f"{literal} AND {match}", named)
        b.edge(root, s, n)
        b.edge(s, a, n)
        if target:
            t = b.card(3, str(target), str(target), n, m, sev)
            b.cards[t].group = "IP addresses" if is_ip(str(target)) else "Hosts"
            b.cards[t].search_sql = search_sql(
                f"{literal} AND (dst_endpoint_hostname"
                f" = {drill.lit(str(target))} OR dst_endpoint_ip = {drill.lit(str(target))})",
                named,
            )
            b.edge(a, t, n)
    for c in b.cards.values():
        if c.matches:
            c.badges.append(f"{c.matches} rule {'match' if c.matches == 1 else 'matches'}")
        if c.max_severity >= 4:
            c.badges.append("High severity")
    return b.build("entity", result.sources)
