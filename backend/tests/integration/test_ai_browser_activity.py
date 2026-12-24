"""Browser rows on AI usage Activity (ADR-0056 row 6, build step 2): the browser extension's
records as their own row kind, one person's (or device's) use of one AI website split
where 30 minutes pass with none, with active time, prompts, uploads, and pastes as counts;
on the caller's sources, masked without View people in AI usage (D242), scored by the same
flags, never in the panels (the same visit is counted there from DNS, proxy, or firewall
rows), and opening its own events in Logs.
Never the text, the files' names, or anything the receiver drops."""

import json
from typing import Any

import pytest

from app.ingest.browser import line, parse
from tests.integration.test_ai_activity import _get, _now, _write, lab  # noqa: F401  # fixtures

SECRET = "SECRET-PROMPT-TEXT"
FILE = "q3-plan.pdf"


def _rec(kind: str, at: str, account: str | None = "alice@example.com", device: str | None = "ws-0042",
         client: str = "192.0.2.10", host: str = "chatgpt.com", **kw: Any) -> str:  # fmt: skip
    """One stored line, through the receiver's own model and line (`ingest.browser`), sent
    with text the receiver must drop."""
    rec = {"kind": kind, "time": f"2026-10-10T{at}:00Z", "host": host, "account": account,
           "device": device, "extension_version": "1.0.0", "text": SECRET, "title": SECRET, **kw}  # fmt: skip
    body = json.dumps({"records": [{k: v for k, v in rec.items() if v is not None}]})
    (record,) = parse(body.encode()).records
    return line(record, client, "5b1f0c2e-0000-4000-8000-000000000001").decode().strip()


def _visit(at: str, start: str, active: int, **kw: Any) -> str:
    return _rec("visit", at, start=f"2026-10-10T{start}:00Z", end=f"2026-10-10T{at}:00Z",
                active_seconds=active, **kw)  # fmt: skip


ALICE = [
    _visit("09:00", "08:50", 540),
    _rec("prompt", "09:05", count=3, total_chars=1200),
    _rec("upload", "09:10", count=1, total_bytes=48213, files=[{"name": FILE, "size": 48213}]),
    _rec("paste", "09:12", count=2, total_chars=1800),
    _visit("11:00", "10:55", 120),  # more than 30 minutes later: a second row
]


@pytest.fixture
def web(lab: dict[str, Any]) -> dict[str, Any]:  # noqa: F811
    """A browser extension source, so rows say its kind; its records written to the lake."""
    body = {"source_id": "web", "kind": "browser", "format": "json"}
    assert lab["admin"].post("/api/sources", json=body, headers=lab["h"]).status_code == 201
    _write(lab["app"], "browser_ai", ALICE, "web")
    lab["app"].state.page_cache.clear()
    return lab


def _browser(client: Any, **q: Any) -> list[dict[str, Any]]:
    return [r for r in _get(client, **q)["rows"] if r["kind"] == "browser"]


def test_a_browser_row_and_its_counts(web: dict[str, Any]) -> None:
    late, early = _browser(web["admin"])
    assert (late["activity"], late["active_seconds"], late["prompts"]) == (1, 120, None)
    assert early["person"] == "alice@example.com" and early["device"] == "ws-0042"
    assert early["service_id"] == "chatgpt" and early["activity"] == 4
    assert early["first"].startswith("2026-10-10T08:50") and early["last"].startswith(
        "2026-10-10T09:12"
    )
    got = {k: early[k] for k in ("active_seconds", "prompts", "prompt_chars", "uploads",
                                 "upload_bytes", "pastes", "paste_chars")}  # fmt: skip
    assert got == {"active_seconds": 540, "prompts": 3, "prompt_chars": 1200, "uploads": 1,
                   "upload_bytes": 48213, "pastes": 2, "paste_chars": 1800}  # fmt: skip
    # Scored by the same flags (D283): Unreviewed 2, First seen 2, After hours 1 (a
    # Saturday). Files uploaded is a chip, not scored.
    assert early["flags"] == ["unreviewed", "first_seen", "after_hours"] and early["score"] == 5
    assert early["chips"] == ["files_uploaded"] and late["chips"] == []
    # The browser's own report, from the address it came from (T97).
    assert early["sources"] == ["Browser extension"] and early["addresses"] == ["192.0.2.10"]
    # Kept apart from network rows: no Activity by hour row is read from these records.
    assert not [r for r in _get(web["admin"])["rows"] if r["kind"] == "hourly"
                and r["device"] in ("ws-0042", "192.0.2.10")]  # fmt: skip


def test_the_panels_leave_browser_records_out(web: dict[str, Any]) -> None:
    """ADR-0056 row 6: a visit is never counted again in Use over time; the panels stay the
    Dashboard AI Watch tiles' numbers (D283), here the lab's 5 DNS events on one device."""
    body = _get(web["admin"])
    day = {d["day"]: d for d in body["days"]}["2026-10-10"]
    assert day["events"] == 5 and day["people"] == 0
    # The flagged line too: scored Browser rows are not counted again (review of #739).
    flagged = [r for r in body["rows"] if r["score"] and r["last"].startswith("2026-10-10")]
    assert any(r["kind"] == "browser" for r in flagged)
    assert day["flagged"] == sum(1 for r in flagged if r["kind"] != "browser")
    (svc,) = body["services"]
    assert (svc["service_id"], svc["events"], svc["people"]) == ("chatgpt", 5, 0)
    assert [r for r in body["rows"] if r["kind"] == "browser"]  # the table still has them
    assert "web" in body["sources"]


def test_a_session_runs_from_its_visits_own_times(web: dict[str, Any]) -> None:
    """Owner, 2026-11-23: a browser row is a session from the visits' own start and end. An
    open tab sends a visit each hour at its end, so two hours of use and a prompt in its
    first minutes are one session from 09:00 to 11:00, not rows dated by the records."""
    bob = {"account": "bob@example.com", "device": "ws-0043", "client": "192.0.2.11",
           "host": "claude.ai"}  # fmt: skip
    _write(web["app"], "browser_ai", [
        _rec("prompt", "09:02", count=1, total_chars=40, **bob),
        _visit("10:00", "09:00", 3000, **bob),
        _visit("11:00", "10:00", 2400, **bob),
    ], "web")  # fmt: skip
    web["app"].state.page_cache.clear()
    (row,) = [r for r in _browser(web["admin"]) if r["person"] == "bob@example.com"]
    assert row["first"].startswith("2026-10-10T09:00") and row["last"].startswith(
        "2026-10-10T11:00"
    )
    assert (row["activity"], row["active_seconds"], row["prompts"]) == (3, 5400, 1)


def test_a_session_into_the_window_keeps_its_own_start(web: dict[str, Any]) -> None:
    """D291: a row starts at its first visit's start, also when the session began before the
    window (one day: from 2026-10-09 12:00): a tab open from 06:00 is one session from 06:00."""
    carol = {"account": "carol@example.com", "device": "ws-0050", "client": "192.0.2.12",
             "host": "claude.ai"}  # fmt: skip
    hours = [(f"{h:02}", f"{h + 1:02}") for h in range(6, 13)]  # 06:00 to 13:00
    _write(web["app"], "browser_ai", [
        _rec("visit", "00:00", time=f"2026-10-09T{b}:00:00Z", start=f"2026-10-09T{a}:00:00Z",
             end=f"2026-10-09T{b}:00:00Z", active_seconds=3000, **carol)
        for a, b in hours
    ], "web")  # fmt: skip
    web["app"].state.page_cache.clear()
    (row,) = [r for r in _browser(web["admin"]) if r["person"] == "carol@example.com"]
    assert row["first"].startswith("2026-10-09T06:00") and row["activity"] == 7


def test_no_browser_source_reads_no_browser_records(lab: dict[str, Any], monkeypatch: Any) -> None:  # noqa: F811
    def never(*_: Any) -> str:
        raise AssertionError("browser records read without a browser source")

    monkeypatch.setattr("app.ai.activity.browser_sql", never)
    assert not [r for r in _get(lab["admin"])["rows"] if r["kind"] == "browser"]


def test_only_the_callers_sources(web: dict[str, Any]) -> None:
    body = _get(web["ana"])  # ana reads only the Linux group
    assert body["rows"] == [] and body["services"] == [] and "web" not in body["sources"]


def test_masked_without_view_people(web: dict[str, Any], monkeypatch: Any) -> None:
    monkeypatch.setattr("app.api.ai.can_view_people", lambda user: False)
    res = web["admin"].get("/api/ai/activity", params={"days": 1})
    rows = [r for r in res.json()["rows"] if r["kind"] == "browser"]
    assert len(rows) == 2 and all(r["person"] == "ws-0042" and r["masked"] for r in rows)
    assert "alice" not in res.text


def test_a_row_opens_exactly_its_own_events(web: dict[str, Any], monkeypatch: Any) -> None:
    """The drill reads the rows' own condition: the records of its service from its devices,
    with a person or without as the row is, over its time; never another person's device
    or the same device's records with no account. It names no person (D242)."""
    _write(web["app"], "browser_ai", [
        _rec("paste", "09:06", account=None, client="192.0.2.10", count=1, total_chars=9),
        _rec("paste", "09:07", account="bob@example.com", device="ws-0050", client="192.0.2.12",
             count=1, total_chars=9),
        _rec("paste", "09:08", host="claude.ai", count=1, total_chars=9),
    ], "web")  # fmt: skip
    web["app"].state.page_cache.clear()
    rows = _browser(web["admin"])
    (early,) = [r for r in rows if r["person"] == "alice@example.com" and r["service_id"] == "chatgpt"
                and r["activity"] > 1]  # fmt: skip
    assert early["activity"] == 4 and early["machines"] == ["ws-0042"]
    for r in [early, *(r for r in rows if r["person"] is None)]:
        q = {"service_id": r["service_id"], "first": r["first"], "last": r["last"],
             "machine": r["machines"], "kind": "browser", "named": r["person"] is not None}  # fmt: skip
        drill = web["admin"].get("/api/ai/activity/drill", params=q).json()
        assert "alice" not in drill["sql"] and "bob" not in drill["sql"]
        sql = drill["sql"].replace("{from}", drill["start"]).replace("{to}", drill["end"])
        res = web["admin"].post("/api/query", json={"sql": sql}, headers=web["h"])
        assert res.status_code == 200, res.text
        assert len(res.json()["rows"]) == r["activity"]  # one per event, the row's own
    monkeypatch.setattr("app.api.ai.can_view_people", lambda user: False)
    assert web["admin"].get("/api/ai/activity/drill", params=q).json()["sql"] == drill["sql"]
    bad = {**q, "machine": []}
    assert web["admin"].get("/api/ai/activity/drill", params=bad).status_code == 400


def test_nothing_of_the_text_or_the_files(web: dict[str, Any]) -> None:
    res = web["admin"].get("/api/ai/activity", params={"days": 1})
    assert res.status_code == 200
    assert SECRET not in res.text and FILE not in res.text and "q3-plan" not in res.text


def test_the_row_cap_covers_browser_rows(web: dict[str, Any], monkeypatch: Any) -> None:
    full = _get(web["admin"])
    monkeypatch.setattr("app.ai.activity.MAX_ROWS", 2)
    web["app"].state.page_cache.clear()
    body = _get(web["admin"])
    # The newest two of every kind together: alice's 11:00 visit and the 11:00 DNS row.
    assert body["cut"] is True and sorted(r["kind"] for r in body["rows"]) == ["browser", "hourly"]
    # The browser sessions past the list still count (owner, 2026-12-06).
    assert body["total_rows"] == len(full["rows"]) and body["days"] == full["days"]
