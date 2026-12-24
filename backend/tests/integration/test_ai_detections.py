"""AI detections (ADR-0055, D287): rules 5 to 7 as AI Watch's hourly `detections` step.
Each rule has one fixture that fires (alice) and one that does not (bob, or a device with
no AI use); items are one per rule, person, and hour, masked without View people in AI
usage (D242); each rule's switch and settings live in Settings > AI watch, audited as
ai.watch_change. Synthetic data only."""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ai import detections
from app.ai.alert_codes import codes_on
from app.ai.watch_base import ON_BURST
from app.alerts.items import MAX_DETAIL
from app.ingest.records import DecodedLine
from app.ingest.writer import LakeWriter
from app.templates.loader import parse_template
from app.templates.runtime import TemplateNormalizer
from tests.integration.test_ai_activity import ROOT, _dns, _write
from tests.integration.test_m365_consents import _row
from tests.integration.test_schedules import NOW, make_lab

HOOK = "a failed tool call from the Windows plugin names the Claude account"
CALL, FAIL = "claude_hooks.pre_tool_use", "claude_hooks.post_tool_use_failure"
AT = NOW.replace(hour=11)  # sessions from 11:00 UTC; AI Watch checks at 12:30
CHECK = NOW + timedelta(minutes=30)
ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"
NIGHT = NOW.replace(day=11, hour=0, minute=40)  # the first check after midnight
PASTE = (
    "<30>Oct 10 {at}:00 ns1 named[800]: client {ip}#53 (paste.example): query: paste.example"
    " IN A +E(0)K (10.20.0.53)"
)
TEXT = ("subject", "ref_id", "title", "detail", "why", "entity", "changes")


def _h(event: str, session: str, minutes: float, who: str, **attr: Any) -> dict[str, Any]:
    a = {"event_name": event, "session_id": session, "claude_account_email": who, **attr}
    return _row(
        "claude_hooks", HOOK, "claude", time=(AT + timedelta(minutes=minutes)).isoformat(),
        event=event, attr=a, resource={"service_name": "claude-hooks", "host_name": "ws-0040"},
    )  # fmt: skip


def _tokens(session: str, minutes: int, kind: str, value: float, who: str) -> dict[str, Any]:
    return _row(
        "claude_code_otel", "cost metric data point", "claude",
        time=(AT + timedelta(minutes=minutes)).isoformat(), metric="claude_code.token.usage",
        unit="tokens", value=value, attr={"user_email": who, "session_id": session, "type": kind},
    )  # fmt: skip


MCP = {"tool_name": "mcp__wiki__search", "mcp_server_name": "wiki", "mcp_tool_name": "search"}


def _records() -> list[dict[str, Any]]:
    return [
        # Rule 5 fires: three failures within 5 minutes of an MCP call.
        _h(CALL, "s-mcp", 0, ALICE, **MCP),
        *(_h(FAIL, "s-mcp", m, ALICE, tool_name="Bash") for m in (1, 2, 3)),
        # It does not: the third failure comes 9 minutes after the call.
        _h(CALL, "s-calm", 0, BOB, **MCP),
        *(_h(FAIL, "s-calm", m, BOB, tool_name="Bash") for m in (1, 2, 9)),
        # Rule 6 fires: 2,100,000 input and output tokens; cache tokens are not counted.
        _tokens("s-big", 0, "input", 1_500_000, ALICE),
        _tokens("s-big", 10, "output", 600_000, ALICE),
        _tokens("s-big", 10, "cacheRead", 5_000_000, ALICE),
        # It does not: 1,000,000 without cache, though 10 million with it.
        _tokens("s-small", 0, "input", 900_000, BOB),
        _tokens("s-small", 5, "output", 100_000, BOB),
        _tokens("s-small", 5, "cacheRead", 9_000_000, BOB),
    ]


@pytest.fixture
def lab(tmp_path: Path, pin_now: Callable[[datetime], None]) -> Any:
    pin_now(CHECK)
    out = make_lab(tmp_path)
    app, a, h = out["app"], out["admin"], out["h"]
    (tmp_path / "logs" / "dns").mkdir()
    body = {"source_id": "dns", "format": "syslog", "path": str(tmp_path / "logs" / "dns"),
            "template_id": "dns_bind"}  # fmt: skip
    assert a.post("/api/sources", json=body, headers=h).status_code == 201
    LakeWriter(app.state.engine._lake).write(_records())
    # Rule 7: 10.20.1.5 is alice's address in the lab's logon events; she used ChatGPT and
    # looked up the paste site. 10.99.0.9 looked it up too, with no AI use that day.
    paste = PASTE
    _write(app, "dns_bind", [_dns("08:20", "10.20.1.5"),
                             paste.format(at="08:40", ip="10.20.1.5"),
                             paste.format(at="09:10", ip="10.99.0.9")], "dns")  # fmt: skip
    body = {"enabled": True, "detections": {**_defaults(a), "paste_domains": ["paste.example"]}}
    assert a.put("/api/ai/watch", json=body, headers=h).status_code == 200
    app.state.ai_watch._clock = lambda: CHECK
    return out


def _defaults(client: Any) -> dict[str, Any]:
    out: dict[str, Any] = client.get("/api/ai/watch").json()["detections"]
    return out


def _check(app: Any, now: datetime = CHECK) -> dict[tuple[str, str], dict[str, Any]]:
    """Run the detections step at `now`; the open detection items by rule and person."""
    watch = app.state.ai_watch
    watch._detected_at = None
    watch._detections(watch.settings(), now)
    with app.state.meta.connect() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM alert_items WHERE kind = 'ai_watch'")]
    found = {}
    for r in rows:
        if r["rule"] in detections.RULES:
            people = json.loads(r["people"] or "[]") or json.loads(r["devices"] or "[]")
            found[(r["rule"], people[0])] = r
    return found


def test_each_rule_fires_on_its_fixture_and_not_on_the_other(lab: dict[str, Any]) -> None:
    found = _check(lab["app"])
    assert set(found) == {
        ("mcp_failures", ALICE), ("session_tokens", ALICE), ("paste_site", "alice"),
    }  # fmt: skip
    mcp = found[("mcp_failures", ALICE)]
    assert mcp["severity"] == "medium" and mcp["count"] == 3
    assert "failed or interrupted" in mcp["why"] and "MCP server wiki" in mcp["why"]
    tokens = found[("session_tokens", ALICE)]
    assert tokens["count"] == 2_100_000 and "without cache" in tokens["why"]
    # The session's span, so its Logs drill opens the whole session.
    assert tokens["range_start"].startswith("2026-10-10T11:00")
    assert tokens["range_end"].startswith("2026-10-10T11:10")
    paste = found[("paste_site", "alice")]
    assert "paste.example" in paste["why"] and paste["sources"] == '["dns"]'
    assert paste["range_start"].startswith("2026-10-10T08:40")


def test_one_item_per_rule_person_and_hour(lab: dict[str, Any]) -> None:
    """A later check reads the same sessions again (whole), and raises nothing new."""
    first = _check(lab["app"])
    LakeWriter(lab["app"].state.engine._lake).write([_h(FAIL, "s-mcp", 4, ALICE)])
    again = _check(lab["app"])
    assert {k: v["item_id"] for k, v in again.items()} == {
        k: v["item_id"] for k, v in first.items()
    }
    # Read again whole, the hour's item is brought up to date: four failures now.
    mcp = again[("mcp_failures", ALICE)]
    assert mcp["count"] == 4 and mcp["why"].startswith("4 tool calls")


def test_a_session_crossing_checks_is_judged_whole(lab: dict[str, Any]) -> None:
    """Bob's session reaches 2,000,000 only with records that arrive after a check."""
    assert ("session_tokens", BOB) not in _check(lab["app"])
    LakeWriter(lab["app"].state.engine._lake).write(
        [_tokens("s-small", 20, "output", 1_500_000, BOB)]
    )
    assert ("session_tokens", BOB) in _check(lab["app"])


def test_a_burst_item_gets_the_mcp_server_instead_of_a_second_item(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    watch, items = lab["app"].state.ai_watch, lab["app"].state.alert_items
    monkeypatch.setattr(watch, "_blocked_burst", 3)
    # The burst check of 11:30 reads 10:30 to 11:30, so it raises alice's item then.
    monkeypatch.setattr(items, "_clock", lambda: AT + timedelta(minutes=30))
    watch._account_and_blocked(AT + timedelta(minutes=30))
    monkeypatch.setattr(items, "_clock", lambda: CHECK)
    found = _check(lab["app"])
    assert ("mcp_failures", ALICE) not in found
    with lab["app"].state.meta.connect() as con:
        rows = con.execute("SELECT * FROM alert_items WHERE rule = 'blocked_calls'").fetchall()
    burst = {json.loads(r["people"])[0]: r["detail"] for r in rows}
    assert burst[ALICE] == "After a call to MCP server wiki."
    assert burst[BOB] == ""  # bob's failures came too late after his MCP call
    # The burst keeps growing in later hours, and alice's session is read again: the hit it
    # carries is never raised as a second item.
    with lab["app"].state.meta.connect() as con:
        con.execute(
            "UPDATE alert_items SET created_at = ?, last_seen = ? WHERE rule = 'blocked_calls'",
            ((CHECK + timedelta(hours=2)).isoformat(),) * 2,
        )
    LakeWriter(lab["app"].state.engine._lake).write([_h(FAIL, "s-mcp", 4, ALICE)])
    assert ("mcp_failures", ALICE) not in _check(lab["app"], CHECK + timedelta(hours=3))


AGENT_AND_PASTE = (detections.MCP_FAILURES, detections.SESSION_TOKENS, detections.PASTE_SITE)


@pytest.mark.parametrize("off", AGENT_AND_PASTE)
def test_a_rule_turned_off_raises_nothing_and_the_others_still_fire(
    lab: dict[str, Any], off: str
) -> None:
    a, h = lab["admin"], lab["h"]
    body = {"enabled": True, "detections": {**_defaults(a), off: False}}
    assert a.put("/api/ai/watch", json=body, headers=h).status_code == 200
    assert {rule for rule, _ in _check(lab["app"])} == set(AGENT_AND_PASTE) - {off}


def _drill_rows(lab: dict[str, Any], who: str) -> list[list[Any]]:
    """The rows a paste-site item's Show events opens, over its own range."""
    items = lab["admin"].get("/api/alerts").json()["items"]
    (item,) = [i for i in items if i["rule"] == "paste_site" and who in i["title"]]
    sql = item["drill"].replace("{from}", item["range_start"]).replace("{to}", NIGHT.isoformat())
    res = lab["admin"].post("/api/query", json={"sql": sql}, headers=lab["h"])
    assert res.status_code == 200, res.text
    rows: list[list[Any]] = res.json()["rows"]
    return rows


def test_a_paste_site_drill_opens_the_contacts_themselves(lab: dict[str, Any]) -> None:
    """DNS rows name an address, not the person it was matched to: the drill reads the
    paste-site records from the addresses the rule matched, so alice's lookup is there."""
    _check(lab["app"])
    rows = _drill_rows(lab, "alice")
    assert len(rows) == 1 and rows[0][4] == "10.20.1.5"


def test_the_drill_reads_the_sites_the_item_matched(lab: dict[str, Any]) -> None:
    """The item keeps the paste sites it matched: a later change to the list does not
    empty its Show events."""
    _check(lab["app"])
    body = {"enabled": True, "detections": {**_defaults(lab["admin"]), "paste_domains": []}}
    assert lab["admin"].put("/api/ai/watch", json=body, headers=lab["h"]).status_code == 200
    assert [r[4] for r in _drill_rows(lab, "alice")] == ["10.20.1.5"]


def test_an_address_the_drill_cannot_read_never_fails_the_list(lab: dict[str, Any]) -> None:
    """A scoped IPv6 address (`fe80::1%12`) is never written into a drill, and the list
    of alerts still answers."""
    who = "fe80::1%12"
    lab["app"].state.alert_items.raise_item(
        "ai_watch", f"paste_site:{who}", f"Contact with a paste site: {who}",
        ref_id=f"paste_site:{who}:2026-10-10T08", why="1 lookup or connection to paste.example",
        devices=[who], hosts=["paste.example"], group=(f"paste_site:{who}:h", "paste_site"),
    )  # fmt: skip
    res = lab["admin"].get("/api/alerts")
    assert res.status_code == 200, res.text
    (item,) = [i for i in res.json()["items"] if i["rule"] == "paste_site"]
    assert item["drill"] is None


def test_every_new_key_is_judged_however_many(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 7 pages through the people and devices with new records in a fixed order, so
    none is dropped when there are more than one page holds."""
    others = [_dns("08:30", f"10.99.1.{n}") for n in range(1, 7)]  # AI use, no paste site
    _write(lab["app"], "dns_bind", others, "dns")
    monkeypatch.setattr(detections, "MAX_KEYS", 1)
    assert ("paste_site", "alice") in _check(lab["app"])


def test_contacts_before_midnight_are_judged_after_it(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    """A check at 00:40 judges yesterday too: a contact at 23:50, after the last check
    before midnight, from a device that used ChatGPT that day."""
    pin_now(NIGHT)
    late = PASTE.format(at="23:50", ip="10.99.0.7")
    # Received at 00:20, after the last check before midnight.
    spec = parse_template((ROOT / "templates" / "starter" / "dns_bind.yaml").read_text())
    norm = TemplateNormalizer(spec, "dns", clock=lambda: NIGHT - timedelta(minutes=20))
    rows = [norm.normalize(DecodedLine(text=x, bytes_invalid=False, truncated=False))
            for x in (_dns("23:45", "10.99.0.7"), late)]  # fmt: skip
    LakeWriter(lab["app"].state.engine._lake).write([{**r, "source_id": "dns"} for r in rows])
    found = _check(lab["app"], NIGHT)
    item = found[("paste_site", "10.99.0.7")]
    assert item["range_start"].startswith("2026-10-10T23:50")
    assert [r[4] for r in _drill_rows(lab, "10.99.0.7")] == ["10.99.0.7"]  # an address device
    again = _check(lab["app"], NIGHT + timedelta(hours=1))
    assert again[("paste_site", "10.99.0.7")]["item_id"] == item["item_id"]


def test_a_long_session_raises_its_tokens_once(lab: dict[str, Any]) -> None:
    """A session that keeps going past 24 hours is read from its start and raised once,
    though each later check would see it cross again in a sliding 24-hour window."""
    lake = lab["app"].state.engine._lake
    start = -29 * 60  # 2026-10-09 06:00, 200,000 tokens an hour until 12:00 the next day
    LakeWriter(lake).write(
        [_tokens("s-long", start + 60 * i, "input", 200_000, CAROL) for i in range(31)]
    )
    item = _check(lab["app"])[("session_tokens", CAROL)]
    assert item["range_start"].startswith("2026-10-09T06:00")
    LakeWriter(lake).write([_tokens("s-long", 120, "input", 200_000, CAROL)])
    _check(lab["app"], CHECK + timedelta(hours=1))
    with lab["app"].state.meta.connect() as con:
        n = con.execute(
            "SELECT count(*) FROM alert_items WHERE rule = 'session_tokens' AND people LIKE ?",
            (f"%{CAROL}%",),
        ).fetchone()[0]
    assert n == 1


def test_settings_round_trip_and_are_audited(lab: dict[str, Any]) -> None:
    a, h = lab["admin"], lab["h"]
    assert detections.Settings().paste_domains == detections.PASTE_SITES
    before = _defaults(a)
    assert before["failures"] == 3 and before["minutes"] == 5 and before["tokens"] == 2_000_000
    change = {**before, "tokens": 5_000_000, "paste_domains": ["Paste.Example.", "bin.example"]}
    res = a.put("/api/ai/watch", json={"enabled": False, "detections": change}, headers=h)
    assert res.status_code == 200, res.text
    got = res.json()["detections"]
    assert got["tokens"] == 5_000_000 and got["paste_domains"] == ["bin.example", "paste.example"]
    # Left out, the saved settings stay.
    assert a.put("/api/ai/watch", json={"enabled": False}, headers=h).json()["detections"] == got
    with lab["app"].state.meta.connect() as con:
        row = con.execute(
            "SELECT detail FROM audit_log WHERE action = 'ai.watch_change' ORDER BY rowid DESC"
            " LIMIT 1 OFFSET 1"
        ).fetchone()
    detail = json.loads(row["detail"])
    assert detail["from"]["detections"]["tokens"] == 2_000_000
    assert detail["to"]["detections"]["tokens"] == 5_000_000
    for bad in ({"paste_domains": ["not a domain"]}, {"failures": 0}, {"minutes": 61}):
        res = a.put("/api/ai/watch", json={"enabled": False, "detections": {**got, **bad}},
                    headers=h)  # fmt: skip
        assert res.status_code == 400, res.text
    assert (
        lab["ana"].put("/api/ai/watch", json={"enabled": False}, headers=lab["h"]).status_code
        == 403
    )


def test_no_names_without_view_people(lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _check(lab["app"])
    meta = lab["app"].state.meta
    with meta.connect() as con:
        stored = [dict(r) for r in con.execute("SELECT * FROM alert_items")]
    # Stored without names (D242): every key and line holds a reference.
    assert codes_on(meta)
    for r in stored:
        assert "alice" not in " ".join(str(r[k]) for k in TEXT), r
    named = lab["admin"].get("/api/alerts").json()["items"]
    assert any("alice" in i["title"] for i in named if i["rule"] in detections.RULES)
    monkeypatch.setattr("app.api.alert_items.can_view_people", lambda user: False)
    body = lab["admin"].get("/api/alerts").json()
    mine = [i for i in body["items"] if i["rule"] in detections.RULES]
    assert len(mine) == 3 and "alice" not in json.dumps(mine)


def test_nothing_runs_while_ai_watch_is_off(lab: dict[str, Any]) -> None:
    """The detections are part of AI Watch: its switch off, no rule runs (UI gate of 716)."""
    a, h = lab["admin"], lab["h"]
    assert a.put("/api/ai/watch", json={"enabled": False}, headers=h).status_code == 200
    assert _check(lab["app"]) == {}


def test_session_chips_only_on_the_session_that_fired(lab: dict[str, Any]) -> None:
    """Rules 5 and 6 name their sessions (ADR-0055 row 4): of alice's sessions in that
    hour, only the one that fired gets the chip, and her Activity by hour row for the same
    service and hour gets none."""
    app = lab["app"]
    # The tokens session's hook records, a second session of hers with nothing, and her
    # DNS row for Claude Code's API in the same hour.
    spec = parse_template((ROOT / "templates" / "starter" / "dns_bind.yaml").read_text())
    line = _dns("11:20", "10.20.1.5").replace("chatgpt.com", "api.anthropic.com")
    dns = TemplateNormalizer(spec, "dns", clock=lambda: NOW).normalize(
        DecodedLine(text=line, bytes_invalid=False, truncated=False)
    )
    LakeWriter(app.state.engine._lake).write([
        {**dns, "source_id": "dns", "actor_user_name": ALICE},
        _h(CALL, "s-big", 1, ALICE, tool_name="Read"), _h(CALL, "s-other", 2, ALICE, tool_name="Read"),
    ])  # fmt: skip
    _check(app)
    app.state.page_cache.clear()
    rows = lab["admin"].get("/api/ai/activity", params={"days": 1}).json()["rows"]
    chips = {r["session_id"]: r["chips"] for r in rows if r["kind"] == "session"}
    assert "mcp_failures" in chips["s-mcp"] and "session_tokens" in chips["s-big"]
    assert not {"mcp_failures", "session_tokens"} & set(chips["s-other"] + chips["s-calm"])
    assert any(
        r["kind"] == "hourly" and r["person"] == ALICE and r["service_id"] == "anthropic_api"
        for r in rows
    )
    assert all(
        not {"mcp_failures", "session_tokens"} & set(r["chips"])
        for r in rows
        if r["kind"] == "hourly"
    )


def test_a_full_burst_item_leaves_the_mcp_failure_its_own_alert(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The burst item's detail has no room for the sentence: nothing is cut into it, the
    hit is not recorded as carried, and the MCP failure alert is raised as its own item."""
    watch, items = lab["app"].state.ai_watch, lab["app"].state.alert_items
    monkeypatch.setattr(watch, "_blocked_burst", 3)
    monkeypatch.setattr(items, "_clock", lambda: AT + timedelta(minutes=30))
    watch._account_and_blocked(AT + timedelta(minutes=30))
    full = "x" * MAX_DETAIL
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE alert_items SET detail = ? WHERE rule = 'blocked_calls'", (full,))
    monkeypatch.setattr(items, "_clock", lambda: CHECK)
    found = _check(lab["app"])
    assert "MCP server wiki" in found[("mcp_failures", ALICE)]["why"]
    with lab["app"].state.meta.connect() as con:
        details = con.execute("SELECT detail FROM alert_items WHERE rule = 'blocked_calls'")
        assert {r["detail"] for r in details} == {full}
        carried = "SELECT count(*) FROM ai_agent_items WHERE item_kind = ?"
        assert con.execute(carried, (ON_BURST,)).fetchone()[0] == 0
