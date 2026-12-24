"""Live counts for Flow (ADR-0059): events per second by source, kind, outcome, and who.

A second is when an event happened, so the page can play events at their own pace BEHIND
the clock; one that arrives later than ON_TIME counts when it arrived. A second's numbers
are totals, never increments (row 4): each check counts the last RECOUNT again and gives
the seconds that changed, so a line that comes late is counted once, in its own second. The
query is the caller's row query with its shape check (`live.row_query`), through the
guard, on their own events view. Names are left out in the SQL for a viewer without View
people in AI usage (D242, D300).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from app.ai.identity import IdentityMap, page_map, person_key
from app.ai.people_view import HIDDEN
from app.core.errors import QueryFailedError
from app.core.times import utc_of
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.persons import person_sql
from app.engine.signin_classes import ACCESS_OUTCOME
from app.search import live as lv
from app.search.entity_graph import class_name

# Loki is read every 30 s and stops 30 s short of now: its lines are up to a minute old.
ON_TIME: Final = timedelta(seconds=70)
BEHIND: Final = timedelta(seconds=75)  # how far behind the clock the page plays
WINDOW: Final = timedelta(seconds=60)  # what the page shows at once
# Everything the page still holds: a late line, and a name that has only now become one of
# the busiest, correct every second on screen.
RECOUNT: Final = BEHIND + WINDOW
WHO_PER_S: Final = 40  # groups a second that keep their who; the rest fold (row 6)
# The busiest names and addresses of any minute the page can show, and those with the most
# failed or denied, never fold: it shows eight, and a number beside a name is all of its
# events. Minutes are told apart every STEP_S seconds.
TOP: Final = 12
STEP_S: Final = 20
GROUPS_PER_S: Final = 200  # and past this many in one second the smallest fold anyway
BAD: Final = "_live_out IN ('failed', 'denied')"
ROW_CAP: Final = 50_000  # written into the SQL: without a LIMIT the engine stops at 10,000

HAPPENED: Final = (
    "date_trunc('second', CASE WHEN time <= time_observed AND time_observed - time"
    f" <= INTERVAL {int(ON_TIME.total_seconds())} SECOND THEN time ELSE time_observed END)"
)
_PERSON = f"nullif(trim({person_sql('actor_user_name')}), '')"
_ADDRESS = "coalesce(nullif(src_endpoint_ip, ''), nullif(device_ip, ''))"
# The machine an event came from: the source endpoint first, since on a firewall or a
# collector the reporting device is not who did it.
_MACHINE = (
    "coalesce(nullif(src_endpoint_hostname, ''), nullif(src_endpoint_ip, ''),"
    " nullif(device_hostname, ''), nullif(device_ip, ''))"
)
_MACHINE_KIND = (
    f"CASE WHEN {_MACHINE} IS NULL THEN 'none' WHEN {_MACHINE} = {_ADDRESS} THEN 'address'"
    " ELSE 'device' END"
)


def _who(named: bool) -> tuple[str, str]:
    """(who, its kind). Not `named`: an event's person only decides between Hidden and
    nobody, and is never selected."""
    if named:
        return (
            f"coalesce({_PERSON}, {_MACHINE})",
            f"CASE WHEN {_PERSON} IS NOT NULL THEN 'person' ELSE {_MACHINE_KIND} END",
        )
    hidden = f"{_MACHINE} IS NULL AND {_PERSON} IS NOT NULL"
    return (
        f"CASE WHEN {hidden} THEN '{HIDDEN}' ELSE {_MACHINE} END",
        f"CASE WHEN {hidden} THEN 'hidden' ELSE {_MACHINE_KIND} END",
    )


def columns(named: bool) -> dict[str, str]:
    """What an event is counted by, as the server's own columns of a row query."""
    who, who_kind = _who(named)
    return {
        "_live_s": HAPPENED,
        "_live_src": "source_id",
        "_live_class": "class_uid",
        "_live_out": ACCESS_OUTCOME,
        "_live_high": "coalesce(severity_id, 0) >= 4",
        "_live_who": who,
        "_live_wk": who_kind,
        "_live_addr": _ADDRESS,
    }


def who_key(named: bool) -> str:
    """One value for each who, to rank and count by: a person's linked accounts are one
    (ADR-0018). It never leaves the query; a named one reads the Identities values."""
    if not named:
        return "_live_who"
    return f"CASE _live_wk WHEN 'person' THEN {person_key('_live_who')} ELSE _live_who END"


def _top(*by: str) -> str:
    """Who (or which address) never folds, from the counted groups `g`: the TOP of each
    minute that ends on a step."""
    cols = ", ".join(by)
    steps = int(WINDOW.total_seconds()) // STEP_S
    later = ", ".join(f"({i})" for i in range(steps))
    # S608 (here and below): only this module's names, and the caller's SQL is the parsed
    # tree, written back, and is guarded like any query.
    return (
        f"SELECT DISTINCT {cols} FROM (SELECT {cols} FROM"  # noqa: S608
        f" (SELECT {cols}, step + later AS step, sum(n) AS n, sum(bad) AS bad FROM"
        f" (SELECT {cols}, epoch(_live_s)::BIGINT // {STEP_S} AS step, sum(n) AS n,"
        f" coalesce(sum(n) FILTER (WHERE {BAD}), 0) AS bad FROM g"
        f" WHERE {by[0]} IS NOT NULL GROUP BY ALL), (VALUES {later}) AS v(later) GROUP BY ALL)"
        f" QUALIFY row_number() OVER (PARTITION BY step ORDER BY n DESC, {cols}) <= {TOP}"
        f" OR (bad > 0 AND row_number() OVER (PARTITION BY step ORDER BY bad DESC, {cols})"
        f" <= {TOP}))"
    )


def flow_sql(sql: str, named: bool, until: bool = False) -> str:
    """The row query `sql` as counts per second from `$since` on, `until` before `$until`.
    A `named` one also reads the Identities values, which `sql` itself may not
    name (`params.refuse_bound`)."""
    tree = lv.with_columns(lv.row_query(sql), columns(named))
    # An event is never placed after it arrived, so the first test only narrows the read.
    tree = tree.where("time_observed >= $since", f"{HAPPENED} >= $since", dialect="duckdb")
    if until:
        tree = tree.where(f"{HAPPENED} < $until", dialect="duckdb")
    lane = "_live_s, _live_src, _live_class, _live_out, _live_high"
    who = "_live_who, _live_wk, _live_addr"
    # Apart from each other: one account hit from thousands of addresses keeps its number,
    # and so does one address that tries thousands of accounts.
    kept = f"(rk <= {WHO_PER_S} OR (_live_key, _live_wk) IN (SELECT (_live_key, _live_wk) FROM w))"  # noqa: S608
    kept_addr = f"(rk <= {WHO_PER_S} OR _live_addr IN (SELECT _live_addr FROM a))"  # noqa: S608
    fits = f"rk <= {GROUPS_PER_S}"
    return (
        f"WITH m AS ({tree.sql(dialect='duckdb')}),"  # noqa: S608
        f" c AS (SELECT {lane}, {who}, count(*) AS n FROM m GROUP BY ALL),"
        # Each name's key once, not once a row: a flood repeats few names many times.
        f" p AS (SELECT *, {who_key(named)} AS _live_key"
        " FROM (SELECT DISTINCT _live_who, _live_wk FROM c)),"
        " g AS (SELECT c.*, p._live_key FROM c LEFT JOIN p"
        " ON c._live_who = p._live_who AND c._live_wk = p._live_wk),"
        f" w AS ({_top('_live_key', '_live_wk')}), a AS ({_top('_live_addr')}),"
        " r AS (SELECT *, row_number() OVER (PARTITION BY _live_s"
        f" ORDER BY n DESC, {lane}, {who}) AS rk FROM g),"
        f" f AS (SELECT {lane}, CASE WHEN {kept} THEN _live_who END AS _live_who,"
        f" CASE WHEN {kept} THEN _live_wk ELSE 'others' END AS _live_wk,"
        f" CASE WHEN {kept_addr} THEN _live_addr END AS _live_addr,"
        f" sum(n) AS n, count(*) FILTER (WHERE NOT ({kept})) AS folded"
        " FROM r GROUP BY 1, 2, 3, 4, 5, 6, 7, 8),"
        " z AS (SELECT *, row_number() OVER (PARTITION BY _live_s"
        f" ORDER BY n DESC, {lane}, {who}) AS rk FROM f)"
        f" SELECT {lane}, CASE WHEN {fits} THEN _live_who END,"
        f" CASE WHEN {fits} THEN _live_wk ELSE 'others' END,"
        f" CASE WHEN {fits} THEN _live_addr END, sum(n)::BIGINT,"
        f" (sum(folded) + count(*) FILTER (WHERE NOT ({fits}) AND _live_wk <> 'others'))::BIGINT"
        " FROM z GROUP BY 1, 2, 3, 4, 5, 6, 7, 8 ORDER BY 1, 9 DESC, 2, 3, 4, 5, 6, 7, 8"
        f" LIMIT {ROW_CAP + 1}"
    )


def groups(
    rows: Iterable[Sequence[Any]], identities: IdentityMap, role: str | None
) -> list[tuple[datetime, dict[str, Any]]]:
    """Each row of `columns` as (its second, what the page groups it by). One person seen
    under two linked names is one who (ADR-0018)."""
    rows = list(rows)
    ident = page_map(identities, role, [r[5] for r in rows if r[6] == "person"])
    return [
        (
            utc_of(t),
            {
                "source": str(source),
                "kind": class_name(class_uid),
                "outcome": outcome,
                "high": bool(high),
                "who": ident.key(who) if who_kind == "person" else who,
                "who_kind": who_kind,
                "address": address,
            },
        )
        for t, source, class_uid, outcome, high, who, who_kind, address, *_ in rows
    ]


def seconds(
    rows: list[list[Any]], identities: IdentityMap, role: str | None
) -> dict[datetime, dict[str, Any]]:
    """`flow_sql`'s rows as the seconds the page takes, oldest first."""
    sums: dict[datetime, dict[tuple[Any, ...], dict[str, Any]]] = defaultdict(dict)
    for (t, group), (*_, n, folded) in zip(groups(rows, identities, role), rows, strict=True):
        have = sums[t].setdefault(tuple(group.values()), {**group, "n": 0, "folded": 0})
        have["n"] += int(n)
        have["folded"] += int(folded)
    return {
        t: {"t": t.isoformat(), "n": sum(g["n"] for g in found.values()),
            "groups": list(found.values())}
        for t, found in sorted(sums.items())
    }  # fmt: skip


@dataclass(slots=True)
class FlowCounter:
    """One stream's counts: what was last sent for each second still being recounted."""

    sql: str
    begin: datetime  # nothing before this second is counted
    role: str | None
    checked: datetime | None = None
    counted: int = 0  # events counted so far, for the audit row
    _sent: dict[datetime, dict[str, Any]] = field(default_factory=dict)

    def check(
        self,
        engine: QueryEngine,
        sources: list[str] | None,
        now: datetime,
        identities: IdentityMap,
    ) -> list[dict[str, Any]]:
        """The seconds whose counts changed since the last check, oldest first."""
        since = self.begin
        if self.checked is not None:  # from the last check, however long ago it was
            since = max(since, (self.checked - RECOUNT).replace(microsecond=0))
        start = since - lv.LOOKBACK
        res = engine.run(
            self.sql, QueryScope(sources, start, None),
            lv.bound(self.sql, since, start, identities.sql_values()),
            row_cap=ROW_CAP, intel=False, name="search.flow",
        )  # fmt: skip
        if res.truncated:  # never a short count shown as a whole one
            raise QueryFailedError("Too many kinds of events to count at once; narrow the search")
        found = seconds(res.rows, identities, self.role)
        changed = []
        for t, second in found.items():
            old = self._sent.get(t)
            if second != old:
                self.counted += second["n"] - (old["n"] if old else 0)
                changed.append(second)
        self._sent = {t: s for t, s in {**self._sent, **found}.items() if t >= since}
        self.checked = now
        return changed
