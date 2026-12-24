"""Drill-through queries for Dashboard numbers (ADR-0039).

Each number carries a Search query template built from the same expressions its count
uses. The page fills `{from}` and `{to}` with the window's bounds as UTC timestamps and
opens Search; Search runs it through the guard on the caller's own view like anything
typed, so nothing here is trusted beyond being readable SQL. Values are SQL string
literals with quotes doubled.
"""

from __future__ import annotations

from collections.abc import Iterable

from app.engine.sqltext import lit as lit
from app.engine.sqltext import lits as lits

TS = "coalesce(time, time_observed)"
BOUNDS = f"{TS} >= TIMESTAMPTZ '{{from}}' AND {TS} < TIMESTAMPTZ '{{to}}'"
MAX_SQL = 18_000  # Search takes 20,000 characters

EVENT_COLUMNS = (
    "time, source_id, device_hostname, actor_user_name, src_endpoint_ip, message, event_id"
)
ADDRESS_COLUMNS = (
    "time, source_id, device_hostname, actor_user_name, src_endpoint_ip,"
    " ip_country(src_endpoint_ip) AS country, ip_org(src_endpoint_ip) AS network,"
    " message, event_id"
)
# The column that names a person in an event row (the acting user, `core/schema.py`).
PERSON_COLUMN = "actor_user_name"


def columns(listed: str, named: bool = True) -> str:
    """A Logs link's columns: `listed`; not `named` (an address's or a host's page without
    View people in AI usage), all but the person column, so the rows the link opens name
    no one and Logs shows no User column (owner, 2026-12-06). One rule for every link of
    those pages: `entities.search_sql`, the sign-in slices, an address's sections."""
    if named:
        return listed
    items: list[str] = []
    depth = start = 0
    for i, ch in enumerate(listed):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and not depth:
            items.append(listed[start:i].strip())
            start = i + 1
    items.append(listed[start:].strip())
    return ", ".join(c for c in items if c != PERSON_COLUMN)


def events(where: str, columns: str = EVENT_COLUMNS) -> str:
    """Event rows matching `where` in the window, newest first."""
    return f"SELECT {columns}\nFROM events\nWHERE {where}\n  AND {BOUNDS}\nORDER BY {TS} DESC"


def grouped(where: str, key: str, label: str, value: str = "count(*)") -> str:
    """One row per `key` (an address, a country) with its count, busiest first."""
    return (
        f"SELECT {key} AS {label}, {value} AS events\nFROM events\nWHERE {where}\n"
        f"  AND {BOUNDS}\nGROUP BY 1\nORDER BY events DESC"
    )


PERSON = "{{person:actor_user_name}}"


def people(where: str) -> str:
    """One row per person (the Identities key, bound for the caller when it runs) with the
    names they were seen under, busiest first: the rows a people count counts."""
    return (
        f"SELECT {PERSON} AS person,"
        " list(DISTINCT actor_user_name ORDER BY actor_user_name) AS names,\n"
        f"       count(*) AS events\nFROM events\nWHERE {where}\n"
        f"  AND {PERSON} IS NOT NULL AND {BOUNDS}\nGROUP BY 1\nORDER BY events DESC, 1"
    )


def any_of(conditions: Iterable[str]) -> str | None:
    """Rules' conditions joined with OR; None when too long for Search."""
    parts = sorted({c for c in conditions if c})
    if not parts:
        return None
    joined = "\n   OR ".join(f"({c})" for c in parts)
    return f"({joined})" if len(joined) < MAX_SQL - 400 else None
