"""Settings > Browser extension (ADR-0056 row 2): the browser sources' device tokens on the
admin-only settings read, created and revoked through the token API, audited with the user
id; OTLP tokens stay off it, and browser tokens stay off Claude plugins."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.integration.test_browser_receiver import _paste, lab, send
from tests.integration.test_schedules import BASE, USER_PW

__all__ = ["lab"]  # the receiver tests' fixture: a browser source "web" with ws-0042


def _person(lab: dict[str, Any], name: str, role: str) -> TestClient:
    admin, h = lab["admin"], lab["h"]
    made = admin.post("/api/users", json={"username": name, "role": role}, headers=h)
    assert made.status_code in (200, 201), made.text
    invite = made.json()["invite_token"]
    admin.post("/api/account/password", json={"token": invite, "password": USER_PW})
    login = TestClient(lab["app"], base_url=BASE).post(
        "/api/auth/login", json={"username": name, "password": USER_PW, "client": "cli"}
    )
    return TestClient(
        lab["app"], base_url=BASE, headers={"Authorization": f"Bearer {login.json()['token']}"}
    )


@pytest.mark.parametrize(("name", "role"), [("bob", "analyst"), ("carol", "auditor")])
def test_only_admins_read_or_change_device_tokens(
    lab: dict[str, Any], name: str, role: str
) -> None:
    who = _person(lab, name, role)
    assert who.get("/api/browser-extension").status_code == 403
    assert who.get("/api/sources/web/otlp-tokens").status_code == 403
    made = who.post("/api/sources/web/otlp-tokens", json={"name": "ws-0099"})
    assert made.status_code == 403
    gone = who.delete(f"/api/sources/web/otlp-tokens/{lab['token_id']}")
    assert gone.status_code == 403
    assert send(lab, [_paste()]).status_code == 200  # the device's token still works


def test_create_list_with_last_seen_and_revoke(lab: dict[str, Any]) -> None:
    admin, h = lab["admin"], lab["h"]
    body = {"source_id": "claude", "kind": "otlp", "format": "json"}
    otlp = admin.post("/api/sources", json=body, headers=h)
    assert otlp.status_code == 201, otlp.text
    admin.post("/api/sources/claude/otlp-tokens", json={"name": "pilot"}, headers=h)
    made = admin.post("/api/sources/web/otlp-tokens", json={"name": "ws-0043"}, headers=h)
    assert made.status_code == 200 and made.json()["token"].startswith("rmt_")
    assert send(lab, [_paste(device="ws-0043")], token=made.json()["token"]).status_code == 200

    out = admin.get("/api/browser-extension").json()
    assert out["sources"] == ["web"]
    by_name = {t["name"]: t for t in out["tokens"]}
    assert sorted(by_name) == ["ws-0042", "ws-0043"]  # the OTLP token "pilot" stays off
    assert "token" not in by_name["ws-0043"] and made.json()["token"] not in json.dumps(out)
    seen = by_name["ws-0043"]
    assert seen["last_used_at"] and seen["machines"][0]["host"] == "ws-0043"
    assert by_name["ws-0042"]["last_used_at"] is None
    plugins = admin.get("/api/plugins").json()["tokens"]
    assert {t["source_id"] for t in plugins} == {"claude"}  # browser tokens stay off plugins

    tid = made.json()["token_id"]
    gone = admin.delete(f"/api/sources/web/otlp-tokens/{tid}", headers=h)
    assert gone.status_code == 200 and gone.json()["revoked_at"]
    assert send(lab, [_paste()], token=made.json()["token"]).status_code == 401
    assert send(lab, [_paste()]).status_code == 200  # the other device keeps sending
    after = {t["name"]: t for t in admin.get("/api/browser-extension").json()["tokens"]}
    assert after["ws-0043"]["revoked_at"] and after["ws-0043"]["last_error"]

    with lab["app"].state.meta.connect() as con:
        rows = con.execute(
            "SELECT user_id, detail FROM audit_log WHERE action = 'source.otlp_token'"
        ).fetchall()
    details = [(r[0], json.loads(r[1])) for r in rows if json.loads(r[1])["source_id"] == "web"]
    changes = [(d["name"], d["change"]) for _, d in details]
    assert changes == [("ws-0042", "create"), ("ws-0043", "create"), ("ws-0043", "revoke")]
    assert all(uid for uid, _ in details)
    assert made.json()["token"] not in json.dumps([d for _, d in details])


def test_the_settings_read_needs_no_csrf_but_writes_do(lab: dict[str, Any]) -> None:
    admin = lab["admin"]
    assert admin.get("/api/browser-extension").status_code == 200
    assert admin.post("/api/sources/web/otlp-tokens", json={"name": "x"}).status_code == 403
    assert admin.delete(f"/api/sources/web/otlp-tokens/{lab['token_id']}").status_code == 403
