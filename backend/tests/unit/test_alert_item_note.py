"""`note()` adds a sentence to an open item's detail (ADR-0055 rule 5). The detail has one
limit (MAX_DETAIL); a sentence that does not fit whole is not written and the answer is
False, so the caller raises it itself. It used to be cut off and answered True."""

from datetime import UTC, datetime
from pathlib import Path

from app.alerts.items import MAX_DETAIL, AlertItems
from app.meta.audit import AuditLog
from app.meta.db import MetaDB

NOW = datetime(2026, 11, 6, 18, 0, tzinfo=UTC)
AGENT = "agent:cc|dana@example.com"
AT = ("2026-11-06T17:00:00+00:00", "2026-11-06T19:00:00+00:00")
TEXT = "After a call to MCP server wiki."


def _burst(tmp_path: Path, detail: str) -> tuple[AlertItems, MetaDB]:
    meta = MetaDB(tmp_path / "meta.sqlite")
    items = AlertItems(meta, AuditLog(meta), clock=lambda: NOW)
    items.raise_item(
        "ai_watch", AGENT, "AI agent: blocked or failed calls", detail=detail,
        group=(AGENT, "blocked_calls"), change="12 calls",
    )  # fmt: skip
    return items, meta


def _detail(meta: MetaDB) -> str:
    with meta.connect() as con:
        return str(con.execute("SELECT detail FROM alert_items").fetchone()[0])


def test_a_note_is_written_whole_and_once(tmp_path: Path) -> None:
    items, meta = _burst(tmp_path, "")
    assert items.note("ai_watch", AGENT, "blocked_calls", AT, TEXT)
    assert items.note("ai_watch", AGENT, "blocked_calls", AT, TEXT)
    assert _detail(meta) == TEXT
    assert not items.note("ai_watch", "agent:cc|erin@example.com", "blocked_calls", AT, TEXT)


def test_a_note_that_does_not_fit_is_refused_not_cut(tmp_path: Path) -> None:
    full = "x" * (MAX_DETAIL - len(TEXT))  # one character short of room for " " and TEXT
    items, meta = _burst(tmp_path, full)
    assert not items.note("ai_watch", AGENT, "blocked_calls", AT, TEXT)
    assert _detail(meta) == full


def test_a_note_that_just_fits_is_written(tmp_path: Path) -> None:
    items, meta = _burst(tmp_path, "x" * (MAX_DETAIL - len(TEXT) - 1))
    assert items.note("ai_watch", AGENT, "blocked_calls", AT, TEXT)
    assert _detail(meta).endswith(f"x {TEXT}") and len(_detail(meta)) == MAX_DETAIL
