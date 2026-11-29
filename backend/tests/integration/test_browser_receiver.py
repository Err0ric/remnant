"""The browser extension's receiver end to end (ADR-0056 row 5, D286): its own path, no
cookies, per-device revocable rate-limited tokens, CORS for the extension's origin only,
size and record caps, unknown text dropped before the spool and the lake."""

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api import browser
from app.api.otlp import RateLimiter
from app.core.config import load_config
from app.main import create_app

BASE = "https://siem.example.internal"
EXT = "abcdefghijklmnopabcdefghijklmnop"
ORIGIN = f"chrome-extension://{EXT}"
PATH = "/browser/v1/events"
SECRETS = ("typed words here", "Quarterly board plan", "file body text", "the prompt itself")


def _rec(**kw: Any) -> dict[str, Any]:
    now = datetime.now(UTC).replace(microsecond=0)
    base = {"time": now.isoformat(), "host": "chatgpt.com", "extension_version": "1.0.0",
            "account": "alice@example.com", "device": "ws-0042"}  # fmt: skip
    return {**base, **kw}


def _paste(**kw: Any) -> dict[str, Any]:
    return _rec(kind="paste", count=1, total_chars=10, **kw)


@pytest.fixture
def lab(tmp_path: Path) -> dict[str, Any]:
    env = {
        "APP__PATHS__DATA_DIR": str(tmp_path / "data"),
        "APP__SERVER__HOST": "0.0.0.0",
        "APP__BROWSER__EXTENSION_IDS": EXT,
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
    assert made.json()["template_id"] == "browser_ai" and made.json()["otlp_token"] is None
    tok = admin.post("/api/sources/web/otlp-tokens", json={"name": "ws-0042"}, headers=h).json()
    return {"app": app, "admin": admin, "h": h, "anon": TestClient(app, base_url=BASE),
            "token": tok["token"], "token_id": tok["token_id"],
            "spool": tmp_path / "data" / "spool" / "web"}  # fmt: skip


def send(
    lab: dict[str, Any], records: list[dict[str, Any]], token: str | None = "", **kw: Any
) -> Any:
    headers = {"Content-Type": "application/json"} | kw.pop("headers", {})
    if token is not None:
        headers["Authorization"] = f"Bearer {token or lab['token']}"
    body = kw.pop("content", None) or json.dumps({"records": records}).encode()
    return kw.pop("client", lab["anon"]).request(kw.pop("method", "POST"), PATH, content=body,
                                                 headers=headers)  # fmt: skip


def spooled(lab: dict[str, Any]) -> str:
    return "".join(p.read_text() for p in sorted(lab["spool"].glob("*.browser.jsonl")))


def _tokens(lab: dict[str, Any]) -> list[dict[str, Any]]:
    res = lab["admin"].get("/api/sources/web/otlp-tokens")
    assert res.status_code == 200
    out: list[dict[str, Any]] = res.json()
    return out


def test_records_land_parsed_with_unknown_text_dropped(lab: dict[str, Any]) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    records = [
        _rec(kind="visit", host="https://chatgpt.com/c/8f2e?q=x", title=SECRETS[1],
             start=(now - timedelta(minutes=5)).isoformat(), end=now.isoformat(),
             active_seconds=200),
        _rec(kind="prompt", count=2, total_chars=300, prompt=SECRETS[3], text=SECRETS[0]),
        _rec(kind="upload", count=1, total_bytes=99, content=SECRETS[2],
             files=[{"name": "plan.pdf", "size": 99, "content": SECRETS[2]}]),
    ]  # fmt: skip
    res = send(lab, records, headers={"Origin": ORIGIN})
    assert res.status_code == 200, res.text
    assert res.json() == {"accepted": 3, "refused": 0}
    assert res.headers["access-control-allow-origin"] == ORIGIN
    text = spooled(lab)
    for gone in (*SECRETS, '"title"', '"text"', '"prompt"', '"content"', "/c/8f2e"):
        assert gone not in text
    lab["app"].state.ingest.run_once()
    res = lab["admin"].post(
        "/api/query",
        json={"sql": "SELECT message, dst_endpoint_hostname, actor_user_name, device_hostname,"
              " template_id, raw, unmapped FROM events WHERE source_id = 'web' ORDER BY message"},
        headers=lab["h"],
    )  # fmt: skip
    rows = res.json()["rows"]
    assert [r[:5] for r in rows] == [
        [f"browser.{k}", "chatgpt.com", "alice@example.com", "ws-0042", "browser_ai"]
        for k in ("prompt", "upload", "visit")
    ]
    assert all(r[5] + "\n" in text for r in rows)  # raw is the line the spool holds
    lake = json.dumps(rows)
    assert not any(s in lake for s in SECRETS) and '\\"title\\"' not in lake
    (got,) = _tokens(lab)
    assert got["last_used_at"] and [m["host"] for m in got["machines"]] == ["ws-0042"]


def test_refused_without_a_valid_token(lab: dict[str, Any]) -> None:
    assert send(lab, [_paste()], token=None).status_code == 401
    assert send(lab, [_paste()], token="rmt_" + "x" * 40).status_code == 401
    # A signed-in session (cookie and CSRF header) is never read: no token, no records.
    session = send(lab, [_paste()], token=None, client=lab["admin"], headers=lab["h"])
    assert session.status_code == 401
    assert spooled(lab) == ""


def test_a_revoked_token_is_refused_and_says_why(lab: dict[str, Any]) -> None:
    gone = lab["admin"].delete(f"/api/sources/web/otlp-tokens/{lab['token_id']}", headers=lab["h"])
    assert gone.status_code == 200
    assert send(lab, [_paste()]).status_code == 401
    assert _tokens(lab)[0]["last_error"] == "Refused: the token was revoked"
    assert spooled(lab) == ""


def test_tokens_write_to_their_own_receiver_only(lab: dict[str, Any]) -> None:
    otlp = (
        lab["admin"]
        .post(
            "/api/sources",
            json={"source_id": "cc", "kind": "otlp", "format": "json"},
            headers=lab["h"],
        )
        .json()["otlp_token"]
    )
    assert send(lab, [_paste()], token=otlp).status_code == 401
    res = lab["anon"].post(
        "/api/otlp/v1/logs", json={"resourceLogs": []},
        headers={"Authorization": f"Bearer {lab['token']}"},
    )  # fmt: skip
    assert res.status_code == 401
    assert _tokens(lab)[0]["last_error"] == "Refused: this token is for another receiver"


def test_cors_answers_the_extension_origin_only(lab: dict[str, Any]) -> None:
    pre = {"Origin": ORIGIN, "Access-Control-Request-Method": "POST"}
    ok = lab["anon"].options(PATH, headers=pre)
    assert ok.status_code == 204 and ok.headers["access-control-allow-origin"] == ORIGIN
    assert "POST" in ok.headers["access-control-allow-methods"]
    other = {**pre, "Origin": "https://evil.example.com"}
    no = lab["anon"].options(PATH, headers=other)
    assert no.status_code == 403 and "access-control-allow-origin" not in no.headers
    res = send(lab, [_paste()], headers={"Origin": "chrome-extension://" + "b" * 32})
    assert res.status_code == 403 and "access-control-allow-origin" not in res.headers
    assert spooled(lab) == ""
    # The app's own cross-origin check is unchanged: the extension's Origin cannot write.
    app = lab["admin"].post("/api/searches", json={}, headers={**lab["h"], "Origin": ORIGIN})
    assert app.status_code == 403 and app.json()["code"] == "cross_origin"


def test_rate_limited_per_token(lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser, "_limiter", RateLimiter(2, "token"))
    second = (
        lab["admin"]
        .post("/api/sources/web/otlp-tokens", json={"name": "ws-0043"}, headers=lab["h"])
        .json()["token"]
    )
    assert [send(lab, [_paste()]).status_code for _ in range(3)] == [200, 200, 429]
    assert send(lab, [_paste()], token=second).status_code == 200  # same source, own limit


def test_size_and_record_caps(lab: dict[str, Any]) -> None:
    big = json.dumps({"records": [_paste()], "pad": " " * 70_000}).encode()
    assert send(lab, [], content=big).status_code == 413
    bomb = gzip.compress(b'{"records": [' + b" " * (2 * 1024 * 1024) + b"]}")
    assert send(lab, [], content=bomb, headers={"Content-Encoding": "gzip"}).status_code == 400
    tiny = {"kind": "paste", "time": _rec()["time"], "host": "poe.com", "extension_version": "1",
            "count": 1, "total_chars": 1}  # fmt: skip
    many = gzip.compress(json.dumps({"records": [tiny] * 501}, separators=(",", ":")).encode())
    res = send(lab, [], content=many, headers={"Content-Encoding": "gzip"})
    assert res.status_code == 400 and "500" in res.json()["detail"]
    assert send(lab, [_paste()], headers={"Content-Type": "text/plain"}).status_code == 415
    assert spooled(lab) == ""


def test_records_dated_far_ahead_are_refused(lab: dict[str, Any]) -> None:
    ahead = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    res = send(lab, [_paste(), _paste(time=ahead)])
    assert res.status_code == 200 and res.json() == {"accepted": 1, "refused": 1}
    assert spooled(lab).count("\n") == 1
    assert "dated more than a day ahead" in _tokens(lab)[0]["last_error"]


def test_the_host_check_is_the_apps_own(tmp_path: Path) -> None:
    """On a loopback bind only local host names are answered (DNS rebinding), here too."""
    env = {"APP__PATHS__DATA_DIR": str(tmp_path / "data"), "APP__SERVER__HOST": "127.0.0.1"}
    app = create_app(load_config(Path("missing.yaml"), env))
    far = TestClient(app, base_url="http://rebind.example.com")
    assert far.post(PATH, json={"records": []}).status_code == 421
    near = TestClient(app, base_url="http://127.0.0.1")
    assert near.post(PATH, json={"records": []}).status_code == 401


def test_browser_posts_leave_the_page_cache(lab: dict[str, Any]) -> None:
    """A fleet posting every 5 minutes must not keep every page uncached; the records are
    only spooled, and the lake changes when ingest reads them."""
    cache = lab["app"].state.page_cache
    cache.put("probe", 1)
    assert send(lab, [_paste()]).status_code == 200
    assert cache.get("probe") == 1
    res = lab["admin"].put("/api/ai/watch", json={"enabled": False}, headers=lab["h"])
    assert res.status_code == 200  # other writes still clear it
    assert cache.get("probe") is None


def test_an_unknown_kind_is_refused_without_its_value(lab: dict[str, Any]) -> None:
    res = send(lab, [_rec(kind="typed: my secret words", count=1)])
    assert res.status_code == 400 and "secret" not in res.text
    error = _tokens(lab)[0]["last_error"]
    assert error.startswith("Refused: records.0") and "secret" not in error


def test_send_a_test_record_uses_the_tokens_own_receiver(lab: dict[str, Any]) -> None:
    url = f"/api/sources/web/otlp-tokens/{lab['token_id']}/test"
    res = lab["admin"].post(url, headers=lab["h"])
    assert res.status_code == 200 and res.json()["ok"] is True, res.text
    assert '"host":"server-test.invalid"' in spooled(lab) and '"account"' not in spooled(lab)
    assert _tokens(lab)[0]["last_error"] is None


def test_unknown_tokens_refused_here_stay_off_the_claude_plugins_page(lab: dict[str, Any]) -> None:
    fake = "rmt_" + "y" * 40
    assert send(lab, [_paste()], token=fake).status_code == 401
    assert lab["admin"].get("/api/plugins").json()["unknown_tokens"] == []
    assert lab["app"].state.otlp_tokens.unknown("browser")[0].prefix == fake[:8]


def test_the_extensions_own_request_is_accepted(lab: dict[str, Any]) -> None:
    """The body the extension's Node test checks it sends (extension/tests), posted as is."""
    body = Path(__file__).resolve().parents[3] / "extension" / "tests" / "request-body.json"
    res = send(lab, [], content=body.read_bytes(), headers={"Origin": ORIGIN})
    assert res.status_code == 200, res.text
    assert res.json() == {"accepted": 5, "refused": 0}
    lines = [json.loads(x) for x in spooled(lab).splitlines()]
    assert [x["event"] for x in lines] == [f"browser.{k}" for k in
                                           ("prompt", "paste", "upload", "visit", "paste")]  # fmt: skip
    assert lines[2]["files"] == [{"name": "q3-plan.pdf", "type": "pdf", "size": 48213},
                                 {"name": "notes.docx", "type": "docx", "size": 12040}]  # fmt: skip
