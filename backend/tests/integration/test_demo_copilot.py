"""The demo's Copilot conversations (owner, 2026-11-22): synthetic records from
`generate.py`, served by `scripts/demo/m365_fake.py` through the real Microsoft 365
connector, land on AI usage Activity; the same records from a file are still refused."""

import sys
from pathlib import Path
from typing import Any

from tests.integration.test_api_connectors import NOW, add, lab, m365_body, rows  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "demo"))
import generate  # the demo's own scripts
import m365_fake


def test_demo_copilot_goes_through_the_connector_only(
    lab: dict[str, Any],  # noqa: F811
    tmp_path: Path,
    pin_now: Any,
) -> None:
    pin_now(NOW)
    generate.generate(tmp_path / "logs", end=NOW)
    records = tmp_path / "logs" / "m365_connector" / "copilot.jsonl"
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "demo.log").write_text(records.read_text("utf-8"), "utf-8")
    lab["app"].state.ingest.api_transport = m365_fake.transport(records)
    body = m365_body(content_types=["Audit.General"], graph=[], backfill_hours=168)
    assert add(lab, body | {"source_id": "m365_copilot"}).status_code == 201
    file = {"source_id": "copy", "format": "json", "path": str(copy), "glob": "*.log"}
    assert add(lab, file | {"template_id": "m365_management_activity"}).status_code == 201
    lab["app"].state.ingest.run_once()

    got = lab["admin"].get("/api/ai/activity", params={"days": 7}).json()["rows"]
    conversations = {(r["person"], r["app_host"]) for r in got if r["kind"] == "copilot"}
    assert conversations == {
        ("alice@example.com", "Word"),
        ("bob@example.com", "Teams"),
        ("carol@example.com", "Outlook"),
    }
    sql = "SELECT source_id, parse_status, count(*) FROM events GROUP BY 1, 2 ORDER BY 1"
    assert rows(lab, sql) == [["copy", "failed", 9], ["m365_copilot", "ok", 9]]


def test_install_points_the_servers_app_at_the_fake(tmp_path: Path, monkeypatch: Any) -> None:
    """What `make demo` and the bench build run: every app `app.main.create_app` makes (as
    `app.main.run` calls it) reads Microsoft 365 from the fake, and the Microsoft names
    resolve to a documentation address with no lookup, so nothing reaches Microsoft."""
    import ipaddress
    from types import SimpleNamespace

    import app.core.egress as net
    import app.main as main

    made = SimpleNamespace(state=SimpleNamespace(ingest=SimpleNamespace(api_transport=None)))
    monkeypatch.setattr(main, "create_app", lambda *a, **k: made)  # restored after the test
    monkeypatch.setattr(net, "_resolve", lambda host, port: ["looked up"])
    records = tmp_path / "copilot.jsonl"
    records.write_text("", "utf-8")
    m365_fake.install(records)
    assert main.create_app() is made
    assert isinstance(made.state.ingest.api_transport, m365_fake.httpx.MockTransport)
    for host in (m365_fake.LOGIN, m365_fake.MANAGE, m365_fake.GRAPH):
        assert net._resolve(host, 443) == [ipaddress.ip_address(m365_fake.ADDRESS)]
    assert net._resolve("example.com", 443) == ["looked up"]
    # The server's own entry still calls the module's create_app, so the wrap applies.
    import inspect

    assert "create_app(config)" in inspect.getsource(main.run)
    assert "_resolve(host, port)" in inspect.getsource(net)
