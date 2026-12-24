"""The top of an entity's page (product pass step 2, DESIGN 6.2): what this address, person,
or machine did, in numbers, before any graph.

All of it is SQL over the caller's `events` view through the guard, like the lane graph:
counts, sign-in outcomes, who and what it touched, first and last seen, and the activities
grouped by outcome with a real example line each (not the number-masked pattern).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal

from app.ai import drill
from app.ai.addresses import address_sql
from app.ai.identity import IdentityMap, by_person, people, person_match, shown
from app.core.timing import in_context
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.signin_classes import ACCESS_OUTCOME
from app.engine.sqltext import inline
from app.search.entities import WHERE, search_sql
from app.search.entity_graph import (
    FAILED_SIGNIN,
    NEWEST,
    RECORD_LIKE,
    SIGNIN,
    class_name,
    failed_class,
    not_by_outcome,
    signin_outcome,
)

TIMEOUT_S = 20
Kind = Literal["user", "ip", "host"]

# Sign-ins by outcome for the page's filter (D158): real failures, then each class of a
# Microsoft 365 sign-in that is not counted, then every sign-in.
SLICES: tuple[tuple[str, str, str], ...] = (
    ("failed", "Real failures", FAILED_SIGNIN),
    ("interrupted", "Interrupted", f"{SIGNIN} AND {failed_class('interrupted')}"),
    ("expired", "Expired", f"{SIGNIN} AND {failed_class('expired')}"),
    ("other", "Other", f"{SIGNIN} AND {failed_class('other')}"),
    ("all", "All", SIGNIN),
)
SLICE_COUNTS = ",\n       ".join(f"count(*) FILTER (WHERE {cond})" for _, _, cond in SLICES)
# Failed sign-ins are real failures only: a Microsoft 365 sign-in interrupted, expired, or
# with an unknown code is "not counted" (D158).
TOTALS_SQL = f"""
SELECT count(*),
       count(*) FILTER (WHERE {SIGNIN}),
       count(*) FILTER (WHERE {signin_outcome("succeeded")}),
       count(*) FILTER (WHERE {FAILED_SIGNIN}),
       histogram(nullif(trim(actor_user_name), '')) FILTER (WHERE {SIGNIN}),
       count(DISTINCT {{addr}}) FILTER (WHERE NOT {{service}}),
       min(coalesce(time, time_observed)),
       max(coalesce(time, time_observed)),
       list(DISTINCT source_id),
       count(DISTINCT {{addr}}) FILTER (WHERE {{service}}),
       {SLICE_COUNTS},
       count(*) FILTER (WHERE {signin_outcome("succeeded")} AND {{not_by_outcome}})
FROM {{rows}}
WHERE {{where}}"""  # noqa: S608  # fixed SQL text

# The source address, else the destination, as before; a loopback one is no address (D293)
# and is not replaced by the row's other side.
ADDR = address_sql("coalesce(nullif(src_endpoint_ip, ''), nullif(dst_endpoint_ip, ''))")
# Microsoft 365's own addresses (Exchange Online, SharePoint, the Graph back end) appear on
# server-side records such as mail access by Exchange; they are not where the person was
# (owner, 2026-10-31: "177 seen addresses" in 7 days). Microsoft's AS 8075 when the ASN
# file is installed, else its published Microsoft 365 ranges.
MS_PREFIXES = (
    "2603:10", "2a01:111:", "40.92.", "40.93.", "40.94.", "40.95.", "40.107.", "52.96.",
    "52.97.", "52.98.", "52.99.", "52.100.", "52.101.", "52.102.", "52.103.", "104.47.",
    "13.107.",
)  # fmt: skip
SERVICE = (
    f"(coalesce(ip_asn({ADDR}) = 8075, false) OR "
    + " OR ".join(f"starts_with(lower({ADDR}), '{p}')" for p in MS_PREFIXES)
    + ")"
)

# One row per outcome, kind of activity, user, and target, with a real line as the example.
# Sign-ins and firewall traffic by the access card's own outcome; other events are "other".
OUTCOME = f"CASE WHEN class_uid IN (3002, 4001) THEN {ACCESS_OUTCOME} ELSE 'other' END"
TARGET = "coalesce(nullif(dst_endpoint_hostname, ''), nullif(device_hostname, ''))"
WHO = "nullif(trim(actor_user_name), '')"
ACTIVITIES_SQL = """
SELECT {outcome} AS outcome, coalesce(class_uid, 0) AS class_uid,
       {who} AS who, {target} AS target,
       count(*) AS n, min(coalesce(time, time_observed)) AS first,
       max(coalesce(time, time_observed)) AS last, {example} AS example,
       count({named}) > 0 AS named
FROM {rows}
WHERE {where}
GROUP BY 1, 2, 3, 4
ORDER BY CASE outcome WHEN 'succeeded' THEN 0 WHEN 'failed' THEN 1 ELSE 2 END, n DESC,
         last DESC, who, target, outcome, class_uid
LIMIT 20"""

# The example line: one that names the entity when there is one (a real value, not the
# Windows text "An account failed to log on."), else the newest. Deterministic.
EXAMPLE_NAMED = (
    "arg_max(message, ((CASE WHEN contains(coalesce(message, ''), $v) THEN 1 ELSE 0 END)"
    " * 1e13 + epoch_ms(coalesce(time, time_observed)), message))"
)

# An example line that is a whole delimited record (a vendor CSV payload standing in for a
# message, as Palo Alto USERID lines stored before #425 have) reads instead as a summary of
# its parsed fields: who, the address, and how a mapping was learned. Run only when needed.
RECORD_FIELDS_SQL = """
SELECT message, min(template_id), min(nullif(trim(actor_user_name), '')),
       min(nullif(src_endpoint_ip, '')),
       min(nullif(json_extract_string(unmapped, '$.data_source'), ''))
FROM {rows}
WHERE {where} AND message IN (SELECT unnest($records)) AND {record_like}
GROUP BY 1"""


def either_rows(kind: str) -> str:
    """The events of the address or host `$v` (`WHERE[kind]`), as two arms, each row once:
    as one OR the test is not pushed into the scan, so the record was read for every row in
    range (owner, 2026-11-17: 1.5 s for 56 rows of an address on the 30-day bench lake)."""
    a, b = {"ip": ("src_endpoint_ip", "dst_endpoint_ip"),
            "host": ("device_hostname", "src_endpoint_hostname")}[kind]  # fmt: skip
    return (
        f"(SELECT * FROM events WHERE {a} = $v UNION ALL"  # noqa: S608  # fixed columns; $v is bound
        f" SELECT * FROM events WHERE {b} = $v AND {a} IS DISTINCT FROM $v) AS e"
    )


def is_record(message: str) -> bool:
    """The Python side of `RECORD_LIKE` for a non-empty message."""
    return len(message) - len(message.replace(",", "").replace("|", "")) >= 8


def record_summary(name: str, who: Any, address: Any, learned: Any) -> str:
    """'Palo Alto Networks User-ID: alice at 192.0.2.20, learned from globalprotect'."""
    text = " at ".join(str(v) for v in (who, address) if v)
    if learned:
        text = f"{text}, learned from {learned}" if text else f"learned from {learned}"
    if name:
        text = f"{name}: {text}" if text else name
    return text


# Hosts by every event that names them, the entity's own name aside: the busiest LISTED
# and how many there are in all, the Hosts number. Users come from the totals' sign-ins
# per name (SIGNIN), so "Users tried", its list, and the Sign-ins number agree.
LISTED = 10
TARGETS_SQL = f"""
SELECT {{target}} AS value, count(*) AS n, count(*) OVER () AS total FROM {{rows}}
WHERE {{where}} AND {{target}} IS NOT NULL AND lower({{target}}) <> {{own}} GROUP BY 1
ORDER BY n DESC, value
LIMIT {LISTED}"""  # noqa: S608  # fixed SQL text; the own name is a quoted literal


@dataclass(slots=True)
class Activity:
    outcome: str  # succeeded | failed | other
    kind: str  # class name, "Authentication"
    user: str | None
    target: str | None
    events: int
    first: str | None
    last: str | None
    example: str  # one real line, values intact
    search_sql: str


@dataclass(slots=True)
class Target:
    kind: Literal["host", "user"]
    value: str
    events: int


@dataclass(slots=True)
class SignInSlice:
    key: str  # failed, interrupted, expired, other, all
    label: str
    count: int
    search_sql: str


@dataclass(slots=True)
class Summary:
    kind: Kind
    value: str
    events: int
    sign_ins: int
    succeeded: int
    failed: int
    users: int
    hosts: int
    addresses: int  # where the person or host was: client addresses
    first_seen: str | None
    last_seen: str | None
    sources: list[str]
    activities: list[Activity] = field(default_factory=list)
    targets: list[Target] = field(default_factory=list)
    search_sql: str = ""
    read: list[str] = field(default_factory=list)
    service_addresses: int = 0  # Microsoft 365's own, on server-side records
    # Of `succeeded`, those the lane shows on a card named by their own line ("User-ID
    # login", SPEC) or their template, not on Sign-in succeeded (`not_by_outcome`).
    succeeded_by_line: int = 0
    # The lane names cards by their lines: False on an address's or a host's page without
    # View people in AI usage (`activity_card`), where those are only template cards.
    lines_named: bool = True
    # This entity's sign-ins by outcome, each opening its rows in Search (D158).
    sign_in_slices: list[SignInSlice] = field(default_factory=list)
    # Without View people in AI usage on an address's or a host's page: names were left out
    # (a user on no activity, no user among the targets); the counts are as for every viewer.
    names_hidden: bool = False


def drill_sql(where: str, named: bool = True) -> str:
    """A sign-in list for Search: who (not `named`: no one, `drill.columns`), the app, the
    outcome and its code, interactive or not, the reason, and the address, newest first."""
    from app.search.m365 import SIGNIN_COLUMNS

    return (
        f"SELECT {drill.columns(SIGNIN_COLUMNS, named)}, source_id\nFROM events\nWHERE {where}\n"
        "ORDER BY coalesce(time, time_observed) DESC"
    )


def _iso(v: Any) -> str | None:
    return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v is not None else None)


def entity_summary(
    engine: QueryEngine,
    scope: QueryScope,
    kind: Kind,
    value: str,
    ident: IdentityMap | None = None,
    template_names: dict[str, str] | None = None,
    named: bool = True,
) -> Summary:
    """`template_names` (id to name) names a summary that stands in for a record line.
    Not `named` (an address's or a host's page without View people in AI usage): no
    activity is by a user, so rows of one outcome, kind, and target are one, and their Logs
    links name no one; no user is a target."""
    ident = ident or IdentityMap()
    params: dict[str, object]
    if kind == "user":
        keys = ident.keys_for(value)
        where, params = person_match(ident, keys)
        literal = inline(where, params)
        rows = "events"
    else:
        rows, where = either_rows(kind), "true"
        params = {"v": value}
        literal = WHERE[kind].replace("$v", drill.lit(value))
    # Of Succeeded, those not on Sign-in succeeded: by the lane's rule for this viewer.
    totals_sql = TOTALS_SQL.format(
        rows=rows, where=where, addr=ADDR, service=SERVICE, not_by_outcome=not_by_outcome(named)
    )
    acts_sql = ACTIVITIES_SQL.format(
        rows=rows,
        where=where,
        outcome=OUTCOME,
        who=WHO if named else "CAST(NULL AS VARCHAR)",
        named=WHO,
        target=TARGET,
        example=NEWEST if kind == "user" else EXAMPLE_NAMED,
    )
    # The three run together (owner re-time, 2026-11-01: they ran one after another).
    with ThreadPoolExecutor(max_workers=3) as pool:
        runs = [
            pool.submit(
                in_context(engine.run),
                sql,
                scope,
                bound,
                timeout_s=TIMEOUT_S,
                name=name,
                page=True,
            )
            for name, sql, bound in (
                ("summary.totals", totals_sql, params),
                ("summary.activities", acts_sql, params),
                (
                    "summary.targets",
                    TARGETS_SQL.format(rows=rows, where=where, target=TARGET, own="$own"),
                    {**params, "own": value.lower()},
                ),
            )
        ]
        totals, acts, tgts = (r.result() for r in runs)
    t: list[Any] = (
        list(totals.rows[0]) if totals.rows else [0] * 8 + [[], 0] + [0] * (len(SLICES) + 1)
    )
    activities = []
    hidden = False
    for outcome, class_uid, who, target, n, first, last, example, by in acts.rows:
        hidden |= not named and bool(by)
        # Exactly the row's events: its class and the same outcome rule that grouped it.
        cond = [literal, f"coalesce(class_uid, 0) = {int(class_uid or 0)}"]
        cond.append(f"{OUTCOME} = {drill.lit(str(outcome))}")
        # No user or no target is a group of its own: the link opens only those rows.
        if named:
            cond.append(
                f"trim(actor_user_name) = {drill.lit(str(who))}" if who else f"{WHO} IS NULL"
            )
        cond.append(f"{TARGET} = {drill.lit(str(target))}" if target else f"{TARGET} IS NULL")
        activities.append(
            Activity(
                outcome=str(outcome).replace(" ", "_"),  # the API's spelling: not_counted
                kind=class_name(class_uid),
                user=str(who) if who else None,
                target=str(target) if target else None,
                events=int(n),
                first=_iso(first),
                last=_iso(last),
                example=str(example or ""),
                search_sql=search_sql(" AND ".join(cond), named),
            )
        )
    records = sorted({a.example for a in activities if a.example and is_record(a.example)})
    if records:
        found = engine.run(
            RECORD_FIELDS_SQL.format(rows=rows, where=where, record_like=RECORD_LIKE),
            scope,
            {**params, "records": records},
            timeout_s=TIMEOUT_S,
            name="summary.records",
            page=True,
        )
        plain = {
            str(msg): record_summary(
                (template_names or {}).get(str(tpl or ""), ""), w if named else None, a, ls
            )
            for msg, tpl, w, a, ls in found.rows
        }
        for act in activities:
            act.example = plain.get(act.example, act.example)
    # Users by person (`identity.people`, over the caller's scoped map): one row each,
    # with its names' sign-ins added up, shown by one of the names (`identity.shown`).
    signins = {str(k): int(v) for k, v in dict(t[4] or {}).items() if k}
    persons = by_person(signins, ident)
    # The entity itself is not its own target (a host's own name, a person's own names).
    if kind == "user":
        persons.pop(ident.key(value), None)
    users = sorted(
        (Target("user", shown(ns), sum(signins[x] for x in ns)) for ns in persons.values()),
        key=lambda x: (-x.events, x.value),
    )
    hidden |= not named and bool(users)
    targets = [Target("host", str(v), int(n)) for v, n, _ in tgts.rows]
    targets += users[:LISTED] if named else []
    return Summary(
        kind=kind,
        value=value,
        events=int(t[0] or 0),
        sign_ins=int(t[1] or 0),
        succeeded=int(t[2] or 0),
        failed=int(t[3] or 0),
        users=len(people(signins, ident)),
        hosts=int(tgts.rows[0][2]) if tgts.rows else 0,
        addresses=int(t[5] or 0),
        first_seen=_iso(t[6]),
        last_seen=_iso(t[7]),
        sources=sorted(str(s) for s in (t[8] or [])),
        service_addresses=int(t[9] or 0),
        succeeded_by_line=int(t[10 + len(SLICES)] or 0),
        activities=activities,
        targets=targets,
        search_sql=search_sql(literal, named),
        sign_in_slices=[
            SignInSlice(
                key,
                label,
                int(t[10 + i] or 0),
                drill_sql(f"{literal} AND {cond}", named),
            )
            for i, (key, label, cond) in enumerate(SLICES)
        ],
        read=sorted(set(totals.sources) | set(acts.sources) | set(tgts.sources)),
        names_hidden=hidden,
        lines_named=named,
    )
