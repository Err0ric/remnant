"""Alert items: one queue for everything that fires and needs a decision (ADR-0037).

An item is written when the thing happens: a flagged schedule run, a scheduled rule run with
matches, an AI Watch alert, or a gap on a source with Alert if quiet on. It stays open until
someone closes it with a reason; it can be reopened, and its history is kept.

Visibility follows the thing that fired: a schedule's items are seen by its owner, by
everyone when it is shared, and by admins; items the system raised (gaps, AI Watch) are seen
by everyone. On top of that, an item whose run read a source the viewer may not read is
Restricted: counted, never shown (ADR-0034 row 9). Mutes are admin only, at most 30 days,
and expire on their own: a new item with a muted subject is closed at once with reason
Muted, so the record stays (ADR-0037 owner answer 2).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from app.alerts.item_decisions import LABELS, ItemDecisions, label
from app.alerts.item_records import AlertItem, Kind, agent_rule, changes_of, item_of

MAX_DETAIL = 1_000  # characters of an item's detail: the one limit, for a raise and a note
MAX_CHANGES = 20  # lines kept on a grouped item, newest first (ADR-0043 row 2)
RANK = {None: 0, "info": 0, "low": 1, "medium": 2, "high": 3}
# The one severity a source gap carries (ADR-0043 row 15: as set on the source, today
# medium). Stored on the item; every surface reads the item's field, none re-derives it.
GAP_SEVERITY = "medium"


class AlertItems(ItemDecisions):
    """The queue itself: raising, grouping, and the fixes run once at start."""

    # --- raising ------------------------------------------------------------------------

    def raise_item(
        self,
        kind: Kind,
        subject: str,
        title: str,
        *,
        ref_id: str | None = None,
        detail: str = "",
        why: str | None = None,
        count: int | None = None,
        sources: list[str] | None = None,
        owner_id: str | None = None,
        shared: bool = True,
        range_start: str | None = None,
        range_end: str | None = None,
        severity: str | None = None,
        refresh: bool = False,
        window: bool = False,
        people: list[str] | None = None,
        devices: list[str] | None = None,
        devices_total: int | None = None,
        hosts: list[str] | None = None,
        mark: tuple[str | None, str | None, list[str]] | None = None,
        group: tuple[str, str] | None = None,
        change: str | None = None,
        follows: str | None = None,
        also: Callable[[sqlite3.Connection], None] | None = None,
        late: tuple[str, str] | None = None,
    ) -> AlertItem:
        """Write an item (once per kind and ref id). A muted subject closes it at once.
        With `refresh`, an existing open item takes the new wording and counts, and its
        range's end; with `window` too, also its range's start: the raise's range is the
        item's whole evidence (AI Watch's hourly review of a service or MCP server, owner
        2026-11-14), not a slice of it, so the item's range is replaced. Without `window`
        the item keeps its first start (a sliding check, a day's item, a grouped item).

        With `group` (entity, rule), at most one item per kind, entity, rule, and day is
        open (ADR-0043): a repeat adds its count and `change` line to that item instead of
        writing a new one, and raises its severity when the repeat is more severe.

        With `follows` (a closed item's id), a new item is linked to that closed one
        (ADR-0049 3.1): the closed item, its close, and its reason stay as they were.

        `also` runs in the same transaction as the write (or the read of an existing item),
        so a caller's own record of the raise commits or rolls back with it.

        With `late` (the event range of a rule re-run over reparsed events, D241), the item
        it writes or grows is marked late, its range widened to cover this one."""
        now = self._now()
        item_id = str(uuid.uuid4())
        who = _names(people)
        dev = _names(devices)
        hosted = json.dumps(sorted(set(hosts))) if hosts else None
        service, hit_hour, keys = mark or (None, None, [])
        row_keys = json.dumps(sorted(set(keys))) if keys else None
        line = (change or why or title)[:300]
        with self._meta.connect() as con:
            if ref_id is not None:
                had = con.execute(
                    "SELECT item_id FROM alert_items WHERE kind = ? AND ref_id = ?",
                    (kind, ref_id),
                ).fetchone()
                if had and refresh:
                    # An open item is kept current (who used it, its wording, its sources);
                    # a closed one stays as it was decided (owner, 2026-10-23). Its end moves;
                    # its start moves too only when the raise's range is the item's whole
                    # evidence (`window`, owner 2026-11-14).
                    con.execute(
                        "UPDATE alert_items SET title = ?, detail = ?, why = ?, count = ?,"
                        " sources = ?, range_start = coalesce(?, range_start),"
                        " range_end = coalesce(?, range_end),"
                        " severity = coalesce(?, severity),"
                        " people = coalesce(?, people), devices = coalesce(?, devices),"
                        " devices_total = CASE WHEN ? IS NULL THEN devices_total ELSE ? END,"
                        " hosts = coalesce(?, hosts), row_keys = coalesce(?, row_keys)"
                        " WHERE item_id = ? AND state = 'open'",
                        (
                            title[:300],
                            detail[:MAX_DETAIL],
                            (why or "")[:500] or None,
                            count,
                            json.dumps(sorted(set(sources or []))),
                            range_start if window else None,
                            range_end,
                            severity,
                            who,
                            dev,
                            dev,
                            devices_total,
                            hosted,
                            row_keys,
                            had["item_id"],
                        ),
                    )
                if had:
                    _mark_late(con, had["item_id"], late)
                    if also is not None:
                        also(con)
                    return self._load(con, had["item_id"])
            if group is not None:
                grown = self._grow(
                    con, kind, group, self.day_of(now), line, count, severity, who, dev, now,
                    range_end,
                )  # fmt: skip
                if grown is not None:
                    if late is not None:
                        _mark_late(con, grown.item_id, late)
                        rose = grown.rose
                        grown = self._load(con, grown.item_id)
                        grown.rose = rose
                    if also is not None:
                        also(con)
                    return grown
            entity, rule = group if group is not None else (None, None)
            group_day = self.day_of(now) if group is not None else None
            before = (
                con.execute(
                    "SELECT close_reason FROM alert_items WHERE item_id = ?", (follows,)
                ).fetchone()
                if follows is not None
                else None
            )
            if before is not None:
                said = label(before["close_reason"]) or "closed"
                detail = f"Follows an earlier alert closed as {said}. {detail}".strip()
            elif group is not None:
                earlier = con.execute(
                    "SELECT close_reason FROM alert_items WHERE kind = ? AND entity = ?"
                    " AND rule = ? AND day = ? AND state = 'closed' ORDER BY closed_at DESC",
                    (kind, entity, rule, group_day),
                ).fetchone()
                if earlier is not None:  # row 3: a new item, linked to the decision
                    said = label(earlier["close_reason"]) or "closed"
                    detail = f"Closed earlier today as {said}. {detail}".strip()
            con.execute(
                "INSERT INTO alert_items (item_id, kind, subject, ref_id, title, detail, why,"
                " count, sources, owner_id, shared, range_start, range_end, created_at, severity,"
                " people, devices, entity, rule, day, last_seen, changes, follows, devices_total,"
                " hosts, service, hit_hour, row_keys)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item_id,
                    kind,
                    subject,
                    ref_id,
                    title[:300],
                    detail[:MAX_DETAIL],
                    (why or "")[:500] or None,
                    count,
                    json.dumps(sorted(set(sources or []))),
                    owner_id,
                    int(shared),
                    range_start,
                    range_end,
                    now,
                    severity,
                    who,
                    dev,
                    entity,
                    rule,
                    group_day,
                    now if group is not None else None,
                    json.dumps({"lines": [line], "more": 0}) if group is not None else None,
                    follows if before is not None else None,
                    devices_total if dev is not None else None,
                    hosted,
                    service,
                    hit_hour,
                    row_keys,
                ),
            )
            mute = con.execute(
                "SELECT until FROM alert_mutes WHERE kind = ? AND subject = ?"
                " AND ended_at IS NULL AND until > ?",
                (kind, subject, now),
            ).fetchone()
            if mute:
                note = f"Muted until {mute['until'][:10]}"
                self._set_closed(con, item_id, None, "muted", note, now)
            _mark_late(con, item_id, late)
            if also is not None:
                also(con)
        if mute:
            self._audit_close(item_id, kind, subject, "muted")
        with self._meta.connect() as con:
            out = self._load(con, item_id)
        out.fresh = True
        return out

    def _grow(
        self,
        con: sqlite3.Connection,
        kind: str,
        group: tuple[str, str],
        day: str,
        line: str,
        count: int | None,
        severity: str | None,
        who: str | None,
        dev: str | None,
        now: str,
        range_end: str | None,
    ) -> AlertItem | None:
        """Add a repeat to the open item of its group, if there is one (ADR-0043 row 2)."""
        r = con.execute(
            "SELECT * FROM alert_items WHERE kind = ? AND entity = ? AND rule = ? AND day = ?"
            " AND state = 'open'",
            (kind, group[0], group[1], day),
        ).fetchone()
        if r is None:
            return None
        log = changes_of(r["changes"])
        lines, more = log
        if line not in lines:
            lines.insert(0, line)
            more += max(0, len(lines) - MAX_CHANGES)
            lines = lines[:MAX_CHANGES]
        rose = RANK.get(severity, 0) > RANK.get(r["severity"], 0)
        # The condition had ended (a quiet source sending again) and is back: say so again,
        # unless it is flapping. A gap notifies again only when the source was back long
        # enough, and at most so many times a day; after that the title says so.
        title = r["title"]
        notified = _notified(r["changes"])
        back = False
        if r["resolved"] is not None:
            away = _since(r["resolved_at"], now)
            steady = kind != "gap" or (away is not None and away >= self._gap_min_back)
            if steady and (kind != "gap" or notified < self._gap_max_notify):
                back, notified = True, notified + 1
            elif kind == "gap" and notified >= self._gap_max_notify and "(flapping)" not in title:
                title = f"{title} (flapping)"[:300]
        people = sorted({*json.loads(r["people"] or "[]"), *json.loads(who or "[]")})
        devices = sorted({*json.loads(r["devices"] or "[]"), *json.loads(dev or "[]")})
        con.execute(
            "UPDATE alert_items SET count = coalesce(count, 1) + ?, changes = ?, last_seen = ?,"
            " severity = ?, people = ?, devices = ?, range_end = coalesce(?, range_end),"
            " resolved = NULL, resolved_at = NULL, title = ? WHERE item_id = ?",
            (
                count or 1,
                json.dumps({"lines": lines, "more": more, "notified": notified}),
                now,
                severity if rose else r["severity"],
                _names(people),
                _names(devices),
                range_end,
                title,
                r["item_id"],
            ),
        )
        item = self._load(con, r["item_id"])
        item.rose = rose or back
        return item

    def note(self, kind: Kind, entity: str, rule: str, at: tuple[str, str], text: str) -> bool:
        """Add `text` to the detail of the open item of this group raised or grown between
        `at` (UTC ISO times), once (ADR-0055 rule 5 on the burst alert). False: there is no
        such item, or its detail has no room for the whole text (MAX_DETAIL): nothing is
        written, never a part of it, and the caller raises what it has to say itself."""
        with self._meta.connect() as con:
            r = con.execute(
                "SELECT item_id, detail FROM alert_items WHERE kind = ? AND entity = ?"
                " AND rule = ? AND state = 'open' AND (created_at BETWEEN ? AND ?"
                " OR last_seen BETWEEN ? AND ?) ORDER BY created_at DESC",
                (kind, entity, rule, *at, *at),
            ).fetchone()
            if r is None:
                return False
            detail = r["detail"] if text in r["detail"] else f"{r['detail']} {text}".strip()
            if len(detail) > MAX_DETAIL:
                return False
            con.execute(
                "UPDATE alert_items SET detail = ? WHERE item_id = ?", (detail, r["item_id"])
            )
        return True

    def merge_open_duplicates(self) -> int:
        """Once at start (ADR-0043 row 5): give open items raised before grouping their
        group, and merge open items of the same group into the oldest. The others close as
        Merged with a note naming the item they joined; each merge is audited. Closed items
        are not touched. Returns how many were merged."""
        merged: list[tuple[str, str]] = []
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT * FROM alert_items WHERE state = 'open' AND entity IS NULL"
                " ORDER BY created_at, rowid"
            ).fetchall()
            for r in rows:
                key = backfill_group(r["kind"], r["subject"], r["ref_id"])
                if key is None:
                    continue
                day = self.day_of(r["created_at"])
                into = con.execute(
                    "SELECT * FROM alert_items WHERE kind = ? AND entity = ? AND rule = ?"
                    " AND day = ? AND state = 'open'",
                    (r["kind"], key[0], key[1], day),
                ).fetchone()
                if into is None:
                    line = (r["why"] or r["title"])[:300]
                    con.execute(
                        "UPDATE alert_items SET entity = ?, rule = ?, day = ?, last_seen = ?,"
                        " changes = ? WHERE item_id = ?",
                        (key[0], key[1], day, r["created_at"],
                         json.dumps({"lines": [line], "more": 0}), r["item_id"]),
                    )  # fmt: skip
                    continue
                lines, more = changes_of(into["changes"])
                line = (r["why"] or r["title"])[:300]
                if line not in lines:
                    lines.append(line)
                    more += max(0, len(lines) - MAX_CHANGES)
                    lines = lines[:MAX_CHANGES]
                worse = RANK.get(r["severity"], 0) > RANK.get(into["severity"], 0)
                con.execute(
                    "UPDATE alert_items SET count = coalesce(count, 1) + coalesce(?, 1),"
                    " changes = ?, last_seen = max(coalesce(last_seen, ''), ?), severity = ?"
                    " WHERE item_id = ?",
                    (r["count"], json.dumps({"lines": lines, "more": more}), r["created_at"],
                     r["severity"] if worse else into["severity"], into["item_id"]),
                )  # fmt: skip
                self._set_closed(con, r["item_id"], None, "merged",
                                 f"Merged into alert {into['item_id']}", self._now())  # fmt: skip
                merged.append((r["item_id"], into["item_id"]))
        for item_id, into_id in merged:
            self._audit.write(
                "alert.merge", "success", None, None, {"item_id": item_id, "into": into_id}
            )
        return len(merged)

    def fill_severity(self) -> int:
        """At start: gap items stored before gaps carried a severity get the gap's one
        (ADR-0043 row 15), so the Dashboard, the Alerts strip, and the list read the same
        stored value. Idempotent; returns how many items changed."""
        with self._meta.connect() as con:
            cur = con.execute(
                "UPDATE alert_items SET severity = ? WHERE kind = 'gap' AND severity IS NULL",
                (GAP_SEVERITY,),
            )
            return cur.rowcount

    def close_superseded(
        self, why_superseded: Callable[[AlertItem], str | None], fix_id: str
    ) -> list[str]:
        """Once per `fix_id` (D213): close each open alert the current rules would not raise
        now (`why_superseded` gives the reason, or None to keep it), as Superseded by rule
        change with that reason in the note, by the server (no user), one `alert.close`
        audit row each. An alert someone acted on (a decision in its history or a note) is
        never touched. Returns the closed item ids."""
        closed: list[tuple[AlertItem, str]] = []
        with self._meta.connect() as con:
            if con.execute("SELECT 1 FROM one_time_fixes WHERE fix_id = ?", (fix_id,)).fetchone():
                return []
            rows = con.execute(
                "SELECT a.*, NULL AS run_schedule FROM alert_items a WHERE a.state = 'open'"
                " AND a.note IS NULL AND NOT EXISTS (SELECT 1 FROM alert_item_history h"
                " WHERE h.item_id = a.item_id AND h.user_id IS NOT NULL)"
                " ORDER BY a.created_at, a.rowid"
            ).fetchall()
            now = self._now()
            for r in rows:
                item = item_of(r)
                why = why_superseded(item)
                if why is None:
                    continue
                note = f"{LABELS['superseded']}: {why}"
                self._set_closed(con, item.item_id, None, "superseded", note, now)
                closed.append((item, note))
            con.execute(
                "INSERT INTO one_time_fixes (fix_id, applied_at, changed) VALUES (?, ?, ?)",
                (fix_id, now, len(closed)),
            )
        for item, note in closed:
            self._audit_close(
                item.item_id, item.kind, item.subject, "superseded", note=note, fix=fix_id
            )
        return [i.item_id for i, _ in closed]

    def resolve(
        self, kind: Kind, ref_id: str, text: str, group: tuple[str, str] | None = None
    ) -> None:
        """Note that the condition ended (a quiet source sending again); the item stays open
        until someone closes it. With `group`, the open item of that group is the one: a
        repeat joined it under another ref."""
        now = self._now()
        with self._meta.connect() as con:
            con.execute(
                "UPDATE alert_items SET resolved = ?, resolved_at = ?"
                " WHERE kind = ? AND (ref_id = ? OR (entity = ? AND rule = ? AND state = 'open'))",
                (text[:300], now, kind, ref_id, *(group or (None, None))),
            )


def _mark_late(con: sqlite3.Connection, item_id: str, late: tuple[str, str] | None) -> None:
    """Mark an item late (D241), its range widened to cover `late` (ISO times in UTC, as a
    reparse job records them, so they compare as text)."""
    if late is None:
        return
    con.execute(
        "UPDATE alert_items SET late = 1,"
        " late_start = CASE WHEN late_start IS NULL OR late_start > ? THEN ? ELSE late_start END,"
        " late_end = CASE WHEN late_end IS NULL OR late_end < ? THEN ? ELSE late_end END"
        " WHERE item_id = ?",
        (late[0], late[0], late[1], late[1], item_id),
    )


def _notified(raw: str | None) -> int:
    """Notifications an item has sent: its first, plus each repeat that notified."""
    try:
        return int(json.loads(raw or "{}").get("notified", 1))
    except (ValueError, AttributeError):
        return 1


def _since(at: str | None, now: str) -> timedelta | None:
    if not at:
        return None
    return datetime.fromisoformat(now) - datetime.fromisoformat(at)


def backfill_group(kind: str, subject: str, ref_id: str | None) -> tuple[str, str] | None:
    """The group of an item raised before grouping (ADR-0043 row 5), from how each raiser
    named it; None for standing review items, which stay one per subject."""
    if kind == "ai_watch":
        if subject.startswith("sensitive:"):
            return subject, "sensitive"
        rule = agent_rule(subject, ref_id)
        return (subject, rule) if rule else None
    if kind == "gap":
        return subject, "queue" if "/" in subject else "gap"
    if kind == "rule" and subject.startswith("refusals:"):
        return subject, "refusals"
    return subject, kind


MAX_NAMES = 20


def _names(values: list[str] | None) -> str | None:
    """Distinct, non-empty, at most MAX_NAMES, as stored; None when none were given."""
    if not values:
        return None
    out: list[str] = []
    for v in values:
        s = str(v).strip()[:256]
        if s and s not in out:
            out.append(s)
        if len(out) >= MAX_NAMES:
            break
    return json.dumps(out) if out else None
