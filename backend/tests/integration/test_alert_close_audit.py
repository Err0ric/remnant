"""Every close of an alert writes one `alert.close` audit row through one writer, and a
decision about a subject closes its open items one way, for a person and for the server.
Each row is read back whole (who, the address, and the detail as stored, in its order), so
a close that hands the writer a wrong value, or a value in the wrong place, fails here."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.alerts.items import AlertItems
from app.auth.users import User
from app.meta.audit import AuditLog
from app.meta.db import MetaDB

NOW = datetime(2026, 11, 6, 18, 0, tzinfo=UTC)
ADMIN = User("u-admin", "admin", "admin")
ANA = User("u-ana", "ana", "analyst")
AGENT = "agent:cc|ws-0042"


@pytest.fixture
def store(tmp_path: Path) -> tuple[AlertItems, MetaDB]:
    meta = MetaDB(tmp_path / "meta.sqlite")
    return AlertItems(meta, AuditLog(meta), clock=lambda: NOW), meta


def _rule(items: AlertItems, ref: str, subject: str = "rule:r1") -> str:
    return items.raise_item("rule", subject, "Many failed sign-ins", ref_id=ref).item_id


def _closes(meta: MetaDB) -> list[tuple[str | None, str | None, str]]:
    with meta.connect() as con:
        rows = con.execute(
            "SELECT outcome, user_id, ip, detail FROM audit_log WHERE action = 'alert.close'"
            " ORDER BY audit_id"
        ).fetchall()
    assert {r["outcome"] for r in rows} <= {"success"}
    return [(r["user_id"], r["ip"], r["detail"]) for r in rows]


def _row(user_id: str | None, ip: str | None, **detail: Any) -> tuple[str | None, str | None, str]:
    return user_id, ip, json.dumps(detail, separators=(",", ":"))


def test_each_kind_of_close_writes_its_whole_row(store: Any) -> None:
    items, meta = store
    one, two = _rule(items, "a"), _rule(items, "b")
    items.close(one, ANA, "false_positive", " not real ", "198.51.100.7")
    items.close(two, ADMIN, "resolved", None, None, bulk=True)
    items.mute(one, 7, ADMIN, None)
    muted = _rule(items, "c")  # closed at once, by the server
    for ref in ("d", "e"):
        items.raise_item("ai_watch", AGENT, "AI agent changed", ref_id=ref)
    assert items.close_subject("ai_watch", AGENT, ADMIN, "approved", "With alert x", "192.0.2.9")
    backup = items.raise_item("rule", "backup", "Backup failed", ref_id="f").item_id
    assert items.close_resolved("rule", "backup", "Backup succeeded") == 1
    gap = items.raise_item("gap", "old_src", "old_src stopped sending", ref_id="g").item_id
    assert items.close_superseded(lambda i: "this source was removed", "fix-1") == [gap]

    rule = {"kind": "rule", "subject": "rule:r1"}
    agent = {"kind": "ai_watch", "subject": AGENT}
    by_agent = sorted(i.item_id for i in items.items(ADMIN, "closed") if i.subject == AGENT)
    rows = _closes(meta)
    said = {"reason": "false_positive", "note": "not real"}
    assert rows[:3] == [
        _row("u-ana", "198.51.100.7", item_id=one, **rule, **said),
        _row("u-admin", None, item_id=two, **rule, reason="resolved", note=None, bulk=True),
        _row(None, None, item_id=muted, **rule, reason="muted"),
    ]
    assert sorted(rows[3:5]) == sorted(
        _row("u-admin", "192.0.2.9", item_id=i, **agent, reason="approved", note="With alert x")
        for i in by_agent
    )
    assert len(by_agent) == 2
    assert rows[5:] == [
        _row(None, None, item_id=backup, kind="rule", subject="backup", reason="resolved"),
        _row(
            None, None, item_id=gap, kind="gap", subject="old_src", reason="superseded",
            note="Superseded by rule change: this source was removed", fix="fix-1",
        ),
    ]  # fmt: skip


def test_a_decision_about_a_subject_closes_only_its_open_items(store: Any) -> None:
    items, meta = store
    kept = items.raise_item("ai_watch", AGENT, "AI agent changed", ref_id="kept").item_id
    items.close(kept, ANA, "expected", "seen it", None)  # already decided: stays as it was
    first = items.raise_item("ai_watch", AGENT, "AI agent changed", ref_id="one").item_id
    second = items.raise_item("ai_watch", AGENT, "AI agent busy", ref_id="two").item_id
    other = items.raise_item("ai_watch", "agent:cc|ws-0043", "AI agent changed", ref_id="x").item_id
    same_words = items.raise_item("rule", AGENT, "A rule about the same words", ref_id="y").item_id

    def stored(*ids: str) -> list[tuple[Any, ...]]:
        with meta.connect() as con:
            return [
                tuple(
                    con.execute(
                        "SELECT state, closed_by, close_reason, note FROM alert_items"
                        " WHERE item_id = ?",
                        (i,),
                    ).fetchone()
                )
                for i in ids
            ]

    assert items.close_subject("ai_watch", AGENT, ADMIN, "approved", "With alert x", None) == 2
    assert stored(first, second) == [("closed", "u-admin", "approved", "With alert x")] * 2
    assert stored(kept) == [("closed", "u-ana", "expected", "seen it")]
    assert stored(other, same_words) == [("open", None, None, None)] * 2
    history = items.get(first, ADMIN).history
    assert [(h.user_id, h.action, h.reason, h.note) for h in history] == [
        ("u-admin", "close", "approved", "With alert x")
    ]
    assert items.close_subject("ai_watch", AGENT, ADMIN, "approved", "again", None) == 0

    # The server's own close of a subject: no user, Resolved, the note kept on the item.
    assert items.close_resolved("rule", AGENT, "The condition ended") == 1
    assert stored(same_words) == [("closed", None, "resolved", "The condition ended")]
    assert stored(other) == [("open", None, None, None)]
    last = items.get(same_words, ADMIN).history[-1]
    assert (last.user_id, last.action, last.reason, last.note) == (
        None, "close", "resolved", "The condition ended",
    )  # fmt: skip
    assert len(_closes(meta)) == 4  # the first close, two for the agent, one for the rule
