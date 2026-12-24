"""Live mode on Search (ADR-0036): follow new event rows of one query.

The server keeps the cursor (newest `time_observed` sent, and the event ids sent at that
instant), polls every POLL_S on the caller's events view built at the start, through the
guard, on the read-only connection (rules 7 and 13), and pushes rows as server-sent
events. Only row queries qualify (row 2). At most MAX_STREAMS per user across browser,
CLI, and TUI (row 5), and those and the person's Live pages together at most
`server.live_per_user` (ADR-0059); each search stops after the administrator's time limit.
Start and stop are audited once each (row 6); polls are not.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.core.errors import ConflictError, QueryRejectedError
from app.core.times import utc_of
from app.engine.duckdb import QueryEngine, QueryScope
from app.ingest.connectors import anthropic, loki, m365
from app.meta.db import MetaDB
from app.search.params import RESERVED, compile_sql, placeholders, uses_identities

POLL_S = 2.0
LAG_EVERY_S = 10.0
MAX_STREAMS = 2
PUSH_ROWS = 500  # rows per push; the rest wait for the next poll
STOP_ROWS = 1_000  # more new rows than this in one poll stops the stream
OPEN_END = datetime(9999, 1, 1, tzinfo=UTC)
LOOKBACK = timedelta(days=1)  # event time window the cursor reads (partition pruning)
DEFAULT_LIMIT_MIN = 30
NOT_LIVE = "Live works on event rows. Remove {what}, or use Run."
MSG_LIMIT = "Live stopped after {minutes} minutes. Resume to keep following."
MSG_ACCESS = "Your access changed; start Live again."
MSG_BACKFILL = "More than 1,000 events since you paused; showing the newest 1,000."
MSG_FILL = "More than 1,000 events in the minutes before Live started; showing the newest 1,000."
MSG_FLOOD = "Too many new events for the table: it shows the newest. The counts stay exact."
MSG_TOO_MANY = "More than 1,000 new events in {secs:g} seconds; narrow the search."
MSG_FULL = (
    "You have {n} live view{s} open ({what}), the most one person can have at once."
    " Close one, then retry."
)
Client = Literal["browser", "cli", "tui"]
PULL_EVERY = {
    "m365": m365.POLL_EVERY,
    "anthropic": anthropic.POLL_EVERY,
    "loki": loki.POLL_EVERY,
}
CLIENT_LABEL = {"browser": "Search in a browser", "cli": "tail -f", "tui": "the TUI tail pane"}


def row_query(sql: str) -> exp.Select:
    """The query's tree, or QueryRejectedError saying why Live cannot follow it (row 2).
    `{{start}}` and `{{end}}` get their values from `bound`."""
    names = placeholders(sql)
    if uses_identities(sql):
        raise QueryRejectedError("Live does not follow {{person:...}} or {{org_domains}} queries")
    if names - RESERVED:
        raise QueryRejectedError("Live takes no parameters other than {{start}} and {{end}}")
    text = compile_sql(sql).strip().rstrip(";").strip()
    try:
        trees = [t for t in sqlglot.parse(text, read="duckdb") if t is not None]
    except SqlglotError as exc:
        raise QueryRejectedError("Could not parse SQL as a single SELECT statement") from exc
    if len(trees) != 1:
        raise QueryRejectedError("Only one statement is allowed per query")
    tree = trees[0]
    if not isinstance(tree, exp.Select):
        raise QueryRejectedError(NOT_LIVE.format(what="UNION"))
    checks: list[tuple[bool, str]] = [
        (tree.args.get("with_") is not None or tree.args.get("with") is not None, "WITH"),
        (tree.args.get("group") is not None, "GROUP BY"),
        (tree.args.get("having") is not None, "HAVING"),
        (tree.args.get("distinct") is not None, "DISTINCT"),
        (tree.args.get("limit") is not None, "LIMIT"),
        (tree.args.get("joins") is not None and bool(tree.args.get("joins")), "the JOIN"),
        (tree.find(exp.AggFunc) is not None, "the aggregate"),
        (tree.find(exp.Window) is not None, "the window function"),
    ]
    for bad, what in checks:
        if bad:
            raise QueryRejectedError(NOT_LIVE.format(what=what))
    tables = [t for t in tree.find_all(exp.Table)]
    source = tree.find(exp.From)
    if (
        len(tables) != 1
        or tables[0].name != "events"
        or source is None
        or source.this is not tables[0]
        or len(list(tree.find_all(exp.Query))) != 1  # one in EXISTS is no exp.Subquery
    ):
        raise QueryRejectedError(NOT_LIVE.format(what="subqueries and other tables"))
    # `events` as it is, under any one name. With its columns renamed or pivoted away, the
    # server's columns would read the caller's in their place: a typed name would be counted
    # as one seen, and shown with its Identities link (T70, D219).
    alias = tables[0].args.get("alias")
    reshaped = {k for k, v in tables[0].args.items() if v} - {"this", "db", "alias", "sample"}
    if reshaped or (alias is not None and alias.args.get("columns")):
        raise QueryRejectedError(NOT_LIVE.format(what="the column list or PIVOT after events"))
    # However it is written (`:id_from` is `$id_from` to DuckDB), a value is one of ours (T70).
    if any(p.name not in RESERVED for p in tree.find_all(exp.Placeholder, exp.Parameter)):
        raise QueryRejectedError("Live takes no parameters other than {{start}} and {{end}}")
    # The server's own columns (`with_columns`): said here, not as a column that is missing.
    if any(i.name.lower().startswith("_live_") for i in tree.find_all(exp.Identifier)):
        raise QueryRejectedError("Names starting with _live_ are reserved")
    tree.set("order", None)
    return tree


def with_columns(tree: exp.Select, columns: dict[str, str]) -> exp.Select:
    """The query with the server's own columns (SQL by name) before the caller's. First,
    because of two columns with one name the first keeps it, and DuckDB can give a caller's
    column a name that is nowhere in the text (from JSON, or by COLUMNS)."""
    own = [exp.alias_(exp.maybe_parse(e, dialect="duckdb"), n) for n, e in columns.items()]
    tree.set("expressions", own + (tree.expressions or [exp.Star()]))
    return tree


def live_sql(sql: str, newest: bool = False, tags: dict[str, str] | None = None) -> str:
    """The query as a follow query: the cursor columns, then `tags` (ADR-0059), then the
    caller's, and the cursor condition. The engine still guards the result."""
    cursor = {"_live_t": "time_observed", "_live_id": "event_id"}
    tree = with_columns(row_query(sql), {**cursor, **(tags or {})})
    tree = tree.where("time_observed >= $since", append=True, copy=False)
    order = ("1 DESC", "2 DESC") if newest else ("1", "2")  # the cursor, by position
    tree = tree.order_by(*order, copy=False).limit(STOP_ROWS + 1, copy=False)
    return tree.sql(dialect="duckdb")


def bound(
    sql: str, since: datetime, start: datetime, more: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The values `sql` (from `live_sql` or `flow.flow_sql`) names: the cursor, and for
    `{{start}}` and `{{end}}` the start of what the stream reads and an open end; of `more`
    (the server's own values), those it names."""
    values = {**(more or {}), "since": since, "start": start, "end": OPEN_END}
    tree = sqlglot.parse_one(sql, read="duckdb")
    named = {p.name for p in tree.find_all(exp.Placeholder)}
    return {k: v for k, v in values.items() if k in named}


def sql_hash(sql: str) -> str:
    return hashlib.sha256(sql.encode()).hexdigest()


@dataclass(slots=True)
class Stream:
    stream_id: str
    user_id: str
    client: Client
    started_at: datetime
    window: str | None = None
    stop: threading.Event = field(default_factory=threading.Event)

    def describe(self) -> str:
        return f"{CLIENT_LABEL[self.client]} since {self.started_at.strftime('%H:%M')} UTC"


class LiveRegistry:
    """What each person has open: live searches (row 5) and Live pages (ADR-0059), counted
    together. Thread-safe; lives for the server's life."""

    def __init__(self, meta: MetaDB, poll_s: float = POLL_S, *, per_user: int) -> None:
        self._meta = meta
        self._lock = threading.Lock()
        self._streams: dict[str, Stream] = {}
        self._pages: Counter[str] = Counter()  # open Live pages by user id
        self.per_user = per_user
        self.poll_s = poll_s
        self.limit_override_s: float | None = None  # tests only

    def mine(self, user_id: str) -> list[Stream]:
        with self._lock:
            return sorted(
                (s for s in self._streams.values() if s.user_id == user_id),
                key=lambda s: s.started_at,
            )

    def pages(self, user_id: str) -> int:
        with self._lock:
            return self._pages[user_id]

    def _room(self, user_id: str) -> None:
        """Refuses one more of either kind. Called with the lock held."""
        pages = self._pages[user_id]
        searches = sum(s.user_id == user_id for s in self._streams.values())
        n = pages + searches
        if n >= self.per_user:
            kinds = ((pages, "Live page", "s"), (searches, "live search", "es"))
            what = " and ".join(f"{k} {one}{more if k > 1 else ''}" for k, one, more in kinds if k)
            raise ConflictError(MSG_FULL.format(n=n, what=what, s="s" * (n > 1)))

    def enter_page(self, user_id: str) -> None:
        """Takes one of the person's places; whoever took it gives it back with `leave_page`."""
        with self._lock:
            self._room(user_id)
            self._pages[user_id] += 1

    def leave_page(self, user_id: str) -> None:
        with self._lock:
            self._pages[user_id] -= 1
            if self._pages[user_id] <= 0:
                del self._pages[user_id]

    def open(
        self, user_id: str, client: Client, now: datetime, window: str | None = None
    ) -> Stream:
        """`window`: the browser window or terminal, which has one search at a time. The one
        it had is stopped and its place is free at once: whoever starts again has left it,
        but the check it is in runs to its end first."""
        with self._lock:
            mine = [s for s in self._streams.values() if s.user_id == user_id]
            for old in [s for s in mine if window and s.window == window]:
                old.stop.set()
                del self._streams[old.stream_id]
            have = [s for s in self._streams.values() if s.user_id == user_id]
            if len(have) >= MAX_STREAMS:
                names = ", ".join(s.describe() for s in sorted(have, key=lambda s: s.started_at))
                raise ConflictError(
                    f"You have {len(have)} live searches open: {names}. Stop one to start another."
                )
            self._room(user_id)
            s = Stream(str(uuid.uuid4()), user_id, client, now, window)
            self._streams[s.stream_id] = s
            return s

    def close(self, stream_id: str) -> None:
        with self._lock:
            self._streams.pop(stream_id, None)

    def stop(self, user_id: str, stream_id: str) -> bool:
        with self._lock:
            s = self._streams.get(stream_id)
            if s is None or s.user_id != user_id:
                return False
            s.stop.set()
            return True

    def limit_s(self) -> float:
        if self.limit_override_s is not None:
            return self.limit_override_s
        return float(limit_minutes(self._meta) * 60)


def limit_minutes(meta: MetaDB) -> int:
    with meta.connect() as con:
        row = con.execute("SELECT live_limit_minutes FROM install_settings WHERE id = 1").fetchone()
    return int(row[0]) if row and row[0] else DEFAULT_LIMIT_MIN


def set_limit_minutes(meta: MetaDB, minutes: int, user_id: str) -> int:
    with meta.connect() as con:
        con.execute(
            "INSERT INTO install_settings (id, live_limit_minutes, updated_by) VALUES (1, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET live_limit_minutes = excluded.live_limit_minutes,"
            " updated_by = excluded.updated_by",
            (minutes, user_id),
        )
    return limit_minutes(meta)


@dataclass(slots=True)
class Cursor:
    """Newest time_observed sent, and the ids sent at exactly that time."""

    t: datetime
    ids: set[str] = field(default_factory=set)


@dataclass(slots=True)
class Poll:
    columns: list[str]
    rows: list[list[Any]]
    total: int  # new rows found this poll (before the push cap)
    too_many: bool
    tags: list[list[Any]] = field(default_factory=list)  # each row's `live_sql` tags


def poll(
    engine: QueryEngine,
    sql: str,
    sources: list[str] | None,
    cursor: Cursor,
    start: datetime,
    newest: int | None = None,
    tags: int = 0,
) -> Poll:
    """New rows after the cursor, oldest first; advances the cursor over what it returns.
    With `newest` (a stream's first look back, row 12; a flood with Flow on, ADR-0059),
    `sql` is the newest-first form and that many of the newest rows are returned instead
    of stopping; `too_many` then says rows were left out. The first columns are the
    server's, by position: the cursor's two, then as many as `tags`."""
    res = engine.run(
        sql, QueryScope(sources, start - LOOKBACK, None), bound(sql, cursor.t, start - LOOKBACK),
        row_cap=STOP_ROWS + 1, intel=False, name="search.live",
    )  # fmt: skip
    ti, ii, own = 0, 1, 2 + tags
    cols = list(res.columns)[own:]
    fresh = [r for r in res.rows if str(r[ii]) not in cursor.ids]
    too_many = len(fresh) > STOP_ROWS
    if newest is not None:
        sent = list(reversed(fresh[:newest] if too_many else fresh))
    elif too_many:
        return Poll(cols, [], len(fresh), True)
    else:
        sent = fresh[:PUSH_ROWS]
    for r in sent:
        t = utc_of(r[ti])
        if t > cursor.t:
            cursor.t, cursor.ids = t, {str(r[ii])}
        elif t == cursor.t:
            cursor.ids.add(str(r[ii]))
    rows = [[_cell(v) for v in r[own:]] for r in sent]
    return Poll(cols, rows, len(fresh), too_many, [list(r[2:own]) for r in sent])


def lag(
    engine: QueryEngine, sources: list[str] | None, kinds: dict[str, str], now: datetime
) -> list[dict[str, Any]]:
    """Per source in scope: newest time_observed and its age; a connector's pull interval
    so a minutes-long gap reads as normal (row 7)."""
    res = engine.run(
        "SELECT source_id, max(time_observed) FROM events GROUP BY 1",
        QueryScope(sources, now - LOOKBACK, None), intel=False, name="search.live_lag",
    )  # fmt: skip
    out = []
    for src, newest in sorted(res.rows):
        t = utc_of(newest) if newest is not None else None
        every = PULL_EVERY.get(kinds.get(str(src), ""))
        out.append(
            {
                "source": str(src),
                "newest": t.isoformat() if t else None,
                "age_s": round((now - t).total_seconds()) if t else None,
                "pull_every_s": int(every.total_seconds()) if every else None,
            }
        )
    return out


def _cell(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v
