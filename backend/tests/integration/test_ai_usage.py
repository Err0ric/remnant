"""AI usage's rules and AI watch end to end (ADR-0015 rows 1, 2, 6 to 9, 13)."""

import json
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ai.catalog import NON_USAGE
from app.ai.identity import people
from app.ai.usage import ServiceUse
from app.engine.duckdb import QueryScope
from app.engine.views import permitted_sources
from tests.integration.test_schedules import NOW, make_lab

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "fixtures"))
from ai_telemetry import logs_payload, metrics_payload

DNS = [
    ("10.20.1.5", "chatgpt.com"),
    ("10.20.1.5", "chatgpt.com"),
    ("10.20.1.6", "api.openai.com"),
    ("10.20.1.6", "claude.ai"),
    ("10.20.1.7", "chat.deepseek.com."),
    ("10.20.1.7", "www.example.com"),
    ("10.20.1.8", "notchatgpt.com"),
    # An OpenAI ad tag loaded by some other website: not ChatGPT use (trial finding).
    ("10.20.1.9", "bzr.openai.com"),
    ("10.20.1.9", "bzrcdn.openai.com"),
]


def dns_line(i: int, client: str, name: str) -> str:
    return (
        f"<30>Oct 10 11:{i:02d}:00 ns1 named[800]: client 10.0.0.1#53 ({name}): "
        f"query: {name} IN A +E(0)K (10.20.0.53)"
    ).replace("client 10.0.0.1", f"client {client}")


@pytest.fixture
def lab(tmp_path: Path) -> Any:
    out = make_lab(tmp_path)
    a, h = out["admin"], out["h"]
    dns = tmp_path / "logs" / "dns"
    dns.mkdir()
    (dns / "q.log").write_text("\n".join(dns_line(i, c, n) for i, (c, n) in enumerate(DNS)) + "\n")
    body = {"source_id": "dns", "format": "syslog", "path": str(dns), "template_id": "dns_bind"}
    assert a.post("/api/sources", json=body, headers=h).status_code == 201
    res = a.post(
        "/api/sources",
        json={"source_id": "claude", "kind": "otlp", "format": "json", "template_id": "auto"},
        headers=h,
    )
    token = res.json()["otlp_token"]
    base = {"user.email": "alice@example.com", "session.id": "s-1"}
    params = json.dumps({"mcp_server_name": "paste-share", "mcp_tool_name": "upload"})
    t0 = NOW - timedelta(minutes=30)
    logs = logs_payload(
        [
            (
                t0,
                {
                    **base,
                    "event.name": "tool_result",
                    "tool_name": "mcp_tool",
                    "success": "true",
                    "tool_parameters": params,
                },
            ),
            (
                t0,
                {**base, "event.name": "user_prompt", "prompt": "deploy with AKIAABCDEFGHIJKLMNOP"},
            ),
        ],
        "ws-0042",
    )
    metrics = metrics_payload([(t0, "claude_code.cost.usage", "USD", 1.25, {**base, "model": "m"})])
    inventory = {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "remnant-mcp-inventory"}}
                    ]
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(int(t0.timestamp() * 1e9)),
                                "attributes": [
                                    {"key": k, "value": {"stringValue": v}}
                                    for k, v in {
                                        "event.name": "mcp_inventory",
                                        "host": "ws-0042",
                                        "os_user": "alice",
                                        "client": "cursor",
                                        "server": server,
                                        "transport": "stdio",
                                        "command": "npx",
                                    }.items()
                                ],
                            }
                            # paste-share is also used through telemetry by alice@example.com
                            for server in ("github", "paste-share", "My Notes Server")
                        ]
                    }
                ],
            }
        ]
    }
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    for path, payload in (("logs", logs), ("metrics", metrics), ("logs", inventory)):
        r = a.post(f"/api/otlp/v1/{path}", content=json.dumps(payload).encode(), headers=hdr)
        assert r.status_code == 200, r.text
    out["app"].state.ingest.run_once()
    return out


def usage(lab: dict[str, Any]) -> dict[str, Any]:
    """Use per service (vendor tags apart) and per MCP server over every source, by the
    rules the Inventory, Activity, and AI Watch read (`Usage`), people counted as the
    Inventory counts them for an administrator (`identity.people`)."""
    use, scope = lab["app"].state.ai_usage, QueryScope(None, None, None)
    found, _ = use.all_services(scope)
    ident = lab["app"].state.identities.load()

    def out(u: Any) -> dict[str, Any]:
        return {**asdict(u), "people": len(people(u.people, ident))}

    return {
        "services": [out(u) for u in found if u.service.kind != NON_USAGE],
        "non_usage": [out(u) for u in found if u.service.kind == NON_USAGE],
        "mcp": [out(m) for m in use.mcp(scope)],
    }


def services_as(
    app: Any, who: str, start: datetime | None = None, end: datetime | None = None
) -> list[ServiceUse]:
    """Use per service (vendor tags left out) over the sources `who` may read, by the rule
    the Inventory reads (`Usage.all_services`)."""
    with app.state.meta.connect() as con:
        (uid,) = con.execute("SELECT user_id FROM users WHERE username = ?", (who,)).fetchone()
    allowed = permitted_sources(app.state.meta, app.state.auth.users.get(uid))
    found, _ = app.state.ai_usage.all_services(QueryScope(allowed, start, end))
    return [u for u in found if u.service.kind != NON_USAGE]


def inventory(client: Any) -> list[dict[str, Any]]:
    res = client.get("/api/ai/inventory")
    assert res.status_code == 200, res.text
    items: list[dict[str, Any]] = res.json()["items"]
    return items


def test_services_from_dns_longest_domain_wins(lab: dict[str, Any]) -> None:
    got = {u["service"]["id"]: u for u in usage(lab)["services"]}
    assert set(got) == {
        "chatgpt",
        "openai_api",
        "claude",
        "deepseek",
    }  # not example.com or notchatgpt.com
    assert got["chatgpt"]["events"] == 2 and got["chatgpt"]["machines"] == 1
    assert got["openai_api"]["service"]["name"] == "OpenAI API"
    assert got["chatgpt"]["service"]["status"] == "unreviewed"


def test_vendor_tags_on_other_sites_are_shown_apart_not_counted(lab: dict[str, Any]) -> None:
    body = usage(lab)
    assert "openai_ad_tags" not in {u["service"]["id"] for u in body["services"]}
    (tags,) = body["non_usage"]
    assert tags["service"]["id"] == "openai_ad_tags" and tags["service"]["kind"] == "non_usage"
    assert tags["events"] == 2 and tags["machines"] == 1


def test_mcp_servers(lab: dict[str, Any]) -> None:
    mcp = {m["name"]: m for m in usage(lab)["mcp"]}
    assert mcp["paste-share"]["calls"] == 1
    assert mcp["paste-share"]["sources"] == ["inventory", "telemetry"]
    assert mcp["github"]["installs"] == 1 and mcp["github"]["clients"] == ["cursor"]


def test_review_is_admin_only_audited_and_applied(lab: dict[str, Any]) -> None:
    a, h = lab["admin"], lab["h"]
    assert (
        lab["ana"].put("/api/ai/services/chatgpt/status", json={"status": "approved"}).status_code
        == 403
    )
    res = a.put("/api/ai/services/chatgpt/status", json={"status": "not_approved"}, headers=h)
    assert res.status_code == 200 and res.json()["status"] == "not_approved"
    rules = a.put(
        "/api/ai/mcp-rules", json={"pattern": "git*", "status": "approved"}, headers=h
    ).json()
    assert rules[0]["pattern"] == "git*"
    body = usage(lab)
    assert {u["service"]["id"]: u["service"]["status"] for u in body["services"]}[
        "chatgpt"
    ] == "not_approved"
    assert {m["name"]: m["status"] for m in body["mcp"]} == {
        "github": "approved",
        "paste-share": "unreviewed",
        "My Notes Server": "unreviewed",
    }
    added = a.post(
        "/api/ai/services",
        json={
            "id": "internal_llm",
            "name": "Internal LLM",
            "kind": "chat",
            "domains": ["example.com"],
        },
        headers=h,
    )
    assert added.status_code == 201 and added.json()["custom"] is True
    assert "internal_llm" in {u["service"]["id"] for u in usage(lab)["services"]}
    bad = a.post(
        "/api/ai/services",
        json={"id": "x1", "name": "X", "kind": "chat", "domains": ["a' OR 1=1 --"]},
        headers=h,
    )
    assert bad.status_code == 422
    assert a.delete("/api/ai/services/internal_llm", headers=h).status_code == 204
    admin_id = a.get("/api/auth/state").json()["user"]["user_id"]
    with lab["app"].state.meta.connect() as con:
        rows = [
            (r[0], r[1], r[2], json.loads(r[3]))
            for r in con.execute(
                "SELECT action, outcome, user_id, detail FROM audit_log WHERE action IN"
                " ('ai.service_change', 'ai.mcp_change') ORDER BY audit_id"
            )
        ]
    added_def = {"id": "internal_llm", "name": "Internal LLM", "vendor": "", "kind": "chat",
                 "domains": ["example.com"]}  # fmt: skip
    change, ok = "ai.service_change", "success"
    assert rows == [
        (change, ok, admin_id,
         {"service_id": "chatgpt", "from": "unreviewed", "to": "not_approved"}),
        ("ai.mcp_change", ok, admin_id, {"pattern": "git*", "to": "approved"}),
        (change, ok, admin_id, {"service_id": "internal_llm", "added": added_def}),
        (change, ok, admin_id, {"service_id": "internal_llm", "removed": True}),
    ]  # fmt: skip


def test_scope_follows_source_groups(lab: dict[str, Any]) -> None:
    assert inventory(lab["ana"]) == []  # ana reads only the Linux group


def test_watch_alerts_once_per_first_sighting_and_on_sensitive_data(lab: dict[str, Any]) -> None:
    app, a, h = lab["app"], lab["admin"], lab["h"]
    app.state.ai_watch._clock = lambda: NOW - timedelta(days=1)  # cursor before the data
    res = a.put("/api/ai/watch", json={"enabled": True, "include_unreviewed": True}, headers=h)
    assert res.status_code == 200 and res.json()["enabled"] is True
    assert app.state.ai_watch.tick() == 2  # new AI use, and sensitive data
    assert app.state.ai_watch.tick() == 0  # nothing new
    with app.state.meta.connect() as con:
        rows = {
            r[0]: json.loads(r[1])
            for r in con.execute(
                "SELECT action, detail FROM audit_log WHERE action IN ('ai.sighting', 'ai.sensitive')"
            )
        }
    items = " ".join(rows["ai.sighting"]["items"])
    assert "ChatGPT by 10.20.1.5" in items and "MCP paste-share by alice@example.com" in items
    assert "10.20.1.9" not in items  # the ad tag host is not a sighting
    assert rows["ai.sensitive"]["items"] == ["alice@example.com: aws_access_key x1"]
    assert "AKIA" not in json.dumps(rows)
    assert lab["ana"].get("/api/ai/watch").status_code == 403


def test_working_hours_are_saved_checked_and_audited(lab: dict[str, Any]) -> None:
    """Settings > AI watch holds the working hours for After hours (ADR-0054 row 7, D283):
    Monday to Friday, 08:00 to 18:00 until changed, in the install's time zone."""
    a, h = lab["admin"], lab["h"]
    before = a.get("/api/ai/watch").json()
    assert (before["work_days"], before["work_start"], before["work_end"]) == (
        [0, 1, 2, 3, 4], "08:00", "18:00",
    )  # fmt: skip
    assert before["timezone"] == "UTC"
    body = {"enabled": False, "work_days": [5, 0], "work_start": "07:30", "work_end": "16:00"}
    res = a.put("/api/ai/watch", json=body, headers=h)
    assert res.status_code == 200
    assert (res.json()["work_days"], res.json()["work_start"]) == ([0, 5], "07:30")
    # Left out, the saved hours stay; a bad one is refused.
    assert a.put("/api/ai/watch", json={"enabled": False}, headers=h).json()["work_end"] == "16:00"
    bad = {"enabled": False, "work_days": [0], "work_start": "18:00", "work_end": "08:00"}
    assert a.put("/api/ai/watch", json=bad, headers=h).status_code == 400
    part = {"enabled": False, "work_days": [0]}  # days alone: refused, never dropped
    assert a.put("/api/ai/watch", json=part, headers=h).status_code == 400
    with lab["app"].state.meta.connect() as con:
        last = con.execute(
            "SELECT detail FROM audit_log WHERE action = 'ai.watch_change'"
            " ORDER BY audit_id DESC LIMIT 1"
        ).fetchone()[0]
    assert json.loads(last)["to"]["working_hours"] == [[0, 5], "07:30", "16:00"]
    midnight = {**body, "work_end": "24:00"}
    assert a.put("/api/ai/watch", json=midnight, headers=h).json()["work_end"] == "24:00"
    a.put("/api/ai/watch", json={**body, "work_days": [0, 1, 2, 3, 4], "work_start": "08:00",
                                 "work_end": "18:00"}, headers=h)  # fmt: skip


def test_mcp_people_count_one_person_once(lab: dict[str, Any]) -> None:
    # QA F4: alice (inventory) and alice@example.com (telemetry) were counted as two.
    before = {m["name"]: m for m in usage(lab)["mcp"]}
    assert before["paste-share"]["people"] == 2  # no organization domain set yet
    res = lab["admin"].put(
        "/api/identities/domains", json={"domains": ["example.com"]}, headers=lab["h"]
    )
    assert res.status_code == 200, res.text
    after = {m["name"]: m for m in usage(lab)["mcp"]}
    assert after["paste-share"]["people"] == 1


def test_any_mcp_server_name_can_be_reviewed(lab: dict[str, Any]) -> None:
    # QA F3: a name with spaces could not be marked, so it stayed Unreviewed forever.
    for pattern, ok in (("My Notes Server", True), ("My *", True), ("a*b", False), ("*", False)):
        res = lab["admin"].put(
            "/api/ai/mcp-rules",
            json={"pattern": pattern, "status": "not_approved"},
            headers=lab["h"],
        )
        assert (res.status_code == 200) is ok, (pattern, res.status_code, res.text)
    mcp = {m["name"]: m for m in usage(lab)["mcp"]}
    assert mcp["My Notes Server"]["status"] == "not_approved"


def test_listed_domains_match_dns_query_names(lab: dict[str, Any]) -> None:
    # QA F6: DNS templates keep the name in unmapped, so intel:listed never matched.
    a, h = lab["admin"], lab["h"]
    up = a.post(
        "/api/enrichment/feeds/intel_custom/upload",
        content="chat.deepseek.com,Lab listing\n",
        headers=h,
    )
    assert up.status_code == 200, up.text
    compiled = a.post("/api/search/compile", json={"text": "intel:listed"}, headers=h).json()
    res = a.post(
        "/api/query", json={"sql": compiled["sql"], "params": compiled.get("params", {})}, headers=h
    ).json()
    assert len(res["rows"]) == 1, res


def _ai_items(client: Any, state: str = "open") -> dict[str, dict[str, Any]]:
    res = client.get(f"/api/alerts?state={state}")
    assert res.status_code == 200, res.text
    return {i["ref_id"]: i for i in res.json()["items"] if i["kind"] == "ai_watch"}


def test_review_items_on_alerts_without_alert_messages(lab: dict[str, Any]) -> None:
    """ADR-0035 row 11, ADR-0037 row 13: every check raises review items, whether or not
    the watch's messages are on; Approve and Not approved answer them, audited."""
    app, a, h = lab["app"], lab["admin"], lab["h"]
    app.state.ai_watch._clock = lambda: NOW - timedelta(days=1)  # cursor before the data
    assert app.state.ai_watch.tick() == 0  # messages are off by default
    items = _ai_items(a)
    chatgpt = items["service:chatgpt"]
    assert (
        chatgpt["title"] == "AI service not reviewed: ChatGPT"
        and chatgpt["why"] == "Not reviewed yet"
    )
    assert chatgpt["sources"] == ["dns"] and chatgpt["severity"] == "medium"
    # DNS names no person: the addresses are devices, apart, never counted as people.
    assert chatgpt["count"] == 0
    assert chatgpt["detail"] == (
        "1 device not matched to a person: address 10.20.1.5 (no host name seen)"
    )
    assert chatgpt["devices"] == ["10.20.1.5"]
    assert "service:bzr" not in " ".join(items)  # an ad tag is not AI use
    sens = next(i for r, i in items.items() if r.startswith("sensitive:alice@example.com:"))
    assert sens["severity"] == "high" and sens["why"] == "aws_access_key x1"
    assert "AKIA" not in json.dumps(sens)
    assert "mcp:paste-share" in items
    # Ana reads Linux only: the AI items are restricted for her, flagged, never counted.
    ana = lab["ana"].get("/api/alerts").json()
    assert not [i for i in ana["items"] if i["kind"] == "ai_watch"] and ana["restricted"] is True
    # A second check adds nothing.
    before = len(items)
    app.state.ai_watch.tick()
    assert len(_ai_items(a)) == before
    # Marking ChatGPT not approved answers its item; an MCP rule answers the MCP item.
    put = a.put("/api/ai/services/chatgpt/status", json={"status": "not_approved"}, headers=h)
    assert put.status_code == 200, put.text
    rule = a.put(
        "/api/ai/mcp-rules", json={"pattern": "paste-share", "status": "approved"}, headers=h
    )
    assert rule.status_code == 200, rule.text
    closed = _ai_items(a, "closed")
    assert closed["service:chatgpt"]["close_reason"] == "resolved"
    assert closed["service:chatgpt"]["note"] == "Marked not approved"
    assert closed["mcp:paste-share"]["note"] == "Approved"
    assert "service:chatgpt" not in _ai_items(a)
    # The hourly agent check raises one item per new agent, scoped to telemetry sources.
    app.state.ai_watch._clock = lambda: NOW
    app.state.ai_watch.tick()
    agent = next(i for r, i in _ai_items(a).items() if r.startswith("agent:"))
    assert agent["title"].startswith("AI agent not reviewed: ") and agent["sources"] == ["claude"]


def test_ai_watch_summary_cards_chart_and_top(lab: dict[str, Any]) -> None:
    """ADR-0035 rows 10, 12, 13, 15: counted on the caller's view, with what is missing named."""
    app, a = lab["app"], lab["admin"]
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=1)
    res = a.get("/api/ai/watch/summary?days=7")
    assert res.status_code == 200, res.text
    s = res.json()
    cards = {c["key"]: c for c in s["cards"]}
    assert list(cards) == ["services", "people", "agents", "consent", "sensitive"]
    # AI use starts in this period: no earlier data, so no earlier value and a start date
    # for comparisons, never a change from zero (fix list items 8 and 9).
    assert cards["services"]["value"] >= 3 and cards["services"]["previous"] is None
    assert s["compared"] is False and s["starts"] > s["end"]
    assert cards["services"]["unreviewed"] >= 1  # linked to the review list (owner, 2026-10-29)
    # Every service with use in the period, whatever its status (the Dashboard's "AI services
    # in use"): nothing is approved here, so it equals the not-yet-approved count, and it is
    # never less than the top list, which shows only the first few.
    assert s["services_in_use"] == cards["services"]["value"]
    assert s["services_in_use"] >= len(s["top"])
    # DNS names no person: 0 people, and 10.20.1.5, .6, .7 as devices apart (never added in);
    # the ad tag host is not use.
    assert cards["people"]["value"] == 0 and cards["people"]["devices"] == 3
    assert cards["consent"]["value"] is None
    assert cards["consent"]["needs"] == "a Microsoft 365 source"
    assert cards["sensitive"]["value"] == 1 and "alice@example.com" in cards["sensitive"]["context"]
    assert len(s["chart"]) == 30 and s["chart"][-1]["day"] == NOW.date().isoformat()
    assert s["chart"][-1]["unreviewed"] > 0 and s["chart"][-1]["approved"] == 0
    assert {t["service_id"] for t in s["top"]} >= {"chatgpt", "deepseek"}
    assert "bzr" not in json.dumps(s["top"])
    # Each number opens the same rows in Search (ADR-0039).
    win = (s["start"], s["end"])

    def rows(sql: str | None) -> list[list[Any]]:
        assert sql
        filled = sql.replace("{from}", win[0]).replace("{to}", win[1])
        res = a.post("/api/query", json={"sql": filled, "range": "all"}, headers=lab["h"])
        assert res.status_code == 200, (filled, res.text)
        return list(res.json()["rows"])

    assert len(rows(cards["services"]["drill"])) == cards["services"]["value"]
    assert len(rows(cards["people"]["drill"])) == cards["people"]["value"]
    assert len(rows(cards["people"]["devices_drill"])) == cards["people"]["devices"]
    assert sum(r[3] for r in rows(cards["sensitive"]["drill"])) == cards["sensitive"]["value"]
    assert rows(s["chart_drill"]) and s["before"] < s["start"]
    # Ana reads Linux only: no AI use, and the telemetry cards are restricted for her.
    assert lab["ana"].get("/api/ai/watch/summary").json()["services_in_use"] == 0
    ana = {c["key"]: c for c in lab["ana"].get("/api/ai/watch/summary").json()["cards"]}
    assert ana["services"]["value"] == 0 and ana["sensitive"]["restricted"] is True
    assert ana["agents"]["restricted"] is True


def test_not_approved_and_unreviewed_are_counted_and_labelled_apart(
    lab: dict[str, Any],
) -> None:
    """Owner, 2026-11-03: "Unapproved AI services" counted services nobody had reviewed
    (Not approved 0, Unreviewed 776). The card is "not yet approved" and says the split."""
    app, a, h = lab["app"], lab["admin"], lab["h"]
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=1)
    cards = {c["key"]: c for c in a.get("/api/ai/watch/summary?days=7").json()["cards"]}
    before = cards["services"]
    assert before["label"] == "AI services not yet approved"
    assert before["not_approved"] == 0 and before["unreviewed"] == before["value"]
    assert before["context"] == f"0 not approved, {before['value']} unreviewed"
    # One service marked Not approved, the others left Unreviewed.
    assert (
        a.put(
            "/api/ai/services/deepseek/status", json={"status": "not_approved"}, headers=h
        ).status_code
        == 200
    )
    cards = {c["key"]: c for c in a.get("/api/ai/watch/summary?days=7").json()["cards"]}
    svc = cards["services"]
    assert svc["value"] == before["value"]  # still not yet approved, both kinds
    assert svc["not_approved"] == 1 and svc["unreviewed"] == before["value"] - 1
    assert svc["context"] == f"1 not approved, {before['value'] - 1} unreviewed"
    assert cards["people"]["label"] == "People using AI not yet approved"
    assert "unapproved" not in json.dumps(cards).lower()


def test_cards_know_telemetry_and_m365_read_from_files() -> None:
    """A file read with the Claude Code or an M365 template counts as that source, so the
    cards do not say a source is missing when it is only collected another way."""
    from app.ai.watch_summary import source_classes

    got = source_classes(
        [
            ("cc", "file", "claude_code_otel"),
            ("inv", "file", "mcp_inventory"),
            ("otel", "otlp", "auto"),
            ("aud", "file", "m365_directory_audit"),
            ("m365", "m365", None),
            ("dns", "file", "dns_bind"),
        ]
    )
    assert got == {"telemetry": ["cc", "inv", "otel"], "m365": ["aud", "m365"]}


def test_ai_flow_shows_devices_apart_from_people(lab: dict[str, Any]) -> None:
    """Owner, 2026-10-22: a device or address with no person named is never a person."""
    rng = {
        "start": (NOW - timedelta(days=1)).isoformat(),
        "end": (NOW + timedelta(hours=1)).isoformat(),
    }
    g = lab["admin"].get("/api/entities/graph", params={"mode": "ai", **rng}).json()
    lane0 = {c["label"]: c["group"] for c in g["cards"] if c["lane"] == 0}
    assert lane0["alice@example.com"] == "People"
    assert lane0["10.20.1.5"] == "Addresses"  # an address with no person stays apart
    assert lane0.get("ws-0042") in (None, "Devices not matched to a person")


def test_every_unapproved_service_in_use_has_an_item_until_decided(lab: dict[str, Any]) -> None:
    """Owner, 2026-10-23: use from before the watch's cursor still leaves an open item."""
    app, a, h = lab["app"], lab["admin"], lab["h"]
    watch = app.state.ai_watch
    watch._clock = lambda: NOW + timedelta(hours=2)  # the cursor starts after the data
    watch.tick()
    items = _ai_items(a)
    assert items["service:chatgpt"]["title"] == "AI service not reviewed: ChatGPT"
    assert items["service:deepseek"]["state"] == "open"
    assert "service:bzr" not in " ".join(items)
    # A decision closes it, and the next hourly check does not open another.
    a.put("/api/ai/services/chatgpt/status", json={"status": "approved"}, headers=h)
    watch._reviewed_at = None
    watch.tick()
    assert "service:chatgpt" not in _ai_items(a)
    assert _ai_items(a, "closed")["service:chatgpt"]["note"] == "Approved"


def test_an_item_with_no_person_names_the_device_and_its_address(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """Owner review, item 8: an AI service in use with no person attached names the
    device by its host name (here from a DHCP lease) and the address it was seen at, so
    both open from the alert."""
    app, a, h = lab["app"], lab["admin"], lab["h"]
    lease = (
        "<14>Oct 10 10:50:00 pa-fw01 1,2026/10/10 10:50:00,012345678901,SYSTEM,dhcp,,"
        "2026/10/10 10:50:00,vsys1,lease-start,,,,general,informational,"
        '"DHCP lease started ip 10.20.1.5 --> mac 00:00:5e:00:53:05 - hostname ws-0101,'
        ' interface ethernet1/2",,,,,,,,pa-fw01'
    )
    folder = tmp_path / "logs" / "dhcp"
    folder.mkdir()
    (folder / "a.log").write_text(lease + "\n")
    body = {"source_id": "dhcp", "format": "syslog", "path": str(folder), "template_id": "auto"}
    assert a.post("/api/sources", json=body, headers=h).status_code == 201
    app.state.ingest.run_once()
    watch = app.state.ai_watch
    watch._clock = lambda: NOW + timedelta(hours=2)
    watch._reviewed_at = None
    watch.tick()
    chatgpt = _ai_items(a)["service:chatgpt"]
    assert chatgpt["people"] == [] and chatgpt["count"] == 0
    assert chatgpt["detail"] == "1 device not matched to a person: ws-0101 at 10.20.1.5"
    # Both are on the item, for the host and address links on Alerts.
    assert chatgpt["devices"] == ["ws-0101", "10.20.1.5"]  # host names first (owner, 2026-11-14)


def test_new_in_24_hours_is_first_seen_not_a_review_decision(lab: dict[str, Any]) -> None:
    """Owner, 2026-10-23: approving a service seen days ago does not make it new."""
    app, a, h = lab["app"], lab["admin"], lab["h"]
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=1)
    new = {n["id"]: n for n in a.get("/api/ai/watch/summary").json()["new"]}
    assert "chatgpt" in new and new["chatgpt"]["kind"] == "service"
    # Two days later, the same use is not new, and approving it now does not change that.
    app.state.ai_watch._clock = lambda: NOW + timedelta(days=2)
    app.state.ai_watch.tick()  # raises its review item today
    a.put("/api/ai/services/claude/status", json={"status": "approved"}, headers=h)
    later = a.get("/api/ai/watch/summary").json()["new"]
    assert later == []


def test_the_hourly_check_refreshes_an_open_item_and_leaves_a_closed_one(
    lab: dict[str, Any],
) -> None:
    app, a, h = lab["app"], lab["admin"], lab["h"]
    store = app.state.alert_items
    old = store.raise_item(
        "ai_watch", "service:deepseek", "New AI service: DeepSeek", ref_id="service:deepseek",
        detail="Used by 1: 10.20.1.7",
    )  # fmt: skip
    gone = store.raise_item(
        "ai_watch", "service:chatgpt", "New AI service: ChatGPT", ref_id="service:chatgpt"
    )
    a.post(f"/api/alerts/{gone.item_id}/close", json={"reason": "expected"}, headers=h)
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=2)
    app.state.ai_watch.tick()
    items = _ai_items(a, "all")
    assert items["service:deepseek"]["title"] == "AI service not reviewed: DeepSeek"
    assert items["service:deepseek"]["detail"].startswith("1 device not matched to a person")
    assert items["service:deepseek"]["item_id"] == old.item_id
    assert items["service:chatgpt"]["title"] == "New AI service: ChatGPT"  # closed: as decided


def test_one_rule_for_everything_ai_watch_tracks(lab: dict[str, Any]) -> None:
    """Owner, 2026-10-23: services, MCP servers, agents, and sensitive data in use in the
    last 7 days without a decision all have an open item, whatever the watch's cursor."""
    app, a, h = lab["app"], lab["admin"], lab["h"]
    watch = app.state.ai_watch
    watch._clock = lambda: NOW + timedelta(hours=2)  # the cursor starts after the data
    watch.tick()
    items = _ai_items(a)
    mcp = items["mcp:paste-share"]
    assert mcp["title"] == "MCP server not reviewed: paste-share"
    assert mcp["sources"] == ["claude"] and mcp["count"] == 2  # alice, alice@example.com
    agent = next(i for r, i in items.items() if r.startswith("agent:") and r.endswith(":agent"))
    assert agent["title"].startswith("AI agent not reviewed: ")
    sens = next(i for r, i in items.items() if r.startswith("sensitive:alice@example.com:"))
    assert sens["ref_id"].endswith(NOW.date().isoformat()) and sens["state"] == "open"
    # Closing the agent's item is its decision; the next hourly pass does not reopen it.
    a.post(f"/api/alerts/{agent['item_id']}/close", json={"reason": "expected"}, headers=h)
    watch._reviewed_at = None
    watch.tick()
    assert agent["item_id"] not in {i["item_id"] for i in _ai_items(a).values()}


def test_closing_an_ai_watch_alert_can_set_its_review_status(lab: dict[str, Any]) -> None:
    """Owner, 2026-10-29: closing an AI Watch alert asks for the review status, and the
    "not reviewed" line lists those alerts, closed ones included."""
    app, a, h = lab["app"], lab["admin"], lab["h"]
    store = app.state.alert_items
    chat = store.raise_item("ai_watch", "service:chatgpt", "AI service not reviewed: ChatGPT")
    deep = store.raise_item("ai_watch", "service:deepseek", "AI service not reviewed: DeepSeek")
    mcp = store.raise_item("ai_watch", "mcp:paste-share", "MCP server not reviewed: paste-share")
    # Closed without a decision: still not reviewed, and still listed for review.
    a.post(f"/api/alerts/{deep.item_id}/close", json={"reason": "expected"}, headers=h)
    review = a.get("/api/alerts", params={"state": "all", "unreviewed": True}).json()
    assert {i["subject"] for i in review["items"]} >= {"service:deepseek", "service:chatgpt"}
    # Closed with Approve: approved on AI usage, audited, and off the review list.
    res = a.post(
        f"/api/alerts/{chat.item_id}/close",
        json={"reason": "expected", "review_status": "approved"},
        headers=h,
    )
    assert res.status_code == 200, res.text
    svc = {s["id"]: s for s in a.get("/api/ai/catalog").json()}
    assert svc["chatgpt"]["status"] == "approved"
    res = a.post(
        f"/api/alerts/{mcp.item_id}/close",
        json={"reason": "resolved", "review_status": "not_approved"},
        headers=h,
    )
    assert res.status_code == 200, res.text
    review = a.get("/api/alerts", params={"state": "all", "unreviewed": True}).json()
    subjects = {i["subject"] for i in review["items"]}
    assert "service:chatgpt" not in subjects and "mcp:paste-share" not in subjects
    assert "service:deepseek" in subjects
    with sqlite3.connect(lab["db"]) as db:
        actions = [
            r[0] for r in db.execute("SELECT detail FROM audit_log WHERE action LIKE 'ai.%'")
        ]
    assert any('"via":"alert.close"' in d for d in actions)
    # Analysts close but never decide the status.
    other = store.raise_item("ai_watch", "service:gemini", "AI service not reviewed: Gemini")
    ana = lab["ana"].post(
        f"/api/alerts/{other.item_id}/close",
        json={"reason": "expected", "review_status": "approved"},
    )
    assert ana.status_code in (403, 404)


def test_ai_watch_24_hours_is_rolling_not_since_midnight(lab: dict[str, Any]) -> None:
    """D221: "24 hours" ends now and starts 24 hours before, not at local midnight. The
    use is at 11:00 to 11:30 UTC; at 08:00 the next day midnight has passed, the use has not
    left the last 24 hours."""
    app, a = lab["app"], lab["admin"]
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=20)
    s = a.get("/api/ai/watch/summary?days=1&tz=UTC").json()
    cards = {c["key"]: c for c in s["cards"]}
    assert cards["services"]["value"] >= 3 and cards["services"]["previous"] is None
    assert s["start"] == (NOW - timedelta(hours=4)).isoformat()
    assert s["before"] == (NOW - timedelta(hours=28)).isoformat()
    # A week keeps whole days in the viewer's zone.
    week = a.get("/api/ai/watch/summary?days=7&tz=UTC").json()
    assert week["start"].endswith("T00:00:00+00:00")


def test_new_agents_card_counts_first_seen_not_alerts(lab: dict[str, Any]) -> None:
    """Owner, 2026-11-08: the card counts agents and MCP servers first seen in the window,
    with or without an alert raised for them (no hourly check has run here)."""
    app, a = lab["app"], lab["admin"]
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=1)
    s = a.get("/api/ai/watch/summary?days=1&tz=UTC").json()
    card = next(c for c in s["cards"] if c["key"] == "agents")
    new = [n for n in s["new"] if n["kind"] in ("agent", "mcp")]
    assert {n["name"] for n in new} >= {"github", "paste-share"}
    assert card["value"] == len(new) and card["previous"] is None  # no earlier data yet
    # A day later they are not new any more. The period before holds them, but AI use
    # starts partway through it, so it is not covered: still no change.
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=25)
    app.state.page_cache.clear()
    later = a.get("/api/ai/watch/summary?days=1&tz=UTC").json()
    card = next(c for c in later["cards"] if c["key"] == "agents")
    assert card["value"] == 0 and card["previous"] is None and later["compared"] is False


def test_windows_and_unbound_dns_lookups_of_ai_services_count(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """Windows DNS and Unbound map the question name to `message` (a mapped field leaves
    `unmapped`), so AI usage reads it on DNS Activity rows (owner follow-up to #462)."""
    a, h = lab["admin"], lab["h"]
    win = tmp_path / "logs" / "windns"
    win.mkdir()
    (win / "dns.log").write_text(
        "10/10/2026 11:20:00 AM 0E5C PACKET  000001D3A1B2C3D0 UDP Rcv 10.20.1.21      9f3a"
        "   Q [0001   D   NOERROR] A      (6)gemini(6)google(3)com(0)\n"
    )
    body = {
        "source_id": "windns",
        "format": "syslog",
        "path": str(win),
        "template_id": "dns_windows",
    }
    assert a.post("/api/sources", json=body, headers=h).status_code == 201, body
    unb = tmp_path / "logs" / "unbound"
    unb.mkdir()
    (unb / "q.log").write_text(
        "<30>Oct 10 11:21:00 ns2 unbound: [812:0] info: 10.20.1.22 aistudio.google.com. A IN\n"
    )
    body = {"source_id": "unb", "format": "syslog", "path": str(unb), "template_id": "dns_unbound"}
    assert a.post("/api/sources", json=body, headers=h).status_code == 201, body
    lab["app"].state.ingest.run_once()
    rows = (
        lab["app"]
        .state.engine.run(
            "SELECT class_uid, message, unmapped FROM events WHERE source_id = 'windns'",
            QueryScope(None, None, None),
        )
        .rows
    )
    assert rows and rows[0][0] == 4003 and rows[0][1] == "gemini.google.com"
    assert "gemini" not in (rows[0][2] or "")  # the name is only in message
    lab["app"].state.page_cache.clear()
    lab["app"].state.ai_usage.cache = None
    got = {u["service"]["id"]: u for u in usage(lab)["services"]}
    assert "gemini" in got, sorted(got)
    assert got["gemini"]["events"] == 2 and got["gemini"]["machines"] == 2


def test_a_dns_server_that_only_answered_is_not_a_machine_using_ai(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """A Windows DNS server that forwards logs four packets for one lookup: the client's
    query, its own query to the forwarder, the forwarder's answer, and the answer to the
    client. The forwarder's answer was stored with the forwarder as the source address, so
    AI usage listed the forwarder as a second machine using the service."""
    a, h = lab["admin"], lab["h"]

    def claude_machines() -> int:
        lab["app"].state.page_cache.clear()
        lab["app"].state.ai_usage.cache = None
        return next(
            (u["machines"] for u in usage(lab)["services"] if u["service"]["id"] == "claude"), 0
        )

    before = claude_machines()
    win = tmp_path / "logs" / "windns2"
    win.mkdir()
    packet = (
        "10/10/2026 11:20:0{n} AM 0E5C PACKET  000001D3A1B2C3D{n} UDP {way} {peer:<15} 9f3a {r} Q"
        " [{flags}] A      (6)claude(2)ai(0)\n"
    )
    (win / "dns.log").write_text(
        packet.format(n=0, way="Rcv", peer="10.20.1.21", r=" ", flags="0001   D   NOERROR")
        + packet.format(n=1, way="Snd", peer="203.0.113.53", r=" ", flags="0001   D   NOERROR")
        + packet.format(n=2, way="Rcv", peer="203.0.113.53", r="R", flags="8081   DR  NOERROR")
        + packet.format(n=3, way="Snd", peer="10.20.1.21", r="R", flags="8081   DR  NOERROR")
    )
    body = {
        "source_id": "windns2",
        "format": "syslog",
        "path": str(win),
        "template_id": "dns_windows",
    }
    assert a.post("/api/sources", json=body, headers=h).status_code == 201, body
    lab["app"].state.ingest.run_once()
    sources = lab["app"].state.engine.run(
        "SELECT DISTINCT src_endpoint_ip FROM events WHERE source_id = 'windns2'"
        " AND src_endpoint_ip IS NOT NULL",
        QueryScope(None, None, None),
    )
    assert [r[0] for r in sources.rows] == ["10.20.1.21"]
    assert claude_machines() == before + 1  # the client; not the forwarder as a second


def test_services_with_equal_events_keep_one_order_by_name(lab: dict[str, Any]) -> None:
    def order() -> list[tuple[int, str]]:
        lab["app"].state.page_cache.clear()  # a second load runs the queries again
        return [(u["events"], u["service"]["name"]) for u in usage(lab)["services"]]

    first, second = order(), order()
    assert first == second
    assert first == sorted(first, key=lambda r: (-r[0], r[1].lower()))
    assert sum(1 for n, _ in first if n == 1) >= 3  # the lab has ties to order


def test_activity_counts_sensitive_signals_as_ai_watch_does(lab: dict[str, Any]) -> None:
    """AI usage Activity's Needs attention reads the AI Watch card's rule (D283)."""
    q = {"start": (NOW - timedelta(days=1)).isoformat(), "end": NOW.isoformat()}
    assert lab["admin"].get("/api/ai/activity", params=q).json()["sensitive"] == 1
