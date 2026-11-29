"""The signed extension served for policy installs (ADR-0056 row 2, T98): admin-only
settings with the policy values, update.xml and the CRX without a session but only once
an admin has set it up, and the receiver allowing this build's own extension Origin."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import load_config
from app.main import create_app
from app.meta.secrets import SecretBox

BASE = "https://siem.example.internal"
LISTED = "abcdefghijklmnopabcdefghijklmnop"  # browser.extension_ids
NOW = datetime.now(UTC).replace(microsecond=0).isoformat()
RECORD = json.dumps({"records": [{"kind": "paste", "time": NOW, "host": "chatgpt.com",
                                  "extension_version": "1.0.0", "count": 1,
                                  "total_chars": 3}]})  # fmt: skip


@pytest.fixture
def lab(tmp_path: Path) -> dict[str, Any]:
    env = {
        "APP__PATHS__DATA_DIR": str(tmp_path / "data"),
        "APP__SERVER__HOST": "0.0.0.0",
        "APP__SERVER__PUBLIC_URL": BASE,
        "APP__BROWSER__EXTENSION_IDS": LISTED,
    }
    app = create_app(load_config(Path("missing.yaml"), env))
    admin = TestClient(app, base_url=BASE)
    setup = app.state.auth.setup_url("siem.example.internal", 8080).split("#", 1)[1]
    csrf = admin.post(
        "/api/setup",
        json={"token": setup, "username": "admin", "password": "correct horse battery"},
    ).json()["csrf_token"]
    h = {"X-CSRF-Token": csrf}
    made = admin.post(
        "/api/sources", json={"source_id": "web", "kind": "browser", "format": "json"}, headers=h
    )
    assert made.status_code == 201, made.text
    tok = admin.post("/api/sources/web/otlp-tokens", json={"name": "ws-0042"}, headers=h).json()
    return {
        "app": app,
        "admin": admin,
        "anon": TestClient(app, base_url=BASE),
        "token": tok["token"],
        "env": env,
        "data": tmp_path / "data",
    }


def test_served_only_after_an_admin_sets_it_up(lab: dict[str, Any]) -> None:
    anon = lab["anon"]
    assert anon.get("/browser/extension/update.xml").status_code == 404
    assert anon.get("/api/browser-extension").status_code == 401
    res = lab["admin"].get("/api/browser-extension")
    assert res.status_code == 200, res.text
    out = res.json()
    ext, version = out["extension_id"], out["version"]
    assert out["update_url"] == f"{BASE}/browser/extension/update.xml"
    assert out["server_url"] == BASE and "PRIVATE" not in res.text
    chrome, edge = out["policies"]
    assert chrome["forcelist_value"] == edge["forcelist_value"] == f"{ext};{out['update_url']}"
    assert chrome["settings_key"].endswith(rf"Google\Chrome\3rdparty\extensions\{ext}\policy")
    assert edge["private_mode_value"] == "InPrivateModeAvailability = 1"

    xml = anon.get("/browser/extension/update.xml")
    assert xml.status_code == 200 and xml.headers["content-type"] == "application/xml"
    assert f'appid="{ext}"' in xml.text and f'version="{version}"' in xml.text
    crx = anon.get(f"/browser/extension/{version}.crx")
    assert crx.status_code == 200 and crx.content[:4] == b"Cr24"
    assert crx.headers["content-type"] == "application/x-chrome-extension"
    assert anon.get("/browser/extension/0.0.0.1.crx").status_code == 404

    with lab["app"].state.meta.connect() as con:
        rows = con.execute("SELECT action FROM audit_log WHERE action LIKE 'browser_extension.%'")
        actions = [r[0] for r in rows]
    assert actions == ["browser_extension.key_create", "browser_extension.sign"]


def test_receiver_allows_this_builds_own_origin(lab: dict[str, Any]) -> None:
    def post(origin: str) -> int:
        headers = {"Origin": origin, "Authorization": f"Bearer {lab['token']}",
                   "Content-Type": "application/json"}  # fmt: skip
        return int(lab["anon"].post("/browser/v1/events", content=RECORD,
                                    headers=headers).status_code)  # fmt: skip

    other = "chrome-extension://" + "p" * 32
    assert post(other) == 403
    assert post("chrome-extension://None") == 403  # no key yet: no own id to match
    ext = lab["admin"].get("/api/browser-extension").json()["extension_id"]
    assert post(f"chrome-extension://{ext}") == 200
    assert post(other) == 403


def test_a_key_this_install_cannot_read_never_stops_the_receiver(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """A restore without `.key`: the stored key cannot be opened. The receiver still takes
    the listed ids, nothing is served, and the admin read makes a new key, audited."""
    old = lab["admin"].get("/api/browser-extension").json()["extension_id"]
    foreign = SecretBox(tmp_path / "elsewhere").encrypt("-----BEGIN PRIVATE KEY-----")
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE install_settings SET browser_signing_key = ?", (foreign,))
    app = create_app(load_config(Path("missing.yaml"), lab["env"]))  # a restart
    anon = TestClient(app, base_url=BASE)
    assert app.state.browser_extension.extension_id() is None
    headers = {"Authorization": f"Bearer {lab['token']}", "Content-Type": "application/json"}
    for origin, status in (
        (f"chrome-extension://{LISTED}", 200),
        (f"chrome-extension://{old}", 403),
    ):
        res = anon.post("/browser/v1/events", content=RECORD, headers={**headers, "Origin": origin})
        assert res.status_code == status, res.text
    assert anon.get("/browser/extension/update.xml").status_code == 404
    admin = TestClient(app, base_url=BASE, cookies=lab["admin"].cookies)
    res = admin.get("/api/browser-extension")
    assert res.status_code == 200, res.text
    new = res.json()["extension_id"]
    assert new != old and app.state.browser_extension.extension_id() == new
    assert new in res.json()["policies"][0]["forcelist_value"]
    with app.state.meta.connect() as con:
        row = con.execute(
            "SELECT user_id, detail FROM audit_log WHERE action = 'browser_extension.key_replace'"
        ).fetchone()
    assert row is not None and row[0] is not None and json.loads(row[1])["reason"] == "unreadable"
