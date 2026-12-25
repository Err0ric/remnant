"""The Live page (ADR-0059 rows 11 to 13): one check every POLL_S for everyone
with the same source access, and what the page shows beside the picture.

A `Board` counts every event of its sources with Flow's own counter (`flow.py`), so the
Live page and Flow on Logs give one number for one second. It starts with its first viewer
and ends with its last. Boards are told apart by the sources, by whether names are shown,
and by administrator or not (Identities links go by role), so a board never holds a name
that one of its viewers may not see. All SQL here is the server's own.
"""

from __future__ import annotations

import asyncio
import hashlib
import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import structlog
from starlette.concurrency import run_in_threadpool

from app.ai import drill
from app.ai.identity import IdentityMap, IdentityStore, page_map
from app.core import clock
from app.core.errors import AppError, ParamInvalidError, QueryFailedError, log_detail
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.sqltext import lits
from app.search import flow
from app.search import live as lv
from app.search.entity_graph import CLASS_NAMES, class_name
from app.search.flow import BAD

log = structlog.get_logger(__name__)

EVERY_ROW: Final = "SELECT event_id FROM events"
LAST: Final = timedelta(minutes=30)
BAR_S: Final = 10  # one bar of the strip
SUMMARY_EVERY: Final = timedelta(seconds=10)
FAILS: Final = 5  # checks in a row that may fail before the viewers are told
REPLAY_MAX: Final = timedelta(minutes=3)
MINUTES: Final = int(LAST.total_seconds()) // 60
STANDS_OUT: Final = 5  # failed or denied in the last minute, and times the usual
STANDING: Final = 4
CANDIDATES: Final = 500  # the busiest whos of the last minute that are compared
KEEPS_AT: Final = 10  # minutes of the last 30 with a failed sign-in: they keep trying
KEEPING: Final = 20  # of those at most; the page names three and counts the rest
NAMED: Final = 2  # users and hosts of each that are named, the ones tried most
LIST_MAX: Final = flow.WINDOW  # what one read of the list covers
# A flood is listed evenly, not as its last instant: so many events of each second, the
# failed, denied, and High ones first. One read never cuts more than that.
LIST_PER_S: Final = 20
LIST_ROWS: Final = LIST_PER_S * int(LIST_MAX.total_seconds())


@dataclass(frozen=True, slots=True)
class Key:
    """Who shares a board."""

    sources: tuple[str, ...] | None  # None: every source
    named: bool
    role: str  # "admin", or "other"

    @property
    def scope(self) -> list[str] | None:
        return None if self.sources is None else list(self.sources)

    @property
    def mark(self) -> str:
        """The same for the same access, so a page that connects again knows whether what
        it still shows was read with the access it has now."""
        return hashlib.sha256(repr(self).encode()).hexdigest()[:16]


def key_for(allowed: list[str] | None, named: bool, role: str) -> Key:
    sources = None if allowed is None else tuple(sorted(allowed))
    return Key(sources, named, "admin" if role == "admin" else "other")


def _window(engine: QueryEngine, key: Key, select: str, start: datetime, end: datetime,
            people: IdentityMap, name: str, cap: int, more: dict[str, str] | None = None,
            ) -> list[list[Any]]:  # fmt: skip
    """`select` over `m`: every event that happened from `start` until `end`, with Flow's
    columns and `more`; at most `cap` rows. A select that joins linked accounts names the
    Identities values (`flow.who_key`)."""
    columns = {**flow.columns(key.named), **(more or {})}
    tree = lv.with_columns(lv.row_query(EVERY_ROW), columns).where(
        "time_observed >= $since",
        f"{flow.HAPPENED} >= $since",
        f"{flow.HAPPENED} < $until",
        dialect="duckdb",
    )
    res = engine.run(
        # The LIMIT is written out: without one the engine stops at 10,000 rows.
        f"WITH m AS ({tree.sql(dialect='duckdb')}) {select} LIMIT {cap + 1}",
        QueryScope(key.scope, start - lv.LOOKBACK, None),
        {"since": start, "until": end, **(people.sql_values() if "$id_org" in select else {})},
        row_cap=cap, intel=False, name=name,
    )  # fmt: skip
    if res.truncated:
        raise QueryFailedError("Too many events to count at once")
    return res.rows


STRIP_SQL = (
    "SELECT (epoch(_live_s) - epoch($since))::BIGINT // {bar}, count(*),"  # noqa: S608
    f" count(*) FILTER (WHERE {BAD}) FROM m GROUP BY 1 ORDER BY 1"
)
# Counted in SQL: a scan brings more addresses a minute than an answer may hold.
ACTIVE_SQL = (
    "SELECT count(DISTINCT (_live_wk, {key})) FROM m"
    " WHERE _live_wk IN ('person', 'device', 'address')"
)
STANDING_SQL = (
    # By the person (`key`), so a usual under another of their names counts; `w` names them.
    "p AS (SELECT _live_class AS c, {key} AS g, _live_wk AS k, min(_live_who) AS w,"  # noqa: S608
    " (epoch($until) - epoch(_live_s) - 1)::BIGINT // 60 AS ago, count(*) AS n"
    f" FROM m WHERE {BAD} AND _live_wk IN ('person', 'device', 'address') GROUP BY ALL),"
    f" top AS (SELECT c, g, k FROM p WHERE ago = 0 ORDER BY n DESC, c, g, k LIMIT {CANDIDATES})"
    " SELECT p.c, p.w, p.k, p.ago, p.n FROM p JOIN top ON p.c = top.c AND p.g = top.g"
    " AND p.k = top.k"
)


# An address's network: the first three numbers of an IPv4 one ("203.0.113"), since one
# attacker often tries from many addresses beside each other; any other is its own.
_V4 = "^([0-9]+[.][0-9]+[.][0-9]+)[.][0-9]+$"


def network_sql(address: str) -> str:
    return f"coalesce(nullif(regexp_extract({address}, '{_V4}', 1), ''), {address})"


KEEPS_SQL = (
    # Sign-ins only: a firewall's denies from the internet never end, and would fill this.
    f"s AS (SELECT _live_addr AS a, {BAD} AS bad, _live_user AS u, _live_host AS h,"  # noqa: S608
    " (epoch($until) - epoch(_live_s) - 1)::BIGINT // 60 AS ago, count(*) AS n FROM m"
    " WHERE _live_class = 3002 AND _live_addr IS NOT NULL"
    " AND _live_out IN ('failed', 'denied', 'succeeded') GROUP BY ALL),"
    # From outside the Internal networks in Settings. A sign-in that worked counts only from
    # an address that also failed, not from a neighbour of it.
    f" k AS (SELECT a, {network_sql('a')} AS net FROM (SELECT DISTINCT a FROM s WHERE bad)"
    " WHERE NOT is_internal(a)),"
    " t AS (SELECT k.net, s.* FROM s JOIN k ON s.a = k.a),"
    " p AS (SELECT net, count(DISTINCT a) FILTER (WHERE bad) AS addresses, min(a) AS one,"
    " sum(n) FILTER (WHERE bad) AS n, sum(n) FILTER (WHERE NOT bad) AS accepted,"
    " max(ago) FILTER (WHERE bad) AS oldest FROM t GROUP BY net"
    f" HAVING count(DISTINCT ago) FILTER (WHERE bad) >= {KEEPS_AT}"
    f" ORDER BY n DESC, net LIMIT {KEEPING + 1}),"
    " by_user AS (SELECT net, u, sum(n) AS n FROM t WHERE bad AND u IS NOT NULL GROUP BY ALL),"
    " by_host AS (SELECT net, h, sum(n) AS n FROM t WHERE bad AND h IS NOT NULL GROUP BY ALL)"
    " SELECT p.net, p.addresses, p.one, p.n::BIGINT, coalesce(p.accepted, 0)::BIGINT, p.oldest,"
    f" (SELECT list(u ORDER BY n DESC, u)[1:{NAMED}] FROM by_user WHERE net = p.net),"
    " (SELECT count(*) FROM by_user WHERE net = p.net),"
    f" (SELECT list(h ORDER BY n DESC, h)[1:{NAMED}] FROM by_host WHERE net = p.net),"
    " (SELECT count(*) FROM by_host WHERE net = p.net)"
    " FROM p ORDER BY p.n DESC, p.net"
)


def keep_failing(engine: QueryEngine, key: Key, start: datetime, end: datetime,
                 people: IdentityMap) -> dict[str, Any]:  # fmt: skip
    """Internet addresses, those of one network together, that failed to sign in during at
    least KEEPS_AT of the last 30 minutes, and whether they ever got in: an attack that has
    gone on for longer than its own usual never stands out (row 18). A user is named only to
    a viewer who may see people."""
    more = {
        "_live_user": "nullif(trim(actor_user_name), '')" if key.named else "NULL::VARCHAR",
        "_live_host": "nullif(device_hostname, '')",
    }
    rows = _window(
        engine, key, ", " + KEEPS_SQL, start, end, people, "live.keeps", KEEPING + 1, more
    )
    return {
        "more": len(rows) > KEEPING,
        "rows": [
            {
                "network": net, "addresses": addresses, "address": one if addresses == 1 else None,
                "n": n, "accepted": accepted, "minutes": oldest + 1, "users": users or [],
                "users_n": users_n, "hosts": hosts or [], "hosts_n": hosts_n,
            }
            for net, addresses, one, n, accepted, oldest, users, users_n, hosts, hosts_n
            in rows[:KEEPING]
        ],
    }  # fmt: skip


def standing_out(
    rows: Sequence[Sequence[Any]], identities: IdentityMap, role: str
) -> list[dict[str, Any]]:
    """Who failed or was denied far more in the last minute than is usual for them: `rows`
    are (class, who, its kind, minutes ago, events). Their usual is the median of their own
    last 30 minutes; accounts linked to one person count together."""
    ident = page_map(identities, role, [w for _, w, k, *_ in rows if k == "person"])
    minutes: dict[tuple[str, str, str], list[int]] = defaultdict(lambda: [0] * MINUTES)
    for class_uid, who, kind, ago, n in rows:
        name = ident.key(who) if kind == "person" else str(who)
        minutes[(class_name(class_uid), name, kind)][int(ago)] += int(n)
    out: list[dict[str, Any]] = []
    for (what, who, kind), counts in minutes.items():
        usual, now = round(statistics.median(counts)), counts[0]
        if now >= STANDS_OUT and now >= STANDS_OUT * max(1, usual):
            out.append({"kind": what, "who": who, "who_kind": kind, "n": now, "usual": usual})
    out.sort(key=lambda r: (-r["n"], r["kind"], r["who"]))
    return out[:STANDING]


def summary(engine: QueryEngine, key: Key, now: datetime, people: IdentityMap) -> dict[str, Any]:
    """The strip, who is active, and who stands out, up to the playhead."""
    end = now - flow.BEHIND
    end = end.replace(second=end.second // BAR_S * BAR_S, microsecond=0)
    start = end - LAST
    bars = [[0, 0] for _ in range(int(LAST.total_seconds()) // BAR_S)]
    strip = STRIP_SQL.format(bar=BAR_S)
    for i, n, bad in _window(engine, key, strip, start, end, people, "live.strip", len(bars)):
        bars[int(i)] = [int(n), int(bad)]
    minute = end - timedelta(seconds=60)
    who = flow.who_key(key.named)
    active = ACTIVE_SQL.format(key=who)
    ((whos,),) = _window(engine, key, active, minute, end, people, "live.active", 1)
    rows = _window(
        engine, key, ", " + STANDING_SQL.format(key=who), start, end, people, "live.standing",
        CANDIDATES * MINUTES,
    )  # fmt: skip
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bar_s": BAR_S,
        "bars": bars,
        "active": int(whos),
        "standing_out": standing_out(rows, people, key.role),
        "keep_failing": keep_failing(engine, key, start, end, people),
        "names_hidden": not key.named,
    }


def replay(
    engine: QueryEngine, key: Key, start: datetime, end: datetime, now: datetime,
    people: IdentityMap,
) -> list[dict[str, Any]]:  # fmt: skip
    """The seconds from `start` until `end`, in the shape of the live counts."""
    if not timedelta(0) < end - start <= REPLAY_MAX or end > now or start < now - LAST - REPLAY_MAX:
        raise ParamInvalidError("Replay reads up to 3 minutes of the last 30")
    res = engine.run(
        flow.flow_sql(EVERY_ROW, key.named, until=True),
        QueryScope(key.scope, start - lv.LOOKBACK, None),
        {"since": start, "until": end, **(people.sql_values() if key.named else {})},
        row_cap=flow.ROW_CAP, intel=False, name="live.replay",
    )  # fmt: skip
    if res.truncated:
        raise QueryFailedError("Too many kinds of events to count at once")
    return list(flow.seconds(res.rows, people, key.role).values())


COLUMNS = {"source", "kind", "who", "address", "network"}


def pick_where(column: str, values: list[str], rest: bool, named: bool) -> str:
    """The events of one row of the picture: its value, or with `rest` everything that is in
    none of `values`, the rows beside it. A who is "person alice": what it is, then its name."""
    if column not in COLUMNS:
        raise ParamInvalidError("Pick a source, a kind, a who, an address, or a network")
    if column == "kind":
        uids = {name: str(uid) for uid, name in CLASS_NAMES.items()} | {class_name(None): "0"}
        found = [uids.get(v, v.removeprefix("Class ")) for v in values]
        if not all(u.isascii() and u.isdecimal() for u in found):
            raise ParamInvalidError("Unknown kind of event")
        test = f"coalesce(class_uid, 0) IN ({', '.join(found) or 'NULL'})"
        return f"({test}) IS NOT TRUE" if rest else test
    cols = flow.columns(named)
    who = f"{cols['_live_wk']} || ' ' || {cols['_live_who']}"
    if named:  # a person by their Identities key, as the picture counts them
        who = (
            f"CASE {cols['_live_wk']} WHEN 'person' THEN 'person ' || {drill.PERSON} ELSE {who} END"
        )
    address = cols["_live_addr"]
    expr = {
        "source": "source_id", "address": address, "who": who, "network": network_sql(address),
    }[column]  # fmt: skip
    test = f"list_contains({lits(values)}, {expr})"
    return f"({test}) IS NOT TRUE" if rest else test


def _where(where: str) -> str:
    # An event is never placed after it arrived, so the first test only narrows the read.
    happened = flow.HAPPENED
    return (
        f"FROM events\nWHERE {where}\n  AND time_observed >= TIMESTAMPTZ '{{from}}'\n"
        f"  AND {happened} >= TIMESTAMPTZ '{{from}}' AND {happened} < TIMESTAMPTZ '{{to}}'\n"
    )


def _listed(named: bool) -> str:
    """No person column for a viewer without View people in AI usage (D300)."""
    listed = drill.EVENT_COLUMNS.replace("time, ", "time, severity_id, ", 1)
    return drill.columns(listed, named)


def rows_sql(where: str, named: bool) -> str:
    """The events of a list for Open in Logs, newest first by when the picture placed them,
    with `{from}` and `{to}` to fill."""
    return f"SELECT {_listed(named)}\n{_where(where)}ORDER BY {flow.HAPPENED} DESC, event_id DESC"


def list_sql(where: str, named: bool) -> str:
    """The same events for the list itself: the server's own columns first (the second the
    picture draws the event in, how many events that second has, its class and outcome), and
    at most LIST_PER_S events of each second."""
    happened, cols = flow.HAPPENED, flow.columns(named)
    bad = f"{cols['_live_out']} IN ('failed', 'denied')"
    first = f"coalesce({bad}, false) OR {cols['_live_high']}"
    return (
        f"SELECT {happened} AS _live_s, count(*) OVER (PARTITION BY {happened}) AS _live_n,"
        f" class_uid AS _live_class, {cols['_live_out']} AS _live_out,\n{_listed(named)}\n"
        f"{_where(where)}"
        f"QUALIFY row_number() OVER (PARTITION BY {happened}"
        f" ORDER BY ({first}) DESC, event_id DESC) <= {LIST_PER_S}\n"
        f"ORDER BY {happened} DESC, event_id DESC\nLIMIT {LIST_ROWS}"
    )


@dataclass(slots=True)
class Page:
    """One open Live page, for the list under its picture: whose it is, the access it was
    opened with, and what it has been given a list of, each audited once. The rows themselves
    are never kept here or on a `Board`: every read of the list is the viewer's own query."""

    user_id: str
    key: Key
    asked: set[str] = field(default_factory=set)


@dataclass(slots=True)
class Board:
    """One shared check. Each second and the summary carry the number of the check that
    changed them, so a viewer takes what is newer than what they have."""

    key: Key
    counter: flow.FlowCounter
    viewers: int = 0
    seq: int = 0
    seconds: dict[datetime, tuple[int, dict[str, Any]]] = field(default_factory=dict)
    summary: tuple[int, dict[str, Any]] | None = None
    summed: datetime | None = None
    error: str | None = None
    fails: int = 0
    ticked: asyncio.Condition = field(default_factory=asyncio.Condition)

    def check(self, engine: QueryEngine, identities: IdentityStore) -> None:
        now, people = clock.now(), identities.load()
        found = self.counter.check(engine, self.key.scope, now, people)
        # Kept before the summary is asked for: the counter gives a second only once.
        seq, oldest = self.seq + 1, now - flow.BEHIND - flow.WINDOW
        fresh = {datetime.fromisoformat(s["t"]): (seq, s) for s in found}
        # A new dict: the event loop may be reading the one before.
        self.seconds = {t: s for t, s in {**self.seconds, **fresh}.items() if t >= oldest}
        if self.summed is None or now - self.summed >= SUMMARY_EVERY:
            later = summary(engine, self.key, now, people)
            self.summary, self.summed = (seq, later), now
        self.seq = seq

    def since(self, seen: int) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None]:
        """What changed after check `seen`: the check it is up to, seconds, and summary."""
        upto = self.seq  # first: a check that ends meanwhile is given again, never missed
        changed = [s for _, (n, s) in sorted(self.seconds.items()) if n > seen]
        newer = self.summary is not None and self.summary[0] > seen
        return upto, changed, self.summary[1] if newer and self.summary else None


class Boards:
    """The checks running now, one per `Key`. Used on the event loop only."""

    def __init__(
        self, engine: QueryEngine, identities: IdentityStore, poll_s: float = lv.POLL_S
    ) -> None:
        self._engine = engine
        self._identities = identities
        self.poll_s = poll_s
        self.open: dict[Key, Board] = {}
        self.pages: dict[str, Page] = {}  # by the id its stream was given
        self.stopping = False
        self._tasks: set[asyncio.Task[None]] = set()

    def join(self, key: Key) -> Board:
        board = self.open.get(key)
        if board is None:
            begin = (clock.now() - flow.BEHIND - flow.WINDOW).replace(microsecond=0)
            sql = flow.flow_sql(EVERY_ROW, key.named)
            board = self.open[key] = Board(key, flow.FlowCounter(sql, begin, key.role))
            task = asyncio.create_task(self._run(board))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        board.viewers += 1
        return board

    def leave(self, board: Board) -> None:
        board.viewers -= 1

    async def _run(self, board: Board) -> None:
        try:
            while board.viewers > 0 and board.error is None and not self.stopping:
                try:
                    await run_in_threadpool(board.check, self._engine, self._identities)
                    board.fails = 0
                except AppError as exc:
                    # Counts are totals: the next check brings what this one missed.
                    board.fails += 1
                    log.warning("live_tab.check_failed", **log_detail(exc))
                    if board.fails >= FAILS:
                        board.error = str(exc)[:300]
                except Exception as exc:  # viewers are told, never left waiting
                    log.error("live_tab.check_failed", error=type(exc).__name__)
                    board.error = "The live view stopped; open it again"
                async with board.ticked:
                    board.ticked.notify_all()
                await asyncio.sleep(self.poll_s)
        finally:
            # No await between the last look at `viewers` and this: nobody joins a dead board.
            del self.open[board.key]

    async def stop(self) -> None:
        """The server is going down. It waits for its open requests first, and a Live page
        never ends by itself, so its viewers are told to go before that wait."""
        self.stopping = True
        for board in list(self.open.values()):
            async with board.ticked:
                board.ticked.notify_all()

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
