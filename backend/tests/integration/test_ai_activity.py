"""AI usage Activity (ADR-0054, D283): Activity by hour rows split at 30-minute gaps of the
hourly use rows, Claude Code sessions, the score from `app.ai.flags`, and the panels from
AI Watch's daily rows."""

import json
import shutil
from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from app.ai.activity import _match
from app.ai.identity import IdentityMap
from app.ingest.records import DecodedLine
from app.ingest.retention import RetentionJob, record
from app.ingest.writer import LakeWriter
from app.templates.loader import parse_template
from app.templates.runtime import TemplateNormalizer
from tests.integration.test_addresses import add_source, logon_line, userid_line
from tests.integration.test_example_searches import _gp as _gp_line
from tests.integration.test_example_searches import _pan_dhcp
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
    monkeypatch.setattr(lab["app"].state.identities, "load",
                        lambda: IdentityMap(domains=["example.org"]))  # fmt: skip
    (s,) = [r for r in _get(lab["admin"])["rows"] if r["kind"] == "session"]
    assert s["chips"] == ["personal_account", "blocked"]
    assert s["score"] == 6  # chips are not scored


def test_the_list_keeps_the_newest_rows_and_says_of_how_many(
    lab: dict[str, Any], monkeypatch: Any
) -> None:
    """Only the list stops at its newest MAX_ROWS (ADR-0054 row 3; owner, 2026-12-06), and
    the answer says how many rows the range holds, for the page's note and the monthly
    report's "from the newest 5,000 of N rows"."""
    body = _get(lab["admin"])
    assert (body["cut"], body["total_rows"], len(body["rows"])) == (False, 3, 3)
    monkeypatch.setattr("app.ai.activity.MAX_ROWS", 2)
    lab["app"].state.page_cache.clear()
    body = _get(lab["admin"])
    assert body["cut"] is True and len(body["rows"]) == 2 and body["total_rows"] == 3
    # The newest two of both kinds: the 11:00 hourly row and the 10:00 session.
    assert sorted(r["kind"] for r in body["rows"]) == ["hourly", "session"]


def test_totals_cover_every_row_when_the_list_is_cut(
    lab: dict[str, Any], tmp_path: Path, monkeypatch: Any
) -> None:
    """Totals and counts cover every row of the range; only the list is the newest rows
    (owner, 2026-12-06). ChatGPT is approved and in use since the 1st, so a row past the
    list is flagged only by its own hours or volume: After hours on Saturday the 3rd and
    Sunday the 4th, Volume outlier on Friday the 9th (60 events after eight days of 15),
    nothing Monday to Thursday in working hours. A handover on the 10th is possible."""
    _status(lab, "chatgpt", "approved")
    usual = [_dns("10:00", "10.40.0.30", d, s) for d in range(1, 9) for s in range(15)]
    burst = [_dns("10:00", "10.40.0.30", 9, s) for s in range(60)]
    _write(lab["app"], "dns_bind", usual + burst, "dns")
    logons = [logon_line("alice", "10.40.0.12", "09:00:00"), logon_line("bob", "10.40.0.12", "09:30:00")]  # fmt: skip
    add_source(lab, tmp_path, "dc", "windows_nxlog_json", logons)
    _write(lab["app"], "dns_bind", [_dns("09:10", "10.40.0.12"), _dns("09:50", "10.40.0.12")],
           "dns")  # fmt: skip
    full = _get(lab["admin"], days=8)
    flagged = {d["day"]: d["flagged"] for d in full["days"] if d["flagged"]}
    assert flagged == {"2026-10-03": 1, "2026-10-04": 1, "2026-10-09": 1, "2026-10-10": 4}
    assert (full["cut"], full["possible_rows"], full["total_rows"]) == (False, 1, 11)
    monkeypatch.setattr("app.ai.activity.MAX_ROWS", 1)
    lab["app"].state.page_cache.clear()
    cut = _get(lab["admin"], days=8)
    assert cut["cut"] is True and len(cut["rows"]) == 1
    for k in ("days", "services", "approval", "people", "devices", "possible_rows", "sensitive",
              "total_rows"):  # fmt: skip
        assert cut[k] == full[k], k


def _sessions(lab: dict[str, Any], n: int) -> None:
    """n more Claude Code sessions early on Saturday the 10th (After hours), each older than
    every other row of the lab."""
    lines = [_hook(f"2026-10-10T0{h}:00:00Z", "claude_hooks.pre_tool_use", session_id=f"s-{h}",
                   tool_name="Bash") for h in range(1, n + 1)]  # fmt: skip
    _write(lab["app"], "claude_hooks", lines, "hooks")


def test_sessions_past_the_list_are_counted(lab: dict[str, Any], monkeypatch: Any) -> None:
    """Claude Code sessions are read past the list and counted like the other kinds: with
    the list cut to its newest row, the three early sessions still count in the totals and
    the flagged line (owner, 2026-12-06)."""
    _sessions(lab, 3)
    full = _get(lab["admin"])
    assert sum(r["kind"] == "session" for r in full["rows"]) == 4
    assert (full["cut"], full["total_rows"]) == (False, 6)
    monkeypatch.setattr("app.ai.activity.MAX_ROWS", 1)
    lab["app"].state.page_cache.clear()
    cut = _get(lab["admin"])
    assert cut["cut"] is True and [r["kind"] for r in cut["rows"]] == ["hourly"]
    assert (cut["total_rows"], cut["days"]) == (6, full["days"])


def test_a_sessions_read_at_its_ceiling_says_the_counts_are_partial(
    lab: dict[str, Any], monkeypatch: Any
) -> None:
    """A range with more Claude Code sessions than one read returns (the engine's ceiling)
    says its counts are partial rather than undercount them."""
    _sessions(lab, 3)
    assert _get(lab["admin"])["panels_cut"] is False
    monkeypatch.setattr("app.ai.activity.MAX_LIMIT", 3)
    lab["app"].state.page_cache.clear()
    assert _get(lab["admin"])["panels_cut"] is True


def _status(lab: dict[str, Any], sid: str, status: str) -> None:
    res = lab["admin"].put(f"/api/ai/services/{sid}/status", json={"status": status},
                           headers=lab["h"])  # fmt: skip
    assert res.status_code == 200, res.text


def _usual_and_burst(lab: dict[str, Any], ip: str, source: str) -> None:
    """One look-up a day from the 2nd to the 9th, then 25 on Saturday the 10th at 10:00."""
    usual = [_dns("09:00", ip, d) for d in range(2, 10)]
    burst = [_dns("10:00", ip, 10, s) for s in range(25)]
    _write(lab["app"], "dns_bind", usual + burst, source)


def test_volume_outlier_is_judged_on_each_rows_own_kept_days(lab: dict[str, Any]) -> None:
    """Volume outlier is judged per row (owner, 2026-12-06; ADR-0058 numbers row 10): a row
    needs 7 earlier days of its own person's use of the service still kept. Retention kept
    the source that saw 10.99.0.8 from the 4th, so its burst has 6 kept days before it and
    cannot be an outlier, while 10.99.0.9's, with 8, is one in the same answer; the answer
    names no one day for the whole page."""
    _usual_and_burst(lab, "10.99.0.9", "dns")
    _usual_and_burst(lab, "10.99.0.8", "dns_short")
    RetentionJob(
        lab["app"].state.engine._lake,
        {"dns_short": 6},
        default_days=3650,
        today=lambda: date(2026, 10, 10),
        mark=partial(record, lab["app"].state.meta),
    ).run()
    body = _get(lab["admin"])
    bursts = {r["device"]: r["flags"] for r in body["rows"] if r["activity"] == 25}
    assert {d: "volume_outlier" in f for d, f in bursts.items()} == {
        "10.99.0.9": True,
        "10.99.0.8": False,
    }
    assert "judged_from" not in body


def test_a_new_source_does_not_stop_rows_whose_own_baseline_is_long_enough(
    lab: dict[str, Any],
) -> None:
    """A source added on the 9th that also saw the burst moves no row's judgement: the
    row's own baseline still has its 8 earlier days from the older source. One page-wide
    day (the newest mark plus 7) said Volume outlier could not be judged in this range
    while the row carried it."""
    _usual_and_burst(lab, "10.99.0.9", "dns")
    late = [_dns("11:30", "10.99.0.9", 9), _dns("10:00", "10.99.0.9", 10, 30)]
    _write(lab["app"], "dns_bind", late, "dns_new")
    record(lab["app"].state.meta, "dns_new", date(2026, 10, 9), date(2026, 10, 9))
    body = _get(lab["admin"])
    (row,) = [r for r in body["rows"] if r["device"] == "10.99.0.9"]
    assert row["activity"] == 26 and "volume_outlier" in row["flags"]
    assert "judged_from" not in body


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


# --- How each Activity by hour row's person was found (ADR-0048 C1, C6, L1 to L5). Each
# case looks up chatgpt.com from its own address, so its row is its own.
def _source(lab: dict[str, Any], tmp_path: Path, sid: str, template: str) -> None:
    """A registered source, so its rows say their template (W3); its folder stays empty."""
    (tmp_path / "logs" / sid).mkdir()
    body = {"source_id": sid, "format": "syslog", "path": str(tmp_path / "logs" / sid),
            "template_id": template}  # fmt: skip
    assert lab["admin"].post("/api/sources", json=body, headers=lab["h"]).status_code == 201


def _signin(at: str, user: str, device: str) -> str:
    spec = parse_template((ROOT / "templates" / "starter" / "m365_signin.yaml").read_text())
    record = json.loads(next(x.input for x in spec.tests if x.name == "successful sign-in"))
    record |= {"createdDateTime": f"2026-10-10T{at}Z", "userPrincipalName": user,
               "deviceDetail": {"displayName": device}}  # fmt: skip
    return json.dumps(record, separators=(",", ":"))  # as Graph sends it


def _gp(at: str, event: str, user: str, ip: str) -> str:
    return (
        _gp_line(at, event, user, "LAPTOP-A", ip)
        .replace("Oct  9", "Oct 10")
        .replace("2026/10/09", "2026/10/10")
    )


def _rows(lab: dict[str, Any], address: str) -> list[dict[str, Any]]:
    lab["app"].state.page_cache.clear()
    return [r for r in _get(lab["admin"])["rows"] if address in r["addresses"]]


MATCHES = {
    # A User-ID login refreshed at 11:00: held until the refresh, not by the cap.
    "userid": ([("paloalto_userid", "userid", [
        userid_line("alice", "10.40.0.5", "10:30:00"), userid_line("alice", "10.40.0.5", "11:00:00"),
    ])], "10.40.0.5", ("example\\alice", "userid", "10:30:00", "userid", False, None)),
    "vpn": ([("paloalto_globalprotect", "gp", [_gp("10:30:00", "gateway-connected", "alice",
                                                   "10.40.0.6")])],
            "10.40.0.6", ("alice", "vpn", "10:30:00", "gp", True, "2026-10-11T10:30:00+00:00")),
    "logon": ([("windows_nxlog_json", "dc", [logon_line("alice", "10.40.0.7", "10:30:00")])],
              "10.40.0.7", ("alice", "logon", "10:30:00", "dc", True, "2026-10-10T22:30:00+00:00")),
    # A DHCP lease names WS-0099; alice signed in on it at 10:10.
    "signin": ([("paloalto_system", "fw", [_pan_dhcp("10:00:00", "10.40.0.8", "00:00:5e:00:53:0a",
                                                     "WS-0099", day=10)]),
                ("m365_signin", "m365", [_signin("10:10:00", "alice@example.com", "WS-0099")])],
               "10.40.0.8", ("alice@example.com", "signin", "10:10:00", "m365", False, None)),
}  # fmt: skip


@pytest.mark.parametrize("kind", list(MATCHES))
def test_an_attributed_row_says_how_at_and_source(
    lab: dict[str, Any], tmp_path: Path, kind: str
) -> None:
    writes, address, want = MATCHES[kind]
    for template, source, lines in writes:
        if template == "windows_nxlog_json":  # needs its lookup table: through ingest
            add_source(lab, tmp_path, source, template, lines)
        else:
            _write(lab["app"], template, lines, source)
    _write(lab["app"], "dns_bind", [_dns("10:40", address)], "dns")
    (r,) = _rows(lab, address)
    got = (r["person"], r["how"], r["at"], r["source"], r["assumed"], r["assumed_until"])
    assert got == (want[0], want[1], f"2026-10-10T{want[2]}+00:00", *want[3:])
    assert (r["level"], r["older"], r["lookup_ip"]) == ("attributed", False, address)
    assert (r["possible"], r["possible_count"], r["reason"]) == ([], None, None)


def test_a_row_held_past_its_logon_by_the_cap_is_assumed(lab: dict[str, Any]) -> None:
    """The lab's alice logged on from 10.20.1.5 at 20:42:33 the day before, with no later
    logon: her hold at 08:20 is assumed, until its 12-hour cap (T3, L4)."""
    _write(lab["app"], "dns_bind", [_dns("08:20", "10.20.1.5")], "dns")
    (r,) = _rows(lab, "10.20.1.5")
    assert (r["person"], r["how"], r["source"]) == ("alice", "logon", "lin_auth")
    assert (r["at"], r["assumed"], r["assumed_until"]) == (
        "2026-10-09T20:42:33+00:00", True, "2026-10-10T08:42:33+00:00",
    )  # fmt: skip


def test_an_old_user_id_mapping_is_marked_older(lab: dict[str, Any]) -> None:
    _write(lab["app"], "paloalto_userid", [userid_line("alice", "10.40.0.9", "08:00:00")], "uid")
    _write(lab["app"], "dns_bind", [_dns("08:50", "10.40.0.9"), _dns("10:40", "10.40.0.9")], "dns")
    new, old = _rows(lab, "10.40.0.9")  # newest first
    assert (new["how"], new["older"], old["older"]) == ("userid", True, False)


def test_a_row_with_its_own_user_is_named_by_its_source(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """The firewall's own user on a traffic row (S1, L1); any other source's user on its
    own log line. Neither has a span: no start, no end."""
    _source(lab, tmp_path, "pan", "paloalto_threat")
    _source(lab, tmp_path, "gw", "cef_generic")
    spec = parse_template((ROOT / "templates" / "starter" / "paloalto_threat.yaml").read_text())
    url = next(x.input for x in spec.tests if x.name.startswith("URL Filtering row"))
    url = url.replace("Oct  9 20:44:00", "Oct 10 10:44:00").replace(
        "2026/10/09 20:44:00", "2026/10/10 10:44:00"
    )
    _write(lab["app"], "paloalto_threat", [url.replace("10.20.1.5", "10.40.0.10")], "pan")
    cef = ("<134>Oct 10 10:50:00 gw01 CEF:0|ExampleCorp|WebGW|1.0|allow|Web request|1|"
           "src=10.40.0.11 suser=bob dhost=chatgpt.com")  # fmt: skip
    _write(lab["app"], "cef_generic", [cef], "gw")
    (fw,) = _rows(lab, "10.40.0.10")
    (log,) = _rows(lab, "10.40.0.11")
    assert (fw["person"], fw["level"], fw["how"], fw["source"]) == (
        "example\\alice", "attributed", "firewall", "pan",
    )  # fmt: skip
    assert (log["person"], log["how"], log["source"]) == ("bob", "log", "gw")
    assert [(r["at"], r["assumed"]) for r in (fw, log)] == [(None, False)] * 2


def test_a_row_across_a_handover_is_possible_with_both_names_and_the_count(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """alice logs on at 09:00 and bob at 09:30 from one address; the row from 09:10 to
    09:50 names neither, lists both, and counts apart from people and devices (C1, C6)."""
    lines = [
        logon_line("alice", "10.40.0.12", "09:00:00"),
        logon_line("bob", "10.40.0.12", "09:30:00"),
    ]
    add_source(lab, tmp_path, "dc", "windows_nxlog_json", lines)
    _write(
        lab["app"], "dns_bind", [_dns("09:10", "10.40.0.12"), _dns("09:50", "10.40.0.12")], "dns"
    )
    (r,) = _rows(lab, "10.40.0.12")
    assert (r["person"], r["device"], r["level"], r["how"]) == (None, "WS-0042", "possible", None)
    assert (r["possible"], r["possible_count"], r["reason"]) == (["alice", "bob"], 2, "handover")
    assert r["lookup_ip"] == "10.40.0.12" and r["at"] is None
    assert r["lookup_from"] == "2026-10-10T09:10:00+00:00"
    assert r["last"] == "2026-10-10T09:50:00+00:00"
    # The label's card reads the row's hour, and names the people the row lists (B8).
    look = lab["admin"].get
    hour = look("/api/addresses/10.40.0.12", params={"at": r["last"], "since": r["lookup_from"]})
    assert sorted(x["person"] for x in hour.json()["spans"] if x["person"]) == ["alice", "bob"]
    # At the last event alone, bob held it; a start after the time, or over an hour before
    # it, is refused.
    point = look("/api/addresses/10.40.0.12", params={"at": r["last"]}).json()
    assert [x["person"] for x in point["spans"] if x["person"]] == ["bob"]
    for since in ("2026-10-10T09:51:00Z", "2026-10-10T08:49:00Z"):
        bad = look("/api/addresses/10.40.0.12", params={"at": r["last"], "since": since})
        assert bad.status_code == 400, since
    body = _get(lab["admin"])
    assert body["possible_rows"] == 1 == sum(r["level"] == "possible" for r in body["rows"])
    assert body["services"][0]["people"] == 0  # 10.99.0.7 and WS-0042 are devices (D115)
    assert body["services"][0]["devices"] == 2


def test_a_window_never_mixes_levels(lab: dict[str, Any]) -> None:
    """WS-0077 holds 10.40.0.13 by its lease all morning; alice's User-ID mapping covers
    part of its 09:00 hour, nobody its 10:00 hour. Fifteen minutes apart, the two hours
    are still two rows: possible (partial), then not matched (W1)."""
    lease = _pan_dhcp("08:00:00", "10.40.0.13", "00:00:5e:00:53:0b", "WS-0077", day=10)
    _write(lab["app"], "paloalto_system", [lease], "fw")
    login = userid_line("alice", "10.40.0.13", "09:00:00")
    logout = userid_line("alice", "10.40.0.13", "09:30:00").replace("USERID,login", "USERID,logout")
    _write(lab["app"], "paloalto_userid", [login, logout], "uid")
    times = ("09:10", "09:50", "10:05")
    _write(lab["app"], "dns_bind", [_dns(t, "10.40.0.13") for t in times], "dns")
    got = [(r["device"], r["level"], r["possible"], r["reason"], r["activity"])
           for r in _rows(lab, "10.40.0.13")]  # fmt: skip
    assert got == [
        ("WS-0077", "none", [], None, 1),
        ("WS-0077", "possible", ["example\\alice"], "partial", 2),
    ]


def test_flags_are_judged_on_the_window_before_its_split_by_level(lab: dict[str, Any]) -> None:
    """A device's 09:00 hour names alice for part of it (possible) and its 10:00 hour no
    one: two rows, each with the flags of the 60 events from 09:10 to 10:05 together, as
    before the split. Alone, neither half is over 3 times the usual 15 or outside 08:00
    to 10:00 throughout."""
    a, h, ip = lab["admin"], lab["h"], "10.40.0.14"
    body = {"enabled": False, "work_days": [5], "work_start": "08:00", "work_end": "10:00"}
    assert a.put("/api/ai/watch", json=body, headers=h).status_code == 200
    login = userid_line("alice", ip, "09:00:00")
    logout = userid_line("alice", ip, "09:30:00").replace("USERID,login", "USERID,logout")
    _write(lab["app"], "paloalto_userid", [login, logout], "uid")
    usual = [_dns("09:00", ip, d, s) for d in range(2, 10) for s in range(15)]
    today = [_dns(t, ip, 10, s) for t in ("09:10", "09:50") for s in range(15)]
    _write(lab["app"], "dns_bind", usual + today + [_dns("10:05", ip, 10, s) for s in range(30)],
           "dns")  # fmt: skip
    rows = _rows(lab, ip)
    assert [(r["level"], r["activity"]) for r in rows] == [("none", 30), ("possible", 30)]
    judged = ("volume_outlier", "after_hours")
    assert [[f for f in r["flags"] if f in judged] for r in rows] == [list(judged)] * 2


@pytest.mark.parametrize("template", ["paloalto_traffic", "paloalto_threat", "fortinet_fortigate"])
def test_every_firewall_template_names_its_own_user_by_the_firewall(template: str) -> None:
    """Each template of `FIREWALL_USER` (S1); any other source's user is on its log line."""
    m = {"how": "row", "ip": "10.40.0.10", "count": None, "why": None, "source": "s", "first": None}
    assert _match("attributed", None, m, {"s": template})["how"] == "firewall"
    assert _match("attributed", None, m, {"s": "cef_generic"})["how"] == "log"


def test_other_kinds_take_their_person_from_their_own_record(lab: dict[str, Any]) -> None:
    (s,) = [r for r in _get(lab["admin"])["rows"] if r["kind"] == "session"]
    assert (s["level"], s["how"], s["at"], s["source"], s["lookup_ip"]) == (None,) * 5


# --- People and devices over every service of the window (ADR-0058 numbers row 9).
# The fields the answer had before `people` and `devices` were added.
ACTIVITY_FIELDS = {
    "start", "end", "days", "services", "approval", "rows", "cut", "hours", "labels", "points",
    "sources", "panels_cut", "sensitive", "possible_rows", "recalculating",
}  # fmt: skip


def test_people_in_all_services_equal_the_ai_watch_people_tile(lab: dict[str, Any]) -> None:
    lab["app"].state.ai_watch._clock = lambda: NOW  # AI Watch's summary reads its clock
    # 10.20.1.5 is alice's address at 08:00 in the lab's logon events; 10.99.0.7 is no one's.
    _write(lab["app"], "dns_bind", [_dns("08:20", "10.20.1.5")], "dns")
    act = _get(lab["admin"])
    assert set(act) == ACTIVITY_FIELDS | {"people", "devices", "total_rows"}
    assert (act["people"], act["devices"]) == (1, 1)
    s = lab["admin"].get("/api/ai/watch/summary", params={"days": 1}).json()
    assert datetime.fromisoformat(s["start"]) == datetime.fromisoformat(act["start"])
    card = next(c for c in s["cards"] if c["key"] == "people")
    # Every service in use is unreviewed, so the tile, which counts the services not yet
    # approved, counts them all.
    assert act["approval"]["unreviewed"]["services"] == len(act["services"]) == 1
    assert (card["value"], card["devices"]) == (act["people"], act["devices"])


def test_one_person_on_two_services_counts_once(lab: dict[str, Any]) -> None:
    claude = _dns("08:25", "10.20.1.5").replace("chatgpt.com", "claude.ai")
    _write(lab["app"], "dns_bind", [_dns("08:20", "10.20.1.5"), claude], "dns")
    a, h = lab["admin"], lab["h"]
    res = a.put("/api/ai/services/claude/status", json={"status": "approved"}, headers=h)
    assert res.status_code == 200, res.text
    act = _get(a)
    assert {x["service_id"]: x["people"] for x in act["services"]} == {"chatgpt": 1, "claude": 1}
    assert act["approval"]["approved"]["people"] == act["approval"]["unreviewed"]["people"] == 1
    # alice once over both services; 10.99.0.7 (chatgpt, no person) is the one device.
    assert (act["people"], act["devices"]) == (1, 1)


def test_first_seen_holds_over_a_long_range(lab: dict[str, Any]) -> None:
    """ADR-0058 decision row 3: a service in use since June is not First seen once its June
    days are removed, on AI usage over 30 days and in AI Watch's New in 24 hours alike."""
    app = lab["app"]
    _write(app, "dns_bind", [_dns("09:00").replace("Oct", "Jun")], "dns")
    rollup = app.state.ai_rollup
    rollup.run()
    shutil.rmtree(app.state.engine._lake / "source=dns" / "day=2026-06-10")  # retention
    assert rollup.run().removed == 1
    rows = [r for r in _get(lab["admin"], days=30)["rows"] if r["service_id"] == "chatgpt"]
    assert rows and all("first_seen" not in r["flags"] for r in rows)
    app.state.ai_watch._clock = lambda: NOW
    new = lab["admin"].get("/api/ai/watch/summary").json()["new"]
    assert "chatgpt" not in {n["id"] for n in new}
