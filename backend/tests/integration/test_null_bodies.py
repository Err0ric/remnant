"""A null in a PATCH or PUT body is refused or means what the route documents; it is never
a server error. Found on `PATCH /api/sources/{id}`, where a null-only body passed the
body's own check, changed nothing, and ended in a 500."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import routing
from fastapi.testclient import TestClient

from app.core.config import load_config
from app.enrich.feeds import FEEDS
from app.main import create_app

LINE = "<38>Oct  9 21:00:00 db-01 sshd[1]: Failed password for mallory from 10.20.2.15 port 2\n"
SEARCH = {
    "id": "failed_ssh",
    "name": "Failed SSH",
    "sql": "SELECT count(*) AS n FROM events WHERE time BETWEEN {{start}} AND {{end}}",
    "visibility": "shared",
}
SCHEDULE = {"kind": "search", "target_id": "failed_ssh", "cron": "daily", "lookback_minutes": 1440}
PROVIDER = {"name": "Local", "base_url": "http://10.0.0.5:11434/v1", "model": "qwen2.5:7b"}
TARGET = {"name": "Relay", "kind": "webhook", "url": "http://127.0.0.1:9/hook"}


@pytest.fixture
def lab(tmp_path: Path) -> dict[str, Any]:
    """An install with an administrator, a file source `lin`, and a push source `push`."""
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "auth.log").write_text(LINE)
    env = {"APP__PATHS__DATA_DIR": str(tmp_path / "data"), "APP__PATHS__ALLOWED_ROOTS": str(logs)}
    app = create_app(load_config(Path("missing.yaml"), env))
    c = TestClient(app, raise_server_exceptions=False)
    token = app.state.auth.setup_url("127.0.0.1", 8080).split("/setup#", 1)[1].split()[0]
    account = {"token": token, "username": "alice", "password": "correct horse battery"}
    c.headers["X-CSRF-Token"] = c.post("/api/setup", json=account).json()["csrf_token"]
    _made(c, "/api/sources", {"source_id": "lin", "format": "syslog", "path": str(logs)})
    _made(c, "/api/sources", {"source_id": "push", "format": "json", "kind": "otlp"})
    return {"app": app, "c": c}


def _made(c: TestClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
    res = c.post(path, json=body)
    assert res.status_code == 201, (path, res.text)
    out: dict[str, Any] = res.json()
    return out


# Field: (the source to try it on, a real value, what null answers). Null has a meaning for
# two fields: the generic parser (ADR-0012), and "Quiet is normal" off (D260).
SOURCE_FIELDS: dict[str, tuple[str, Any, int]] = {
    "classification": ("push", "cloud_allowed", 422),
    "template_id": ("lin", "linux_sshd", 200),
    "otlp_keep_content": ("push", True, 422),
    "loki_label_map": ("push", {"hostname": ["host"]}, 422),
    "timezone": ("lin", "Europe/Berlin", 422),
    "retention_days": ("lin", 30, 422),
    "quiet_ok_days": ("push", 7, 200),
    "connector": ("push", {"query": "{}"}, 422),
}


def test_source_patch_answers_null_for_every_field(lab: dict[str, Any]) -> None:
    c: TestClient = lab["c"]
    from app.api.sources import SourcePatch

    assert set(SOURCE_FIELDS) == set(SourcePatch.model_fields)  # a new field gets a row here
    for name, (sid, value, answer) in SOURCE_FIELDS.items():
        url = f"/api/sources/{sid}"
        if answer == 200:  # set it, so that null has something to clear
            assert c.patch(url, json={name: value}).status_code == 200, name
        # Another field's real change beside the null: retention, or the zone for retention.
        other = {"timezone": "Asia/Tokyo"} if name == "retention_days" else {"retention_days": 45}
        before = c.patch(url, json={k: _other(v) for k, v in other.items()}).json()
        alone = c.patch(url, json={name: None})
        assert alone.status_code == answer, (name, alone.text)
        beside = c.patch(url, json={name: None, **other})
        assert beside.status_code == answer, (name, beside.text)
        (after,) = (s for s in c.get("/api/sources").json() if s["source_id"] == sid)
        (key,) = other
        if answer == 200:
            assert after[name] is None and after[key] == other[key], name
        else:  # refused whole: the change beside the null was not made
            assert name in alone.json()["detail"][0]["msg"], alone.text
            assert after[key] == before[key] != other[key], name


def _other(value: Any) -> Any:
    """A starting value that differs from the one the test then sends."""
    return "UTC" if isinstance(value, str) else 60


def _routes(found: list[Any]) -> Iterator[Any]:
    for r in found:
        if isinstance(r, routing._IncludedRouter):
            yield from _routes(r.effective_candidates())
        elif isinstance(r, routing._EffectiveRouteContext):
            if isinstance(r.original_route, routing.APIRoute):
                yield r
        elif isinstance(r, routing.APIRoute):
            yield r


# The fields a body cannot go without, so that a null in another field reaches the route.
REQUIRED: dict[str, dict[str, Any]] = {
    "/api/ai/mcp-rules": {"pattern": "example-server"},
    "/api/ai/watch": {"enabled": False},
    "/api/identities/aliases": {"alias": "bob@example.com"},
    "/api/searches/{search_id}": SEARCH,
}


def test_no_patch_or_put_body_answers_null_with_a_server_error(lab: dict[str, Any]) -> None:
    """Every PATCH and PUT route with a JSON body, each field null in turn, on objects that
    exist. A path parameter this test has no object for fails it: add one below."""
    c: TestClient = lab["c"]
    _made(c, "/api/searches", SEARCH)
    draft = {"template_id": "my_parser", "sample": {"kind": "pasted", "text": LINE}}
    ids = {
        "source_id": "lin",
        "search_id": "failed_ssh",
        "feed_id": next(f for f, spec in FEEDS.items() if spec.needs_key),
        "service_id": lab["app"].state.ai_catalog.services()[0].id,
        "target_id": _made(c, "/api/alert-targets", TARGET)["target_id"],
        "dashboard_id": _made(c, "/api/dashboards", {"name": "Mine"})["dashboard_id"],
        "group_id": _made(c, "/api/groups", {"name": "Linux"})["group_id"],
        "provider_id": _made(c, "/api/providers", PROVIDER)["provider_id"],
        "user_id": _made(c, "/api/users", {"username": "bob", "role": "analyst"})["user"][
            "user_id"
        ],
        "schedule_id": _made(c, "/api/schedules", SCHEDULE)["schedule_id"],
        "template_id": _made(c, "/api/templates/drafts", draft)["template_id"],
        "device_id": "none",  # its body has no field that takes null
    }
    tried, errors = 0, []
    for r in _routes(lab["app"].routes):
        for method in sorted((r.methods or set()) & {"PATCH", "PUT"}):
            if not r.dependant.body_params:
                continue
            model = r.dependant.body_params[0].field_info.annotation
            path = re.sub(r"\{(\w+)\}", lambda m: ids[m.group(1)], r.path)
            for name in model.model_fields:
                body = {**REQUIRED.get(r.path, {}), name: None}
                res = c.request(method, path, json=body)
                tried += 1
                if res.status_code >= 500:
                    errors.append(f"{method} {r.path} {name}: {res.status_code}")
                elif res.status_code == 422 and all(
                    e["type"] == "missing" for e in res.json()["detail"]
                ):  # the null was accepted and never reached the route: add a REQUIRED row
                    errors.append(f"{method} {r.path} {name}: not reached")
    assert tried > 100 and errors == []
