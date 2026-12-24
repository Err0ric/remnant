"""Entity risk (ADR-0016 rows 4, 7); the graphs are `entity_graph` and `ai_graph`.

Every number comes from the caller's `events` view through the engine and its guard, with
values bound as parameters. Rule matches live in the metadata database; only matches on
sources the caller may read are used, and only events still in the caller's view and time
range are counted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, NamedTuple

from app.ai import drill
from app.ai.addresses import NO_ADDRESS
from app.ai.identity import IdentityMap, person_match, persons_name
from app.core.timing import phase
from app.detect.matches import Match as Match  # read from here by other modules
from app.detect.matches import visible_matches as visible_matches
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.sqltext import inline
from app.meta.db import MetaDB
from app.search import entity_signals, targeted

EntityKind = Literal["user", "ip", "host"]
TIMEOUT_S = 20.0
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


SEARCH_COLUMNS = "time, severity_id, source_id, device_hostname, actor_user_name, message, event_id"


def search_sql(where: str, named: bool = True) -> str:
    """An entity page's rows for Logs; not `named`, with no person column (`drill.columns`)."""
    return (
        f"SELECT {drill.columns(SEARCH_COLUMNS, named)}\nFROM events\nWHERE "
        + where
        + "\nORDER BY coalesce(time, time_observed) DESC"
    )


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
ORDER BY 1, 2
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
        matches = visible_matches(meta, allowed, scope.start, scope.end)
    found: dict[tuple[str, str], Risk] = {}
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
            risk.search_sql = search_sql(f"{COLUMN[risk.kind]} = {drill.lit(risk.value)}")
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
        total.search_sql = search_sql(inline(*person_match(ident, ident.keys_for(key))))
        out.append(total)
    return out


def to_json(obj: Any) -> Any:
    """Dataclasses to plain dicts for the API layer."""
    if isinstance(obj, list):
        return [to_json(x) for x in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return {k: to_json(getattr(obj, k)) for k in obj.__dataclass_fields__}
    return obj
