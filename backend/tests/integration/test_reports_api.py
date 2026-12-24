"""Generate, store, list, and read a Monthly report (ADR-0058 PR 11; decision rows 3, 4,
12, 13, 16, 19, 20; T56, T102).

The lab is `make_lab`: an Admin reads win_dc and lin_auth; ana and bob (Analysts) and aud
(an Auditor) read lin_auth. Both sources were added in June and retention has kept every
day since August 1, so September is whole; the clock stands on October 10, past the 2nd
at 16:00 when September's report opens."""

import hashlib
import json
import re
import shutil
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.routing import iter_route_contexts

from app.core.errors import QueryTimeoutError
from app.search import report_store
from app.search.report import month
from tests.integration.test_report_equals_pages import _added_before, seed_matches
from tests.integration.test_schedules import NOW, make_lab

SEP = "2026-09"
IN_SEP = datetime(2026, 9, 15, 9, 0, tzinfo=UTC)
OCT = "2026-10"
OCT_OPEN = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)  # past November 2 at 16:00


@pytest.fixture(autouse=True)
def _now(pin_now: Callable[[datetime], None]) -> None:
    pin_now(NOW)


def _marks(lab: dict[str, Any], kept_from: str, *source_ids: str) -> None:
    """Retention marks: what the daily job has kept, from `kept_from` (every source if none
    is named)."""
    ids = source_ids or tuple(s.source_id for s in lab["app"].state.sources.list())
    with lab["app"].state.meta.connect() as con:
        con.executemany(
            "INSERT OR REPLACE INTO retention_marks VALUES (?, ?, ?)",
            [(s, kept_from, NOW.isoformat()) for s in ids],
        )


@pytest.fixture
def lab(tmp_path: Any) -> dict[str, Any]:
    out = make_lab(tmp_path)
    _added_before(out)
    _marks(out, "2026-08-01")
    return out


def gen(lab: dict[str, Any], who: str, name: str = SEP) -> Any:
    """POST /api/reports as `who`: the Admin's browser session sends its CSRF token."""
    return lab[who].post(
        "/api/reports", json={"month": name}, headers=lab["h"] if who == "admin" else {}
    )


def made(lab: dict[str, Any], who: str) -> str:
    res = gen(lab, who)
    assert res.status_code == 201, res.text
    report_id: str = res.json()["report_id"]
    return report_id


def stored(lab: dict[str, Any]) -> list[tuple[Any, ...]]:
    with lab["app"].state.meta.connect() as con:
        return list(con.execute("SELECT report_id, figures, sha256 FROM reports"))


def audited(lab: dict[str, Any], action: str) -> list[tuple[str, str, dict[str, Any]]]:
    with lab["app"].state.meta.connect() as con:
        rows = con.execute(
            "SELECT outcome, user_id, detail FROM audit_log WHERE action = ? ORDER BY ts",
            (action,),
        ).fetchall()
    return [(o, u, json.loads(d)) for o, u, d in rows]


def test_an_auditor_cannot_generate(lab: dict[str, Any]) -> None:
    res = gen(lab, "aud")
    assert (res.status_code, res.json()["code"]) == (403, "forbidden")
    assert stored(lab) == []
    # Auditors read reports (D220): the list answers, and says they cannot generate.
    page = lab["aud"].get("/api/reports").json()
    assert page["generate"]["allowed"] is False and page["reports"] == []


def test_a_reader_missing_one_source_gets_404_and_the_list_says_restricted(
    lab: dict[str, Any],
) -> None:
    admins = made(lab, "admin")  # read win_dc and lin_auth
    bobs = made(lab, "bob")  # read lin_auth
    res = lab["ana"].get(f"/api/reports/{admins}")
    assert (res.status_code, res.json()["code"]) == (404, "not_found")
    page = lab["ana"].get("/api/reports").json()
    assert [r["report_id"] for r in page["reports"]] == [bobs]
    assert page["restricted"] is True  # a flag, never a count
    assert "count" not in json.dumps(page)
    assert lab["ana"].get(f"/api/reports/{bobs}").status_code == 200
    assert lab["aud"].get(f"/api/reports/{bobs}").status_code == 200
    mine = lab["admin"].get("/api/reports").json()
    assert {r["report_id"] for r in mine["reports"]} == {admins, bobs}
    assert mine["restricted"] is False
    assert lab["admin"].get(f"/api/reports/{bobs}").status_code == 200


def test_bob_sees_the_same_alert_count_as_his_handling_page(lab: dict[str, Any]) -> None:
    """ana's unshared saved-search alert is in no report: bob, who reads every source his
    report read, sees the same count on it as on his own Alerts > Handling."""
    items = lab["app"].state.alert_items
    items._clock = lab["clock"]
    lab["clock"].now = IN_SEP
    ana = lab["ids"]["ana"]
    items.raise_item("rule", "burst", "Burst", ref_id="burst", sources=["lin_auth"])
    for subject, shared in (("mine", False), ("ours", True)):
        items.raise_item("schedule", subject, subject.title(), ref_id=subject,
                         sources=["lin_auth"], owner_id=ana, shared=shared)  # fmt: skip
    lab["clock"].now = NOW
    m = month("UTC", 2026, 9)
    span = {"start": m.start.isoformat(), "end": m.end.isoformat()}
    page = lab["bob"].get("/api/alerts/metrics", params=span).json()
    figures = lab["bob"].get(f"/api/reports/{made(lab, 'bob')}").json()["figures"]
    assert figures["alerts"]["opened"] == page["opened"] == 2
    admin_page = lab["admin"].get("/api/alerts/metrics", params=span).json()
    assert admin_page["opened"] == 3  # an Admin's page counts ana's own alert; no report does
    admins = lab["admin"].get(f"/api/reports/{made(lab, 'admin')}").json()["figures"]
    assert admins["alerts"]["opened"] == 2


def test_one_generate_row_and_one_view_row(lab: dict[str, Any]) -> None:
    report_id = made(lab, "admin")
    body = lab["admin"].get(f"/api/reports/{report_id}").json()
    with lab["app"].state.meta.connect() as con:
        (admin,) = con.execute("SELECT user_id FROM users WHERE username = 'admin'").fetchone()
    [(outcome, user, detail)] = audited(lab, "report.generate")
    assert (outcome, user) == ("success", admin)
    assert detail == {
        "report_id": report_id, "month": SEP, "timezone": "UTC",
        "sources": ["lin_auth", "win_dc"], "template_version": 1, "sha256": body["sha256"],
    }  # fmt: skip
    assert audited(lab, "report.view") == [
        ("success", admin, {"report_id": report_id, "month": SEP})
    ]


def test_no_delete_or_update_route_exists(lab: dict[str, Any]) -> None:
    report_id = made(lab, "admin")
    routes = [
        (sorted((c.methods or set()) - {"HEAD"}), c.path)
        for c in iter_route_contexts(lab["app"].routes)
        if c.path.startswith("/api/reports")
    ]
    assert routes == [
        (["POST"], "/api/reports"), (["GET"], "/api/reports"),
        (["PUT"], "/api/reports/monthly-run"), (["GET"], "/api/reports/{report_id}"),
        (["POST"], "/api/reports/{report_id}/print"),
    ]  # fmt: skip
    for method in ("DELETE", "PUT", "PATCH"):
        res = lab["admin"].request(method, f"/api/reports/{report_id}", headers=lab["h"])
        assert res.status_code == 405, method
    assert len(stored(lab)) == 1


def test_csrf_is_required_on_generate(lab: dict[str, Any]) -> None:
    res = lab["admin"].post("/api/reports", json={"month": SEP})
    assert (res.status_code, res.json()["code"]) == (403, "csrf_failed")
    assert stored(lab) == []


def test_a_second_generate_while_one_runs_is_refused_and_stores_nothing(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    inside, go_on = threading.Event(), threading.Event()
    real = report_store.monthly

    def slow(*args: Any, **kwargs: Any) -> Any:
        inside.set()
        assert go_on.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(report_store, "monthly", slow)
    first: list[Any] = []
    run = threading.Thread(target=lambda: first.append(gen(lab, "bob")))
    run.start()
    assert inside.wait(30)
    second = gen(lab, "admin")
    assert (second.status_code, second.json()) == (
        409, {"detail": "A report is being generated", "code": "report_busy"},
    )  # fmt: skip
    assert lab["admin"].get("/api/reports").json()["generate"]["off"]["reason"] == "busy"
    go_on.set()
    run.join(30)
    assert first[0].status_code == 201, first[0].text
    assert [r[0] for r in stored(lab)] == [first[0].json()["report_id"]]


def test_a_failed_read_stores_no_row(lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*args: Any, **kwargs: Any) -> Any:
        raise QueryTimeoutError("Query exceeded 20s and was stopped")

    monkeypatch.setattr(lab["app"].state.engine, "run", run)
    res = gen(lab, "admin")
    assert (res.status_code, res.json()["code"]) == (408, "query_timeout")
    assert stored(lab) == []
    [(outcome, _, detail)] = audited(lab, "report.generate")
    assert (outcome, detail) == ("failure", {"month": SEP, "error": "query_timeout"})
    assert gen(lab, "admin").status_code == 408  # the lock was let go


def test_generate_is_off_until_40_hours_after_the_month(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    opens = datetime(2026, 10, 2, 16, 0, tzinfo=UTC)
    pin_now(opens - timedelta(seconds=1))
    res = gen(lab, "admin")
    assert (res.status_code, res.json()["code"]) == (409, "report_not_open")
    state = lab["admin"].get("/api/reports").json()["generate"]
    assert (state["month"], state["off"]["reason"]) == (SEP, "not_open")
    assert state["off"]["opens_at"] == opens.isoformat()
    assert stored(lab) == []
    pin_now(opens)
    assert gen(lab, "admin").status_code == 201
    assert lab["admin"].get("/api/reports").json()["generate"]["off"] is None


def test_generate_is_refused_while_the_ai_rollup_builds(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab["app"].state.ai_rollup, "rebuilding", lambda: True)
    res = gen(lab, "admin")
    assert (res.status_code, res.json()["code"]) == (409, "report_busy")
    assert lab["admin"].get("/api/reports").json()["generate"]["off"]["reason"] == "recalculating"
    assert stored(lab) == []


def test_a_month_a_source_no_longer_keeps_whole_is_refused_and_named(lab: dict[str, Any]) -> None:
    _marks(lab, "2026-09-04", "lin_auth")
    res = gen(lab, "bob")
    assert (res.status_code, res.json()["code"]) == (409, "report_not_whole")
    assert "lin_auth" in res.json()["detail"] and "win_dc" not in res.json()["detail"]
    page = lab["admin"].get("/api/reports").json()
    assert page["generate"]["off"]["reason"] == "not_whole"
    assert page["generate"]["off"]["not_whole"] == [
        {"source_id": "lin_auth", "reason": "keeps_fewer", "days": 30,
         "kept_from": "2026-09-04", "raised_on": None},
    ]  # fmt: skip
    # The notice before the month ends: every source keeps fewer than 38 days.
    assert page["keeps_fewer"] == ["lin_auth", "win_dc"]
    assert lab["bob"].get("/api/reports").json()["keeps_fewer"] == ["lin_auth"]
    # The sources each reader's notice and "All N sources" are judged against: their own.
    assert page["sources"] == ["lin_auth", "win_dc"]
    assert lab["bob"].get("/api/reports").json()["sources"] == ["lin_auth"]
    assert stored(lab) == []


def test_a_half_hour_zone_is_refused(lab: dict[str, Any]) -> None:
    lab["app"].state.config.schedules.timezone = "Asia/Kolkata"
    res = gen(lab, "admin")
    assert (res.status_code, res.json()["code"]) == (409, "report_zone")
    assert lab["admin"].get("/api/reports").json()["generate"]["off"] == {
        "reason": "zone", "detail": "Monthly reports need a time zone on the hour",
        "opens_at": None, "not_whole": [],
    }  # fmt: skip


def test_a_stored_report_opens_after_its_days_are_gone(lab: dict[str, Any]) -> None:
    report_id = made(lab, "admin")
    before = lab["admin"].get(f"/api/reports/{report_id}").json()
    assert [s["key"] for s in before["text"]["sections"]] == [
        "funnel", "detections", "ai", "risks", "sources",
    ]  # fmt: skip
    shutil.rmtree(lab["app"].state.lake_dir)
    _marks(lab, "2026-10-09")
    after = lab["admin"].get(f"/api/reports/{report_id}").json()
    assert after == before


def test_a_removed_source_flags_an_admins_report_and_not_an_analysts(
    lab: dict[str, Any],
) -> None:
    with lab["app"].state.meta.connect() as con:
        con.execute(
            "INSERT INTO audit_log (ts, user_id, action, outcome, detail)"
            " VALUES (?, 'u', 'source.delete', 'success', ?)",
            (IN_SEP.isoformat(), json.dumps({"source_id": "old_fw"})),
        )
    admins = lab["admin"].get(f"/api/reports/{made(lab, 'admin')}").json()
    assert admins["figures"]["health"]["removed"] is True
    assert any("removed" in line for line in admins["text"]["header"])
    bobs = lab["bob"].get(f"/api/reports/{made(lab, 'bob')}").json()
    assert bobs["figures"]["health"]["removed"] is None
    assert not any("removed" in line for line in bobs["text"]["header"])
    assert "old_fw" not in json.dumps(admins) + json.dumps(bobs)


def test_the_hash_is_the_figures_hash(lab: dict[str, Any]) -> None:
    report_id = made(lab, "admin")
    body = lab["admin"].get(f"/api/reports/{report_id}").json()
    [(rid, text, sha)] = stored(lab)
    assert rid == report_id and sha == hashlib.sha256(text.encode()).hexdigest()
    assert json.loads(text) == body["figures"]
    assert (body["sha256"], body["hash_prefix"]) == (sha, sha[:12])


@pytest.mark.parametrize("name", ["9999-12", "0000-01", "0001-01"])
def test_a_month_no_date_can_hold_is_refused_and_audited(lab: dict[str, Any], name: str) -> None:
    """9999-12 ends in year 10000, 0000-01 starts in year 0, and the day before 0001-01 (read
    for the gap rule) is in year 0: no date holds them. A typed refusal with its failure row,
    never a bare ValueError or OverflowError."""
    res = gen(lab, "bob", name)
    assert (res.status_code, res.json()["code"]) == (400, "param_invalid")
    assert stored(lab) == []
    [(outcome, _, detail)] = audited(lab, "report.generate")
    assert (outcome, detail) == ("failure", {"month": name, "error": "param_invalid"})


def test_october_is_compared_with_the_stored_september(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    """Two months in a row through the route: October names September's stored report for
    every figure, top risk check 5 is judged against September's 0 High or Critical matched
    events, and the sentences say the change (decision row 4)."""
    september = made(lab, "admin")
    seed_matches(lab["app"].state.meta, datetime(2026, 10, 20, 9, 0, tzinfo=UTC))
    pin_now(OCT_OPEN)
    res = gen(lab, "admin", OCT)
    assert res.status_code == 201, res.text
    october = lab["admin"].get(f"/api/reports/{res.json()['report_id']}").json()
    assert {k: v["report_id"] for k, v in october["compared_with"].items()} == dict.fromkeys(
        report_store.COMPARE, september
    )
    risks = {r["key"]: r["cites"] for r in october["figures"]["risks"]}
    assert risks["more_high_matches"]["before"] == 0 < risks["more_high_matches"]["matched"]
    assert "up from none the month before" in json.dumps(october["text"])


def test_a_month_before_any_source_was_added_is_refused_and_stores_nothing(
    lab: dict[str, Any],
) -> None:
    """Both sources were added in June: May reads no source, so no report of it exists for
    anyone to list (a report with no source in scope would pass every reader's read rule)."""
    res = gen(lab, "admin", "2026-05")
    assert (res.status_code, res.json()["code"]) == (409, "report_no_source")
    assert stored(lab) == []
    [(outcome, _, detail)] = audited(lab, "report.generate")
    assert (outcome, detail) == ("failure", {"month": "2026-05", "error": "report_no_source"})
    for who in ("ana", "aud"):
        assert lab[who].get("/api/reports").json()["reports"] == []


def test_a_report_says_the_fewest_days_its_sources_keep_now(lab: dict[str, Any]) -> None:
    """The document's links say until when a day of the month is kept (decision row 3): the
    fewest days a source the report read keeps when it is opened, not when it was made."""
    report_id = made(lab, "admin")
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE sources SET retention_days = 45 WHERE source_id = 'win_dc'")
        con.execute("UPDATE sources SET retention_days = 60 WHERE source_id = 'lin_auth'")
    body = lab["admin"].get(f"/api/reports/{report_id}").json()
    assert body["keep_days"] == 45
    assert body["flag_labels"]["volume_outlier"] == "Volume outlier"


def test_a_removed_source_keeps_the_orphan_days_retention_uses(lab: dict[str, Any]) -> None:
    """A source in scope that is no longer set up is kept for `orphan_retention_days`, as
    `apply_retention` keeps it; with every source removed that is the answer, never None."""
    report_id = made(lab, "admin")
    state = lab["app"].state
    orphan = state.config.maintenance.orphan_retention_days
    in_scope = lab["admin"].get(f"/api/reports/{report_id}").json()["sources"]
    assert len(in_scope) >= 2
    with state.meta.connect() as con:
        con.execute("UPDATE sources SET retention_days = ?", (orphan + 30,))
    state.sources.delete(in_scope[0])
    assert lab["admin"].get(f"/api/reports/{report_id}").json()["keep_days"] == orphan
    for source_id in in_scope[1:]:
        state.sources.delete(source_id)
    assert lab["admin"].get(f"/api/reports/{report_id}").json()["keep_days"] == orphan


def printed(lab: dict[str, Any], who: str, report_id: str) -> Any:
    """POST /api/reports/{id}/print as `who`, as the page's `beforeprint` listener sends it."""
    headers = lab["h"] if who == "admin" else {}
    return lab[who].post(f"/api/reports/{report_id}/print", headers=headers)


def test_one_print_row_per_call(lab: dict[str, Any]) -> None:
    """Decision row 16: each print writes one `report.print` row, and nothing else changes."""
    report_id = made(lab, "bob")
    before = stored(lab)
    for _ in range(2):
        res = printed(lab, "aud", report_id)  # an Auditor reads, so prints (D220)
        assert (res.status_code, res.content) == (204, b"")
    with lab["app"].state.meta.connect() as con:
        (aud,) = con.execute("SELECT user_id FROM users WHERE username = 'aud'").fetchone()
    row = ("success", aud, {"report_id": report_id, "month": SEP})
    assert audited(lab, "report.print") == [row, row]
    assert stored(lab) == before
    assert audited(lab, "report.view") == []  # a print is not an open


def test_print_needs_read_access_to_the_report(lab: dict[str, Any]) -> None:
    """A report the caller may not open answers 404 to a print too, and writes no row."""
    admins = made(lab, "admin")  # read win_dc, which ana may not read
    for report_id in (admins, "no-such-report"):
        res = printed(lab, "ana", report_id)
        assert (res.status_code, res.json()["code"]) == (404, "not_found")
    assert audited(lab, "report.print") == []
    res = lab["admin"].post(f"/api/reports/{admins}/print")  # the browser session's CSRF
    assert (res.status_code, res.json()["code"]) == (403, "csrf_failed")
    assert audited(lab, "report.print") == []


def test_the_csp_header_is_unchanged(lab: dict[str, Any]) -> None:
    """The print rules live in the bundled stylesheet (decision row 11): the policy string
    is main's, word for word, with only the per-response nonce in it."""
    header = lab["admin"].get("/api/reports").headers["content-security-policy"]
    assert re.sub(r"'nonce-[A-Za-z0-9_-]+'", "'nonce-N'", header) == (
        "default-src 'self'; script-src 'self'; style-src 'self' 'nonce-N'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
