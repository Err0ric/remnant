"""The first-seen record (ADR-0058 decision row 3, ADR-0035 row 7 as amended): when each AI
service and MCP server was first seen, per source, in `meta.sqlite`, so First seen and New
MCP server are judged against more than the days the lake still keeps.

The AI rollup writes it whenever it indexes a day and reads it with the day manifests
(`AiRollup.first_seen`), which every page's `flags.first_ever` reads. Keys and times only:
no person, device, or address, and agent keys are not kept. An MCP server name comes from
events; it is compared here, never printed from here (T103). Only a configured source's
rows are written, and they go with the source (`SourceStore.delete`), so a day of a removed
source that the rollup builds again before it ages out writes nothing back. A catalog
change (ADR-0035 row 5) clears the service keys it touches (`match_with`), so those are
judged from the days kept, as the days built again fill them. The record began with the
oldest day of a configured source the rollup has indexed, or today at a first fill before
any: a day indexed later, such as older lines loaded after the first fill, moves it back.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from sqlite3 import Connection

from app.meta.db import MetaDB

KEPT = ("service:", "mcp:")


def _put(con: Connection, firsts: Iterable[tuple[str, Mapping[str, datetime]]]) -> set[str]:
    """Keep the earliest time of each kept key of configured sources; the configured ids."""
    configured = {r[0] for r in con.execute("SELECT source_id FROM sources")}
    con.executemany(
        "INSERT INTO ai_first_seen (source_id, key, first_at) VALUES (?, ?, ?)"
        " ON CONFLICT (source_id, key) DO UPDATE SET first_at = min(first_at, excluded.first_at)",
        [
            # One width, so text order is time order.
            (sid, k, t.astimezone(UTC).isoformat(timespec="microseconds"))
            for sid, first in firsts
            if sid in configured
            for k, t in first.items()
            if k.startswith(KEPT)
        ],
    )
    return configured


def _touched(before: set[tuple[str, str]], now: set[tuple[str, str]]) -> set[str]:
    """Services whose hosts a change of these pairs can move: the longest domain wins a host
    (`usage.HOST_MATCH_SQL`), so each with a changed domain or one under or over it."""
    changed = {d for _, d in before ^ now}
    return {
        s
        for s, d in before | now
        if any(d == c or d.endswith("." + c) or c.endswith("." + d) for c in changed)
    }


class FirstSeenRecord:
    def __init__(self, meta: MetaDB) -> None:
        self._meta = meta

    def add(self, source_id: str, day: date, first: Mapping[str, datetime]) -> None:
        """A day the rollup indexed: its first time of each service and MCP server. The
        record began no later than the day (min of NULL stays NULL until the first fill)."""
        with self._meta.connect() as con:
            if source_id in _put(con, [(source_id, first)]):
                con.execute(
                    "UPDATE install_settings SET ai_first_seen_from ="
                    " min(ai_first_seen_from, ?) WHERE id = 1",
                    (day.isoformat(),),
                )

    def start(self, days: Sequence[tuple[str, date, Mapping[str, datetime]]], today: date) -> None:
        """The first fill, from every (source, day, first times) the rollup holds; the
        record began with the oldest day of a configured source, or today."""
        with self._meta.connect() as con:
            configured = _put(con, [(sid, first) for sid, _, first in days])
            began = min((d for sid, d, _ in days if sid in configured), default=today)
            con.execute(
                "INSERT INTO install_settings (id, ai_first_seen_from) VALUES (1, ?)"
                " ON CONFLICT (id) DO UPDATE SET ai_first_seen_from = excluded.ai_first_seen_from"
                " WHERE ai_first_seen_from IS NULL",
                (began.isoformat(),),
            )

    def match_with(self, pairs: Iterable[tuple[str, str]]) -> None:
        """The catalog's (service, domain) pairs, before the rollup builds any day again. A
        change clears the service keys it touches in every source: their times were judged
        with other domains, and the days built again fill them from the days kept."""
        now = sorted(set(pairs))
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT ai_first_seen_domains FROM install_settings WHERE id = 1"
            ).fetchone()
            if row and row[0] is not None:
                before = {(s, d) for s, d in json.loads(row[0])}
                if before == set(now):
                    return
                con.executemany(
                    "DELETE FROM ai_first_seen WHERE key = ?",
                    [(f"service:{s}",) for s in sorted(_touched(before, set(now)))],
                )
            con.execute(
                "INSERT INTO install_settings (id, ai_first_seen_domains) VALUES (1, ?)"
                " ON CONFLICT (id) DO UPDATE SET"
                " ai_first_seen_domains = excluded.ai_first_seen_domains",
                (json.dumps(now),),
            )

    def began(self) -> date | None:
        """The first day the record holds; None before its first fill."""
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT ai_first_seen_from FROM install_settings WHERE id = 1"
            ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None

    def read(self, sources: list[str] | None) -> dict[str, datetime]:
        """Key -> its earliest first time over these sources (None: all)."""
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT key, min(first_at) FROM ai_first_seen WHERE ?1 IS NULL"
                " OR source_id IN (SELECT value FROM json_each(?1)) GROUP BY key",
                (None if sources is None else json.dumps(sources),),
            ).fetchall()
        return {k: datetime.fromisoformat(t) for k, t in rows}
