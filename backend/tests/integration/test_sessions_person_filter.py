"""The Sessions list's person filter (`GET /api/ai/sessions?person=`) picks a person's
sessions by the person page's rule (`identity.person_match`, every form of the name), over
the whole window, not among the newest 100 of everyone's; and it names the person as the
person page does."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from app.ai.sessions import MAX_SESSIONS
from app.ingest.writer import LakeWriter
from tests.integration.test_ai_usage import lab  # noqa: F401  # the fixture
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import NOW

HOOK = "a failed tool call from the Windows plugin names the Claude account"
CALL = "claude_hooks.pre_tool_use"


def _h(session: str, when: datetime, who: str) -> dict[str, Any]:
    a = {"event_name": CALL, "session_id": session, "claude_account_email": who,
         "os_user": who.split("@")[0].lower(), "tool_name": "Bash"}  # fmt: skip
    return _row("claude_hooks", HOOK, "claude", time=when.isoformat(), event=CALL, attr=a)


def _write(lab: dict[str, Any]) -> None:  # noqa: F811
    old = NOW - timedelta(days=3)
    rows = [
        # dana's sessions, under two forms of the name, all older than everyone else's.
        _h("d-1", old, "Dana@Example.com"),
        _h("d-1", old + timedelta(minutes=1), "Dana@Example.com"),
        _h("d-2", old + timedelta(hours=1), "dana@example.com"),
        # One session whose records carry two people: dana's record is on the person page.
        _h("d-3", old + timedelta(hours=2), "frank@example.com"),
        _h("d-3", old + timedelta(hours=2, minutes=1), "dana@example.com"),
    ]
    # More newer sessions of someone else than the list keeps.
    rows += [
        _h(f"f-{i}", NOW - timedelta(minutes=i + 1), "frank@example.com")
        for i in range(MAX_SESSIONS + 5)
    ]
    LakeWriter(lab["app"].state.engine._lake).write(rows)


def _person_page(lab: dict[str, Any], person: str) -> dict[str, Any]:  # noqa: F811
    res = lab["admin"].get(f"/api/ai/people/{person}/activity", params={"days": 7})
    assert res.status_code == 200, res.text
    page: dict[str, Any] = res.json()
    return page


def _filtered(lab: dict[str, Any], person: str) -> list[dict[str, Any]]:  # noqa: F811
    res = lab["admin"].get("/api/ai/sessions", params={"days": 7, "person": person})
    assert res.status_code == 200, res.text
    rows: list[dict[str, Any]] = res.json()
    return rows


def test_older_sessions_than_the_newest_100_are_found(
    lab: dict[str, Any],  # noqa: F811
    pin_now: Callable[[datetime], None],
) -> None:
    pin_now(NOW)
    _write(lab)
    got = _filtered(lab, "dana@example.com")
    assert {r["session_id"] for r in got} == {"d-1", "d-2", "d-3"}
    assert {(r["total"], r["with_steps"]) for r in got} == {(3, 3)}


def test_the_filter_names_the_person_as_the_person_page(
    lab: dict[str, Any],  # noqa: F811
    pin_now: Callable[[datetime], None],
) -> None:
    pin_now(NOW)
    _write(lab)
    for asked in ("dana@example.com", "Dana@Example.com"):
        name = _person_page(lab, asked)["person"]
        got = _filtered(lab, asked)
        assert got and {r["person"] for r in got} == {name}


def test_the_filter_lists_the_person_pages_session_lines(
    lab: dict[str, Any],  # noqa: F811
    pin_now: Callable[[datetime], None],
) -> None:
    pin_now(NOW)
    _write(lab)
    for asked in ("dana@example.com", "frank@example.com"):
        lines = [s["session_id"] for s in _person_page(lab, asked)["sessions"]]
        got = [r["session_id"] for r in _filtered(lab, asked)]
        assert got == lines[:MAX_SESSIONS], asked


def test_a_shared_session_counts_only_the_asked_persons_records(
    lab: dict[str, Any],  # noqa: F811
    pin_now: Callable[[datetime], None],
) -> None:
    """d-3 carries a frank record and, a minute later, a dana record. Filtered by dana,
    its row is built from dana's record only, the same as dana's page line for it."""
    pin_now(NOW)
    _write(lab)
    asked = "dana@example.com"
    line = next(s for s in _person_page(lab, asked)["sessions"] if s["session_id"] == "d-3")
    row = next(r for r in _filtered(lab, asked) if r["session_id"] == "d-3")
    shared = (set(line) & set(row)) - {"person"}
    assert {"blocked", "last", "machine", "started"} <= shared
    assert {k: row[k] for k in shared} == {k: line[k] for k in shared}
    assert row["started"] == row["last"]  # one record of the session's two
