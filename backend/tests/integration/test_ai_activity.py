"""AI usage Activity (ADR-0054, D283): Activity by hour rows split at 30-minute gaps of the
hourly use rows, Claude Code sessions, the score from `app.ai.flags`, and the panels from
AI Watch's daily rows."""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ingest.records import DecodedLine
from app.ingest.writer import LakeWriter
from app.templates.loader import parse_template
from app.templates.runtime import TemplateNormalizer
from tests.integration.test_schedules import NOW, make_lab  # NOW is a Saturday, 12:00 UTC

ROOT = Path(__file__).resolve().parents[3]
# 08:00, 08:10, 08:50 share an hour: the 40 minutes inside it are not seen. 09:05 is 15
# minutes after 08:50, so the same row; 11:00 starts a second one.
DNS_TIMES = ("08:00", "08:10", "08:50", "09:05", "11:00")


def _dns(at: str, client: str = "10.99.0.7", day: int = 10, sec: int = 0) -> str:
    return (
        f"<30>Oct {day:2d} {at}:{sec:02d} ns1 named[800]: client {client}#53 (chatgpt.com): "
        "query: chatgpt.com IN A +E(0)K (10.20.0.53)"
    )


def _write(app: Any, template: str, lines: list[str], source: str) -> None:
    spec = parse_template((ROOT / "templates" / "starter" / f"{template}.yaml").read_text())
    norm = TemplateNormalizer(spec, template, clock=lambda: NOW)
    rows = []
    for x in lines:
        # As the source sends it: the Microsoft 365 source is the connector (D284).
        m365 = source == "m365"
        line = DecodedLine(text=x, bytes_invalid=False, truncated=False, connector=m365)
        r = norm.normalize(line)
        r["source_id"] = source
        rows.append(r)
    LakeWriter(app.state.engine._lake).write(rows)


def _hook(t: str, event: str, **attr: Any) -> str:
    return json.dumps({
        "signal": "log", "time": t, "service": "claude-hooks", "event": event,
        "attr": {"event_name": event, "session_id": "s-77", "claude_account_email": "alice@example.com",
                 **attr},
        "body": event, "resource": {"service_name": "claude-hooks", "host_name": "ws-0042"},
    })  # fmt: skip


@pytest.fixture(autouse=True)
def _now(pin_now: Callable[[datetime], None]) -> None:
    pin_now(NOW)


@pytest.fixture
def lab(tmp_path: Path) -> Any:
    out = make_lab(tmp_path)
    # A registered DNS source, so rows say its kind; its folder stays empty.
    (tmp_path / "logs" / "dns").mkdir()
    body = {"source_id": "dns", "format": "syslog", "path": str(tmp_path / "logs" / "dns"),
            "template_id": "dns_bind"}  # fmt: skip
    assert out["admin"].post("/api/sources", json=body, headers=out["h"]).status_code == 201
    rows = []
    hooks = [
        _hook("2026-10-10T10:00:00Z", "claude_hooks.pre_tool_use", tool_name="mcp__wiki__search",
              mcp_server_name="wiki", mcp_tool_name="search"),
        _hook("2026-10-10T10:00:05Z", "claude_hooks.post_tool_use_failure", tool_name="Bash"),
    ]  # fmt: skip
    for template, lines, source in (
        ("dns_bind", [_dns(t) for t in DNS_TIMES], "dns"),
        ("claude_hooks", hooks, "hooks"),
    ):
        spec = parse_template((ROOT / "templates" / "starter" / f"{template}.yaml").read_text())
        norm = TemplateNormalizer(spec, template, clock=lambda: NOW)
        for x in lines:
            r = norm.normalize(DecodedLine(text=x, bytes_invalid=False, truncated=False))
            r["source_id"] = source
            rows.append(r)
    LakeWriter(out["app"].state.engine._lake).write(rows)
    return out


def _get(client: Any, **q: Any) -> dict[str, Any]:
    res = client.get("/api/ai/activity", params={"days": 1, **q})
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


def test_activity_by_hour_rows_and_their_score(lab: dict[str, Any]) -> None:
    body = _get(lab["admin"])
    hourly = [r for r in body["rows"] if r["kind"] == "hourly"]
    assert [(r["service_id"], r["activity"]) for r in hourly] == [("chatgpt", 1), ("chatgpt", 4)]
    _, early = hourly
    assert early["first"].startswith("2026-10-10T08:00") and early["last"].startswith(
        "2026-10-10T09:05"
    )
    assert early["device"] == "10.99.0.7" and early["person"] is None
    # Unreviewed 2, First seen 2 (never seen before the window), After hours 1 (a
    # Saturday): no volume outlier without 7 earlier active days.
    assert early["flags"] == ["unreviewed", "first_seen", "after_hours"] and early["score"] == 5
    assert body["points"]["not_approved"] == 4 and body["labels"]["after_hours"] == "After hours"
    assert "Mon, Tue, Wed, Thu, Fri, 08:00 to 18:00 (UTC)" == body["hours"]
    assert early["sources"] == ["DNS"]  # the source's kind, from its template


def test_a_row_opens_its_own_events_in_logs(lab: dict[str, Any], monkeypatch: Any) -> None:
    """Server-built SQL for one row (rule 13, ADR-0039): the events of its service from the
    addresses and machines its hours were read from, though another device used the
    service in the same hours. It names no person, so a viewer without View people in AI
    usage gets the same SQL (D242)."""
    _write(lab["app"], "dns_bind", [_dns("08:30", "10.99.0.6")], "dns")
    early = [r for r in _get(lab["admin"])["rows"] if r["device"] == "10.99.0.7"][-1]
    assert early["addresses"] == ["10.99.0.7"]
    q = {"service_id": "chatgpt", "first": early["first"], "last": early["last"],
         "address": early["addresses"], "machine": early["machines"]}  # fmt: skip
    drill = lab["admin"].get("/api/ai/activity/drill", params=q).json()
    assert "{from}" in drill["sql"]
    sql = drill["sql"].replace("{from}", drill["start"]).replace("{to}", drill["end"])
    res = lab["admin"].post("/api/query", json={"sql": sql}, headers=lab["h"])
    assert res.status_code == 200, res.text
    events = res.json()["rows"]
    assert len(events) == 4 and {e[4] for e in events} == {"10.99.0.7"}  # one per event
    monkeypatch.setattr("app.api.ai.can_view_people", lambda user: False)
    assert lab["admin"].get("/api/ai/activity/drill", params=q).json()["sql"] == drill["sql"]
    for bad in ({**q, "service_id": "x' OR 1=1 --"}, {**q, "address": [], "machine": []}):
        assert lab["admin"].get("/api/ai/activity/drill", params=bad).status_code == 400


def test_the_panels_say_when_their_rows_are_cut(lab: dict[str, Any], monkeypatch: Any) -> None:
    assert _get(lab["admin"])["panels_cut"] is False
    monkeypatch.setattr("app.ai.usage.DAILY_ROWS", 1)
    monkeypatch.setattr("app.ai.activity.DAILY_ROWS", 1)
    lab["app"].state.page_cache.clear()
    assert _get(lab["admin"])["panels_cut"] is True


def test_a_session_row_and_its_chips(lab: dict[str, Any]) -> None:
    rows = _get(lab["admin"])["rows"]
    (s,) = [r for r in rows if r["kind"] == "session"]
    assert s["session_id"] == "s-77" and s["person"] == "alice@example.com"
    assert s["service_id"] == "anthropic_api" and s["activity"] == 1
    assert s["sources"] == ["Hooks"]
    assert s["flags"] == ["unreviewed", "new_mcp", "after_hours"] and s["score"] == 6
    assert s["chips"] == ["blocked"]
    # Sorted by score, then last active.
    assert [r["score"] for r in rows] == sorted((r["score"] for r in rows), reverse=True)


def test_panels_count_from_the_daily_rows(lab: dict[str, Any]) -> None:
    body = _get(lab["admin"])
    day = {d["day"]: d for d in body["days"]}
    assert day["2026-10-10"]["events"] == 5 and day["2026-10-10"]["flagged"] == 3
    assert [s["service_id"] for s in body["services"]] == ["chatgpt"]
    # The device with no person is counted apart, never as a person (AI Watch's rule).
    assert body["approval"]["unreviewed"] == {"services": 1, "people": 0, "devices": 1}
    assert body["services"][0]["devices"] == 1
    assert body["sensitive"] == 0  # the AI Watch card's rule; no telemetry in this lab


def test_working_hours_change_the_after_hours_flag(lab: dict[str, Any]) -> None:
    a, h = lab["admin"], lab["h"]
    body = {"enabled": False, "work_days": [5], "work_start": "08:00", "work_end": "18:00"}
    assert a.put("/api/ai/watch", json=body, headers=h).status_code == 200
    rows = _get(a)["rows"]
    assert all("after_hours" not in r["flags"] for r in rows)


def test_only_the_callers_sources(lab: dict[str, Any]) -> None:
    body = _get(lab["ana"])  # ana reads only the Linux group
    assert body["rows"] == [] and body["services"] == []


def test_ninety_days_at_most(lab: dict[str, Any]) -> None:
    start = (NOW - timedelta(days=200)).isoformat()
    body = _get(lab["admin"], start=start)
    assert body["start"].startswith((NOW - timedelta(days=90)).date().isoformat())


def test_no_hidden_name_in_any_field(lab: dict[str, Any], monkeypatch: Any) -> None:
    """Without View people in AI usage (D242), a row whose person is matched shows the
    machine, and nothing else in the answer, its key included, carries the name."""
    # 10.20.1.5 is alice's address at 08:00 in the lab's logon events.
    _write(lab["app"], "dns_bind", [_dns("08:20", "10.20.1.5")], "dns")
    named = _get(lab["admin"])
    assert any(r["person"] == "alice" and r["kind"] == "hourly" for r in named["rows"])
    monkeypatch.setattr("app.api.ai.can_view_people", lambda user: False)
    lab["app"].state.page_cache.clear()
    res = lab["admin"].get("/api/ai/activity", params={"days": 1})
    assert "alice" not in res.text
    assert all(r["masked"] for r in res.json()["rows"] if r["device"])


def test_seven_days_read_closed_days_from_the_rollup(lab: dict[str, Any]) -> None:
    """The page's default 7 days read closed days from the hourly rollup (ADR-0035 row 8):
    the same split as from events."""
    _write(lab["app"], "dns_bind", [_dns(t, "10.99.0.8", 8) for t in DNS_TIMES], "dns")
    assert lab["app"].state.ai_rollup.run().built >= 1
    rows = _get(lab["admin"], days=7)["rows"]
    got = [r["activity"] for r in rows if r["device"] == "10.99.0.8"]
    assert sorted(got) == [1, 4]


def test_a_volume_outlier_fires_after_seven_active_days(lab: dict[str, Any]) -> None:
    usual = [_dns("09:00", "10.99.0.9", d) for d in range(2, 10)]  # one a day, Oct 2 to 9
    burst = [_dns("10:00", "10.99.0.9", 10, s) for s in range(25)]
    _write(lab["app"], "dns_bind", usual + burst, "dns")
    rows = [r for r in _get(lab["admin"])["rows"] if r["device"] == "10.99.0.9"]
    assert [r["activity"] for r in rows] == [25]
    assert "volume_outlier" in rows[0]["flags"]
    # The usual rows of the earlier days are outside the window and never flagged.


def test_a_personal_claude_account_is_a_chip(lab: dict[str, Any], monkeypatch: Any) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(lab["app"].state.identities, "load",
                        lambda: SimpleNamespace(domains=["example.org"]))  # fmt: skip
    (s,) = [r for r in _get(lab["admin"])["rows"] if r["kind"] == "session"]
    assert s["chips"] == ["personal_account", "blocked"]
    assert s["score"] == 6  # chips are not scored


def test_at_most_the_newest_rows_are_scored(lab: dict[str, Any], monkeypatch: Any) -> None:
    monkeypatch.setattr("app.ai.activity.MAX_ROWS", 2)
    body = _get(lab["admin"])
    assert body["cut"] is True and len(body["rows"]) == 2
    # The newest two of both kinds: the 11:00 hourly row and the 10:00 session.
    assert sorted(r["kind"] for r in body["rows"]) == ["hourly", "session"]


def test_a_device_seen_with_a_person_is_not_counted_as_a_device(lab: dict[str, Any]) -> None:
    """AI Watch's rule (`Users`): a machine seen both with and without a person in the
    window counts as that person's, never again as a device."""
    # 10.20.1.5 is alice's address at 08:00 in the lab's logon events, and no one's later.
    lines = [_dns("08:20", "10.20.1.5"), _dns("11:30", "10.20.1.5")]
    _write(lab["app"], "dns_bind", lines, "dns")
    rows = [r for r in _get(lab["admin"])["rows"] if "10.20.1.5" in r["addresses"]]
    assert {r["person"] for r in rows} == {"alice", None}
    (svc,) = _get(lab["admin"])["services"]
    assert svc["devices"] == 1  # 10.99.0.7 only; 10.20.1.5 was seen with alice
