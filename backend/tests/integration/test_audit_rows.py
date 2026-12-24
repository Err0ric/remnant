"""The audit row of actions no other test reads: one table, one walk through the routes.
Every row is written by `app.api.access.audit` (CLAUDE.md rule 14)."""

import json
import sqlite3
from pathlib import Path
from typing import Any

from tests.integration.test_schedules import make_lab, run_now, schedule

Row = tuple[str, str, dict[str, Any]]  # action, who, detail


def walk(lab: dict[str, Any]) -> list[Row]:
    """Does each action once and returns the audit rows they must have written, in order."""
    admin, h, ana, me = lab["admin"], lab["h"], lab["ana"], lab["ids"]["ana"]
    target = {"name": "Relay", "kind": "webhook", "url": "http://127.0.0.1:9/hook/TOKEN123"}
    tid = admin.post("/api/alert-targets", json=target, headers=h).json()["target_id"]
    assert admin.patch(f"/api/alert-targets/{tid}", json={"name": "Pager"}, headers=h).is_success
    assert admin.delete(f"/api/alert-targets/{tid}", headers=h).status_code == 204
    made = {"name": "LM Studio", "base_url": "http://10.0.0.5:11434/v1", "model": "qwen2.5:7b"}
    pid = admin.post("/api/providers", json=made, headers=h).json()["provider_id"]
    assert admin.delete(f"/api/providers/{pid}", headers=h).status_code == 204
    sid = schedule(ana, shared=True).json()["schedule_id"]
    did = ana.post("/api/dashboards", json={"name": "Identity", "shared": True}).json()[
        "dashboard_id"
    ]
    panel = f"/api/dashboards/{did}/panels/{sid}"
    assert ana.put(panel, json={"section": "Access", "size": "tile"}).status_code == 200
    assert ana.put(panel, json={"size": "half"}).status_code == 200
    assert ana.delete(panel).status_code == 204
    assert ana.delete(f"/api/dashboards/{did}").status_code == 204
    assert run_now(lab, ana, sid).status_code == 200
    assert ana.patch(f"/api/schedules/{sid}", json={"paused": True}).status_code == 200
    assert ana.patch(f"/api/schedules/{sid}", json={"paused": False}).status_code == 200
    created = {**made, "provider_id": pid, "has_api_key": False, "kind": "openai_compat"}
    del created["model"]
    return [
        ("alert_target.update", "admin", {"target_id": tid, "changed": ["name"]}),
        ("alert_target.delete", "admin", {"target_id": tid}),
        ("provider.create", "admin", created),
        ("provider.delete", "admin", {"provider_id": pid}),
        ("dashboard.create", "ana", {"dashboard_id": did, "name": "Identity", "shared": True}),
        (
            "dashboard.panel_update",
            "ana",
            {"dashboard_id": did, "schedule_id": sid, "size": "half"},
        ),
        ("dashboard.panel_remove", "ana", {"dashboard_id": did, "schedule_id": sid}),
        ("dashboard.delete", "ana", {"dashboard_id": did, "name": "Identity", "panels": 0}),
        ("schedule.run_now", "ana", {"schedule_id": sid, "owner_id": me}),
        ("schedule.pause", "ana", {"schedule_id": sid, "paused": True}),
        ("schedule.resume", "ana", {"schedule_id": sid, "paused": False}),
    ]


def test_each_action_writes_its_row_for_the_caller(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    expected = walk(lab)
    with sqlite3.connect(lab["db"]) as db:
        names = {uid: name for uid, name in db.execute("SELECT user_id, username FROM users")}
        marks = ",".join("?" * len(expected))
        rows = db.execute(
            "SELECT action, user_id, outcome, ip, detail FROM audit_log"
            f" WHERE action IN ({marks}) ORDER BY audit_id",
            [action for action, _, _ in expected],
        ).fetchall()
    assert [(a, names[u], json.loads(d)) for a, u, _, _, d in rows] == expected
    assert {(outcome, ip) for _, _, outcome, ip, _ in rows} == {("success", "testclient")}
