"""The hosts, devices, and addresses one person used (owner, 2026-11-03; D197): the
person page's "Hosts and devices" section.

One row per device (`device_hostname` on the person's own records: the machine a sign-in,
login, or agent record came from or landed on) and per source address, with events,
failed sign-ins, and first and last seen. The person is matched under every form of the
name, as on the timeline (`person_match`). Deterministic SQL on the caller's own view.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.ai.addresses import address_sql
from app.ai.identity import IdentityMap, person_match
from app.engine.duckdb import QueryEngine, QueryScope

TIMEOUT_S = 20.0
MAX_ROWS = 100

SQL = f"""
WITH p AS (
  SELECT device_hostname AS h, src_endpoint_ip AS ip, coalesce(time, time_observed) AS t,
         class_uid = 3002 AND status_id = 2 AS fail, source_id
  FROM events WHERE {{mine}}
)
SELECT 'host' AS kind, h AS value, count(*) AS events, count(*) FILTER (WHERE fail),
       min(t), max(t), list(DISTINCT source_id ORDER BY source_id)
FROM p WHERE nullif(h, '') IS NOT NULL GROUP BY h
UNION ALL
SELECT 'ip', ip, count(*), count(*) FILTER (WHERE fail), min(t), max(t),
       list(DISTINCT source_id ORDER BY source_id)
FROM p WHERE {address_sql("ip")} IS NOT NULL GROUP BY ip
ORDER BY 1, 3 DESC, 2
"""  # noqa: S608  # fixed SQL text; the person condition binds its values (`person_match`)


@dataclass(slots=True)
class Used:
    kind: str  # host or ip
    value: str
    events: int
    failed: int
    first_seen: str | None
    last_seen: str | None
    sources: list[str]


@dataclass(slots=True)
class PersonHosts:
    person: str
    hosts: list[Used] = field(default_factory=list)
    addresses: list[Used] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)


def _iso(v: Any) -> str | None:
    return v.isoformat() if isinstance(v, datetime) else (str(v) if v else None)


def person_hosts(
    engine: QueryEngine, scope: QueryScope, ident: IdentityMap, person: str
) -> PersonHosts:
    keys = ident.keys_for(person)
    cond, bound = person_match(ident, keys)
    res = engine.run(SQL.format(mine=cond), scope, bound, timeout_s=TIMEOUT_S, page=True)
    out = PersonHosts(person, sources=list(res.sources))
    for kind, value, events, failed, first, last, sources in res.rows:
        u = Used(str(kind), str(value), int(events), int(failed), _iso(first), _iso(last),
                 [str(s) for s in sources or []])  # fmt: skip
        target = out.hosts if kind == "host" else out.addresses
        if len(target) < MAX_ROWS:
            target.append(u)
    return out
