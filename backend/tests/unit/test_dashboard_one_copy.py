"""The Dashboard modules keep one copy of the event's host, its time (`drill.TS`, which
`auth_facts` imports), the VPN templates, and the Microsoft 365 audit templates (code
health, 2026-12-04). Each text below is what the
pages' SQL held when the copies were merged, so a wrong import or a changed constant fails
here."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.enrich.geoip import GeoInfo
from app.enrich.networks import Places
from app.search import dashboard, dashboard_sections, m365
from app.search.dashboard import INVOLVED_SQL, _attacks_on, changes_drill

HOST = "coalesce(nullif(device_hostname, ''), nullif(dst_endpoint_hostname, ''))"
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)
START = NOW - timedelta(hours=24)
PLACES = Places(("US",), (), False, None)


def _geo(ips: list[str]) -> dict[str, GeoInfo]:
    return {ip: GeoInfo("DE", "Germany", None, None) for ip in ips}


def test_attacks_drills_name_the_host_and_the_vpn_templates() -> None:
    rows: dict[str, list[list[Any]]] = {
        "fail_by_ip": [["8.8.8.8", 3, 0]],
        "fail_detail": [
            ["source", "ssh", None, 0],
            ["host", "web-1", START.isoformat(), 2],
            ["host", "(no host)", START.isoformat(), 1],
        ],
        "vpn_by_ip": [["8.8.4.4", 2, 1]],
    }
    asked: list[tuple[str, list[str]]] = []

    def fact(name: str, sources: list[str], **extra: Any) -> list[list[Any]]:
        asked.append((name, sources))
        return rows[name]

    a = _attacks_on(
        fact, ["ssh"], ["gp"], PLACES, _geo, [START], {}, START, START - timedelta(hours=24), []
    )
    assert a is not None and a.has_vpn and ("vpn_by_ip", ["gp"]) in asked
    by = {s.label: s.drill or "" for s in a.by_host}
    assert f"  AND {HOST} = 'web-1'\n" in by["web-1"]
    assert f"  AND {HOST} IS NULL\n" in by["(no host)"]
    assert a.vpn_outside is not None and (a.vpn_outside.value, a.vpn_outside.before) == (2, 1)
    drill = a.vpn_outside.drill or ""
    assert "list_contains(['paloalto_globalprotect', 'openvpn_server'], template_id)" in drill


def test_sections_take_vpn_sources_by_the_same_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, list[str]] = {}

    def attacks(run: Any, auth: list[str], vpn: list[str], *rest: Any) -> None:
        seen.update(auth=auth, vpn=vpn)

    monkeypatch.setattr(dashboard, "_attacks", attacks)
    monkeypatch.setattr(dashboard_sections, "first_events", lambda run, sources: {})
    sources = [
        ("gp", "file", "paloalto_globalprotect"),
        ("ovpn", "file", "openvpn_server"),
        ("ssh", "file", "linux_sshd"),
        ("entra", "m365", None),
    ]
    dashboard_sections.sections(
        None,  # type: ignore[arg-type]  # no query runs: the section is replaced
        None,  # type: ignore[arg-type]  # no rule is read: only Attacks is asked for
        None,
        sources,
        PLACES,
        _geo,
        "24h",
        NOW,
        parts=("attacks",),
    )
    assert seen == {"auth": ["gp", "ovpn", "ssh"], "vpn": ["gp", "ovpn"]}


def test_detections_and_identity_sql_keep_their_texts() -> None:
    assert INVOLVED_SQL == (
        "\nSELECT event_id, nullif(trim(actor_user_name), '') AS who, "
        f"{HOST} AS host FROM events\nWHERE event_id IN (SELECT unnest($ids))\nLIMIT 100000"
    )
    assert "  SELECT coalesce(time, time_observed) AS ts, " in changes_drill()
    audit = "template_id IN ('m365_directory_audit', 'm365_management_activity')"
    assert f"  FROM events\n  WHERE {audit}\n" in changes_drill("role grant")
    assert m365.REGISTRATIONS.startswith(f"{audit}\n  AND (")
