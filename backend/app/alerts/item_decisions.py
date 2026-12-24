"""Decisions on alert items (ADR-0037, ADR-0043): closing with a reason, reopening, and
muting a subject, by a person or by the server, each with its audit row."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta

from app.alerts.item_reading import ItemReading
from app.alerts.item_records import AlertItem, Kind, Mute
from app.auth.users import User
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ParamInvalidError

# The reasons a person picks (ADR-0043 row 16), in the order shown.
REASONS: dict[str, str] = {
    "expected": "Expected",
    "approved": "Approved",
    "false_positive": "False positive",
    "resolved": "Resolved",
}
# How stored reasons from before read now (ADR-0043 answer 4), and the system's own.
LABELS: dict[str, str] = {
    **REASONS,
    "true_positive": "Resolved",
    "benign": "Expected",
    "follow_up": "Resolved",
    "muted": "Muted",
    "merged": "Merged",
    "superseded": "Superseded by rule change",
}
NOTE_REQUIRED = frozenset({"false_positive"})
MUTE_DAYS = (7, 30)  # ADR-0043 row 18


def label(reason: str | None) -> str | None:
    return LABELS.get(reason, reason) if reason else None


MAX_NOTE = 2_000


class ItemDecisions(ItemReading):
    """What is decided about an item: closed, reopened, or its subject muted."""

    # --- deciding -----------------------------------------------------------------------

    def close(
        self,
        item_id: str,
        user: User,
        reason: str,
        note: str | None,
        ip: str | None,
        bulk: bool = False,
    ) -> AlertItem:
        if reason not in REASONS:
            raise ParamInvalidError("Choose a reason")
        note = (note or "").strip() or None
        if reason in NOTE_REQUIRED and not note:
            raise ParamInvalidError(f"Add a note for {REASONS[reason]}")
        if note and len(note) > MAX_NOTE:
            raise ParamInvalidError(f"Notes are at most {MAX_NOTE:,} characters")
        item = self.get(item_id, user)
        if item.state == "closed":
            raise ConflictError("This alert is already closed")
        with self._meta.connect() as con:
            self._set_closed(con, item_id, user.user_id, reason, note, self._now())
            item = self._load(con, item_id)  # as stored: the audit row names no one
        more = {"bulk": True} if bulk else {}
        self._audit_close(
            item_id, item.kind, item.subject, reason, user.user_id, ip, note=note, **more
        )
        return self.render(item)

    def _audit_close(
        self,
        item_id: str,
        kind: str,
        subject: str,
        reason: str,
        user_id: str | None = None,
        ip: str | None = None,
        **more: object,
    ) -> None:
        """The one `alert.close` audit row: a close by a person, or by the server (no user
        and no address). `more` follows the reason in the row: the note, `bulk`, the fix."""
        detail = {"item_id": item_id, "kind": kind, "subject": subject, "reason": reason, **more}
        self._audit.write("alert.close", "success", user_id, ip, detail)

    def _set_closed(
        self,
        con: sqlite3.Connection,
        item_id: str,
        user_id: str | None,
        reason: str,
        note: str | None,
        now: str,
    ) -> None:
        con.execute(
            "UPDATE alert_items SET state = 'closed', closed_at = ?, closed_by = ?,"
            " close_reason = ?, note = ? WHERE item_id = ?",
            (now, user_id, reason, note, item_id),
        )
        con.execute(
            "INSERT INTO alert_item_history (item_id, at, user_id, action, reason, note)"
            " VALUES (?, ?, ?, 'close', ?, ?)",
            (item_id, now, user_id, reason, note),
        )

    def open_subjects(self, kind: Kind, prefix: str) -> set[str]:
        """Subjects of open items of one kind starting with `prefix` ("mcp:")."""
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT DISTINCT subject FROM alert_items WHERE kind = ? AND state = 'open'"
                " AND substr(subject, 1, ?) = ?",
                (kind, len(prefix), prefix),
            ).fetchall()
        return {r["subject"] for r in rows}

    def close_subject(
        self, kind: Kind, subject: str, user: User, reason: str, note: str, ip: str | None
    ) -> int:
        """Close every open item about one subject, for a decision made elsewhere: marking
        an AI service or MCP server approved or not approved answers its review items
        (ADR-0035 row 11). Each close is audited like one made on Alerts."""
        ids = self._close_open(kind, subject, user.user_id, reason, note)
        for item_id in ids:
            self._audit_close(item_id, kind, subject, reason, user.user_id, ip, note=note)
        return len(ids)

    def close_resolved(self, kind: Kind, subject: str, note: str) -> int:
        """The server closes every open item about one subject as Resolved, because the
        condition it raised for ended (a backup succeeded). No user; audited as
        `alert.close` like any close."""
        ids = self._close_open(kind, subject, None, "resolved", note)
        for item_id in ids:
            self._audit_close(item_id, kind, subject, "resolved")
        return len(ids)

    def _close_open(
        self, kind: Kind, subject: str, user_id: str | None, reason: str, note: str
    ) -> list[str]:
        """Close every open item about one subject, in one transaction; the ids closed."""
        with self._meta.connect() as con:
            ids = [
                r["item_id"]
                for r in con.execute(
                    "SELECT item_id FROM alert_items WHERE kind = ? AND subject = ?"
                    " AND state = 'open'",
                    (kind, subject),
                )
            ]
            now = self._now()
            for item_id in ids:
                self._set_closed(con, item_id, user_id, reason, note, now)
        return ids

    def reopen(self, item_id: str, user: User, ip: str | None) -> AlertItem:
        item = self.get(item_id, user)
        if item.state == "open":
            raise ConflictError("This alert is already open")
        now = self._now()
        with self._meta.connect() as con:
            con.execute(
                "UPDATE alert_items SET state = 'open', closed_at = NULL, closed_by = NULL,"
                " close_reason = NULL, note = NULL WHERE item_id = ?",
                (item_id,),
            )
            con.execute(
                "INSERT INTO alert_item_history (item_id, at, user_id, action)"
                " VALUES (?, ?, ?, 'reopen')",
                (item_id, now, user.user_id),
            )
            item = self._load(con, item_id)
        self._audit.write(
            "alert.reopen",
            "success",
            user.user_id,
            ip,
            {"item_id": item_id, "kind": item.kind, "subject": item.subject},
        )
        return self.render(item)

    # --- muting (admins only; checked here as well as on the route) ---------------------

    def mutes(
        self,
        since: datetime | None = None,
        before: datetime | None = None,
        ended: bool = False,
    ) -> list[Mute]:
        """Active mutes as read: an AI Watch mute's names are those of the newest item
        about its subject (D242). With `ended`, also the mutes that were in force at some
        point in the window (`since`, `before`; either or both may be open) and have
        ended, after the active ones: a mute in force now is listed whatever the window."""
        out: list[Mute] = []
        now = self._now()
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT *, NULL AS stopped FROM alert_mutes"
                " WHERE ended_at IS NULL AND until > ? ORDER BY until",
                (now,),
            ).fetchall()
            if ended:
                # Ended by hand at `ended_at`, or ran out at `until`: whichever came first.
                rows += con.execute(
                    "SELECT * FROM (SELECT *, MIN(COALESCE(ended_at, until), until) AS stopped"
                    " FROM alert_mutes WHERE NOT (ended_at IS NULL AND until > ?))"
                    " WHERE stopped >= ? AND created_at <= ? ORDER BY stopped DESC LIMIT 200",
                    (
                        now,
                        since.astimezone(UTC).isoformat() if since else "",
                        before.astimezone(UTC).isoformat() if before else now,
                    ),
                ).fetchall()
            for r in rows:
                subject, title = r["subject"], r["title"]
                if r["kind"] == "ai_watch" and "{p:" in subject + title:
                    had = con.execute(
                        "SELECT people FROM alert_items WHERE kind = ? AND subject = ?"
                        " ORDER BY created_at DESC LIMIT 1",
                        (r["kind"], subject),
                    ).fetchone()
                    known = self.refs.known(json.loads(had["people"] or "[]") if had else [])
                    subject = self.refs.render(subject, known) or ""
                    title = self.refs.render(title, known) or ""
                out.append(
                    Mute(r["mute_id"], r["kind"], subject, title, r["until"],
                         r["created_by"], r["created_at"], r["stopped"])
                )  # fmt: skip
        return out

    def mute(self, item_id: str, days: int, user: User, ip: str | None) -> Mute:
        """Mute new items like this one (same kind and subject) for `days`."""
        if user.role != "admin":
            raise ForbiddenError("Only administrators can mute alerts")
        if days not in MUTE_DAYS:
            raise ParamInvalidError("Mute for 7 or 30 days")
        item = self._stored(item_id, user)  # its subject as stored matches new items
        now = self._clock().astimezone(UTC)
        until = (now + timedelta(days=days)).isoformat()
        mute_id = str(uuid.uuid4())
        with self._meta.connect() as con:
            # One mute per subject: a new one replaces the old.
            con.execute(
                "UPDATE alert_mutes SET ended_at = ?, ended_by = ?"
                " WHERE kind = ? AND subject = ? AND ended_at IS NULL",
                (now.isoformat(), user.user_id, item.kind, item.subject),
            )
            con.execute(
                "INSERT INTO alert_mutes (mute_id, kind, subject, title, until, created_by,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    mute_id,
                    item.kind,
                    item.subject,
                    item.title,
                    until,
                    user.user_id,
                    now.isoformat(),
                ),
            )
        self._audit.write(
            "alert.mute",
            "success",
            user.user_id,
            ip,
            {"kind": item.kind, "subject": item.subject, "days": days, "until": until},
        )
        return next(m for m in self.mutes() if m.mute_id == mute_id)

    def unmute(self, mute_id: str, user: User, ip: str | None) -> None:
        if user.role != "admin":
            raise ForbiddenError("Only administrators can mute alerts")
        with self._meta.connect() as con:
            r = con.execute(
                "SELECT kind, subject FROM alert_mutes WHERE mute_id = ? AND ended_at IS NULL",
                (mute_id,),
            ).fetchone()
            if r is None:
                raise NotFoundError("No such mute")
            con.execute(
                "UPDATE alert_mutes SET ended_at = ?, ended_by = ? WHERE mute_id = ?",
                (self._now(), user.user_id, mute_id),
            )
        self._audit.write(
            "alert.unmute",
            "success",
            user.user_id,
            ip,
            {"kind": r["kind"], "subject": r["subject"]},
        )
