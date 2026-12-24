"""Reading alert items (ADR-0037): who may know an item exists (`can_see`), the lists and
the single item each viewer reads, and an AI Watch item's names put back as read (D242)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from app.alerts.item_records import AlertItem, ItemEvent, item_of
from app.alerts.person_refs import PersonRefs
from app.auth.users import User
from app.core.clock import zone
from app.core.errors import NotFoundError
from app.meta.audit import AuditLog
from app.meta.db import MetaDB


class ItemReading:
    """The queue as stored and read: the state every part of `AlertItems` shares."""

    def __init__(
        self,
        meta: MetaDB,
        audit: AuditLog,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        tz: str = "UTC",
        gap_min_back: timedelta = timedelta(minutes=15),
        gap_max_notify: int = 3,
        install_key: Callable[[], bytes] | None = None,
    ) -> None:
        # AI Watch items store references, not names (D242): see app.alerts.person_refs.
        self.refs = PersonRefs(install_key)
        # Flap guard for gaps (owner, 2026-11-03): see SourcesConfig.
        self._gap_min_back = gap_min_back
        self._gap_max_notify = gap_max_notify
        self._meta = meta
        self._audit = audit
        self._clock = clock
        self._tz = zone(tz)  # the install's time zone draws the day boundary (ADR-0043 answer 1)

    def _now(self) -> str:
        return self._clock().astimezone(UTC).isoformat()

    def day_of(self, at: datetime | str) -> str:
        """The install-time-zone day of an instant, YYYY-MM-DD."""
        when = datetime.fromisoformat(at) if isinstance(at, str) else at
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return when.astimezone(self._tz).date().isoformat()

    # --- reading ------------------------------------------------------------------------

    def sees(self, item: AlertItem, user: User) -> bool:
        """May the viewer know the item exists (before the Restricted check)?"""
        return can_see(item.owner_id, item.shared, user)

    def items(
        self,
        user: User,
        state: str = "open",
        limit: int = 200,
        closed_from: datetime | None = None,
        closed_to: datetime | None = None,
    ) -> list[AlertItem]:
        """The viewer's items in a state, newest first; closed ones as `closed` lists them."""
        if state == "closed":
            return self.closed(user, limit, closed_from, closed_to)[0]
        base = (
            "SELECT a.*, r.schedule_id AS run_schedule FROM alert_items a"
            " LEFT JOIN schedule_runs r ON r.run_id = a.ref_id"
        )
        with self._meta.connect() as con:
            if state == "all":
                rows = con.execute(
                    base + " ORDER BY a.created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = con.execute(
                    base + " WHERE a.state = ? ORDER BY a.created_at DESC LIMIT ?",
                    (state, limit),
                ).fetchall()
        return [self.render(i) for i in (item_of(r) for r in rows) if self.sees(i, user)]

    def closed(
        self,
        user: User,
        limit: int = 200,
        closed_from: datetime | None = None,
        closed_to: datetime | None = None,
    ) -> tuple[list[AlertItem], bool]:
        """The viewer's closed items, newest closed first, and whether more exist than
        `limit`. `closed_from` and `closed_to` keep those closed in that window (the Time
        filter of Alerts > Closed). The cap counts only items the viewer may know of, so
        another person's private items never push the viewer's own out of the list."""
        # Close times are stored as UTC ISO text, so they compare as text. An open side
        # is an empty lower bound, or an upper bound above any time.
        lower = closed_from.astimezone(UTC).isoformat() if closed_from else ""
        upper = closed_to.astimezone(UTC).isoformat() if closed_to else "9999"
        out: list[AlertItem] = []
        with self._meta.connect() as con:
            cur = con.execute(
                "SELECT a.*, r.schedule_id AS run_schedule FROM alert_items a"
                " LEFT JOIN schedule_runs r ON r.run_id = a.ref_id"
                # An item closed before close times were kept counts by when it was raised.
                " WHERE a.state = 'closed' AND COALESCE(a.closed_at, a.created_at) >= ?"
                " AND COALESCE(a.closed_at, a.created_at) <= ?"
                " ORDER BY COALESCE(a.closed_at, a.created_at) DESC, a.created_at DESC",
                (lower, upper),
            )
            for r in cur:
                item = item_of(r)
                if not self.sees(item, user):
                    continue
                if len(out) == limit:
                    return [self.render(i) for i in out], True
                out.append(item)
        return [self.render(i) for i in out], False

    def get(self, item_id: str, user: User) -> AlertItem:
        return self.render(self._stored(item_id, user))

    def _stored(self, item_id: str, user: User) -> AlertItem:
        with self._meta.connect() as con:
            item = self._load(con, item_id)
        if not self.sees(item, user):
            raise NotFoundError("No such alert")
        return item

    def render(self, item: AlertItem) -> AlertItem:
        """An AI Watch item as read: each person reference back as the name in its people
        (D242). What a viewer without View people in AI usage sees is masked after this."""
        if item.kind != "ai_watch":
            return item
        known = self.refs.known(item.people)
        r = self.refs.render
        item.subject = r(item.subject, known) or ""
        item.title = r(item.title, known) or ""
        item.detail = r(item.detail, known) or ""
        item.ref_id, item.why = r(item.ref_id, known), r(item.why, known)
        item.entity = r(item.entity, known)
        item.changes = [r(c, known) or "" for c in item.changes]
        return item

    def subject_of(self, item_id: str) -> str:
        """The subject as stored: what dedup, groups, and mutes match (D242)."""
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT subject FROM alert_items WHERE item_id = ?", (item_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("No such alert")
        return str(row["subject"])

    def _load(self, con: sqlite3.Connection, item_id: str) -> AlertItem:
        r = con.execute(
            "SELECT a.*, r.schedule_id AS run_schedule FROM alert_items a"
            " LEFT JOIN schedule_runs r ON r.run_id = a.ref_id WHERE a.item_id = ?",
            (item_id,),
        ).fetchone()
        if r is None:
            raise NotFoundError("No such alert")
        item = item_of(r)
        item.history = [
            ItemEvent(h["at"], h["user_id"], h["action"], h["reason"], h["note"])
            for h in con.execute(
                "SELECT * FROM alert_item_history WHERE item_id = ? ORDER BY at, rowid",
                (item_id,),
            )
        ]
        return item

    def marks(self, start: datetime, end: datetime) -> list[AlertItem]:
        """AI detection items whose hit falls in [start, end), for their chips on AI usage
        Activity (ADR-0055 row 4): open or closed, except closed as a false positive. The
        caller keeps those whose sources the viewer may read."""
        lo = start.astimezone(UTC).strftime("%Y-%m-%dT%H")
        hi = end.astimezone(UTC).strftime("%Y-%m-%dT%H")
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT a.*, NULL AS run_schedule FROM alert_items a WHERE a.kind = 'ai_watch'"
                " AND a.service IS NOT NULL AND a.hit_hour BETWEEN ? AND ?"
                " AND coalesce(a.close_reason, '') <> 'false_positive' LIMIT 20000",
                (lo, hi),
            ).fetchall()
        return [self.render(item_of(r)) for r in rows]

    def open_gaps(self) -> dict[str, tuple[str, str]]:
        """Each source's open, unresolved source gap alert: source id to (item id, when it
        last fired). What the Dashboard footer and Health count as a gap, so they agree with
        the Alerts page (review item 3, 2026-11-06). Gaps of one machine's queue
        (`source/machine`) are not a source's gap."""
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT subject, item_id, coalesce(last_seen, created_at) AS at"
                " FROM alert_items WHERE kind = 'gap' AND state = 'open' AND resolved IS NULL"
                " AND instr(subject, '/') = 0 ORDER BY created_at"
            ).fetchall()
        return {r["subject"]: (r["item_id"], r["at"]) for r in rows}


def shared_or_system(owner_id: str | None, shared: bool) -> bool:
    """Items the system raised and shared ones: those every viewer of their sources sees."""
    return owner_id is None or shared


def can_see(owner_id: str | None, shared: bool, user: User) -> bool:
    """Items the system raised, shared ones, the viewer's own, and every one for an admin."""
    return shared_or_system(owner_id, shared) or user.role == "admin" or owner_id == user.user_id
