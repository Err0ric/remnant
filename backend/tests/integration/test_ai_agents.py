"""AI agents and allowed-data labels (ADR-0020 rows 2 to 4)."""

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ai.agents import agents
from tests.integration.test_ai_usage import lab as ai_lab  # noqa: F401  # fixture
from tests.integration.test_schedules import NOW

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "fixtures"))
from ai_telemetry import logs_payload

BASE = {"user.email": "alice@example.com", "session.id": "s-0"}


@pytest.fixture
def lab(ai_lab: dict[str, Any]) -> dict[str, Any]:  # noqa: F811  # fixture
    """Ten days before the lab's data, alice's Claude Code on ws-0042 only used Read."""
    a, h = ai_lab["admin"], ai_lab["h"]
    token = a.post("/api/sources/claude/otlp-token", headers=h).json()["token"]
    old = NOW - timedelta(days=10)
    logs = logs_payload(
        [
            (old, {**BASE, "event.name": "tool_result", "tool_name": "Read", "success": "true"}),
            (old, {**BASE, "event.name": "api_request", "model": "claude-sonnet-5-5"}),
        ],
        "ws-0042",
    )
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    r = a.post("/api/otlp/v1/logs", content=json.dumps(logs).encode(), headers=hdr)
    assert r.status_code == 200, r.text
    ai_lab["app"].state.ingest.run_once()
    return ai_lab


def test_agent_with_a_new_mcp_server_is_changed(lab: dict[str, Any]) -> None:
    rows = agents(lab["app"].state.engine, None, NOW + timedelta(hours=1))
    cc = next(a for a in rows if a.kind == "Claude Code")
    assert cc.label == "Claude Code, alice@example.com: ws-0042"
    assert cc.owners == ["alice@example.com"]
    assert cc.state == "changed"
    assert {"kind": "MCP server", "name": "paste-share"} in cc.new_items
    assert {"kind": "Tool", "name": "Read"} not in cc.new_items  # in the baseline
    inv = next(a for a in rows if a.kind == "MCP client")
    assert inv.label == "Cursor MCP setup on ws-0042" and inv.state == "new"


def test_the_inventory_s_agents_are_scoped(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    pin_now(datetime(2026, 10, 10, 13, 0, tzinfo=UTC))  # after this file's event dates

    def listed(who: str) -> list[dict[str, Any]]:
        res = lab[who].get("/api/ai/inventory")
        assert res.status_code == 200, res.text
        return [i for i in res.json()["items"] if i["type"] == "agent"]

    assert any(i["where"] == ["Claude Code"] for i in listed("admin"))
    assert listed("ana") == []  # Linux sources only


def test_watch_alerts_agent_changes_once(lab: dict[str, Any]) -> None:
    app, a, h = lab["app"], lab["admin"], lab["h"]
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=1)
    res = a.put("/api/ai/watch", json={"enabled": True, "agents": True}, headers=h)
    assert res.status_code == 200 and res.json()["agents"] is True
    app.state.ai_watch.tick()
    with app.state.meta.connect() as con:
        (detail,) = con.execute(
            "SELECT detail FROM audit_log WHERE action = 'ai.agent_change'"
        ).fetchone()
    items = json.loads(detail)["items"]
    assert any(
        "Claude Code, alice@example.com: ws-0042: new MCP server paste-share" in i for i in items
    )
    # QA F12: a new agent (the Cursor MCP setup) is alerted too, once.
    assert any("Cursor MCP setup on ws-0042" in i and "new agent" in i for i in items)
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=3)
    app.state.ai_watch.tick()
    with app.state.meta.connect() as con:
        n = con.execute("SELECT count(*) FROM audit_log WHERE action = 'ai.agent_change'")
        assert n.fetchone()[0] == 1  # already told


def test_data_level_is_admin_only_audited_and_clears_sensitive_alerts(lab: dict[str, Any]) -> None:
    app, a, h = lab["app"], lab["admin"], lab["h"]
    body = {"data_level": "confidential"}
    assert lab["ana"].put("/api/ai/services/anthropic_api/data-level", json=body).status_code == 403
    assert a.put("/api/ai/services/nope/data-level", json=body, headers=h).status_code == 404
    assert (
        a.put(
            "/api/ai/services/anthropic_api/data-level", json={"data_level": "secret"}, headers=h
        ).status_code
        == 422
    )
    res = a.put("/api/ai/services/anthropic_api/data-level", json=body, headers=h)
    assert res.status_code == 200 and res.json()["data_level"] == "confidential"
    cat = {s["id"]: s for s in a.get("/api/ai/catalog").json()}
    assert cat["anthropic_api"]["data_level"] == "confidential"
    # Sensitive data from Claude Code goes to a service cleared for it: no alert.
    app.state.ai_watch._clock = lambda: NOW - timedelta(days=1)
    a.put("/api/ai/watch", json={"enabled": True, "include_unreviewed": True}, headers=h)
    app.state.ai_watch.tick()
    with app.state.meta.connect() as con:
        n = con.execute("SELECT count(*) FROM audit_log WHERE action = 'ai.sensitive'").fetchone()
    assert n[0] == 0
    # The hourly review of the week reads the same level: no sensitive-data item either.
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=1)
    app.state.ai_watch._reviewed_at = None
    app.state.ai_watch.tick()
    assert not app.state.ai_watch.jobs.failing("ai_watch.")  # the review ran to its end
    with app.state.meta.connect() as con:
        n = con.execute("SELECT count(*) FROM alert_items WHERE subject LIKE 'sensitive:%'")
        assert n.fetchone()[0] == 0
    a.put("/api/ai/services/anthropic_api/data-level", json={"data_level": None}, headers=h)
    assert {s["id"]: s for s in a.get("/api/ai/catalog").json()}["anthropic_api"][
        "data_level"
    ] is None
    with app.state.meta.connect() as con:
        rows = con.execute(
            "SELECT outcome, detail FROM audit_log WHERE action = 'ai.service_change'"
            " ORDER BY audit_id"
        ).fetchall()
    assert [(o, json.loads(d)) for o, d in rows] == [
        ("success", {"service_id": "anthropic_api", "data_level": {"from": f, "to": t}})
        for f, t in ((None, "confidential"), ("confidential", None))
    ]


def test_one_person_on_two_machines_is_one_agent_listing_both(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    """Owner, 2026-11-03: today's activity on a second machine showed under the name of the
    first. One agent per person lists every machine, newest first, and each machine's own
    events. Machine names sort the other way from their activity, so a name-order pick of
    the machine would be wrong."""
    a, h = lab["admin"], lab["h"]
    token = a.post("/api/sources/claude/otlp-token", headers=h).json()["token"]
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    who = {"user.email": "dana@example.com", "session.id": "s-dana"}
    for machine, when, n in (("ws-zulu", NOW - timedelta(days=3), 2), ("ws-alpha", NOW, 3)):
        events = [
            (when, {**who, "event.name": "tool_result", "tool_name": "Read", "success": "true"})
        ] * n
        r = a.post(
            "/api/otlp/v1/logs", content=json.dumps(logs_payload(events, machine)).encode(),
            headers=hdr,
        )  # fmt: skip
        assert r.status_code == 200, r.text
    lab["app"].state.ingest.run_once()
    rows = agents(lab["app"].state.engine, None, NOW + timedelta(hours=1))
    dana = [x for x in rows if x.kind == "Claude Code" and x.owners == ["dana@example.com"]]
    assert len(dana) == 1  # one agent for the person
    d = dana[0]
    assert d.label == "Claude Code, dana@example.com: ws-alpha, ws-zulu"
    assert d.machine == "ws-alpha"  # where it ran last
    got = {m.name: m.events_24h for m in d.machines}
    assert got == {"ws-alpha": 3, "ws-zulu": 0}  # each machine's own events
    assert [m.name for m in d.machines] == ["ws-alpha", "ws-zulu"]
    pin_now(NOW + timedelta(hours=1))  # the same "now" as above, on any day
    items = a.get("/api/ai/inventory").json()["items"]
    out = next(i for i in items if i["type"] == "agent" and i["key"] == d.agent)
    assert (out["name"], out["devices"]) == (d.label, 2)
