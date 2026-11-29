"""Loopback addresses are no address (owner, 2026-11-27; D293).

A local Windows logon reads `127.0.0.1` or `::1` as its source address. Those, `0.0.0.0`,
and `-` are left out of every list and count of addresses: the People & devices IP
addresses tab, a person's Addresses, an entity's address count, and the AI pages, where a
use row from one is no device. A private address beside them is still listed."""

import json
from typing import Any

import pytest

from app.search.entities import Match
from tests.integration.test_accounts_not_people import BASE_DEVICES, Q, _ai, _write
from tests.integration.test_ai_activity import _now, lab  # noqa: F401  # fixtures
from tests.integration.test_people_one_key import _event, two  # noqa: F401  # fixture

NONE = ["127.0.0.1", "::1", "0.0.0.0", "-"]
REAL = "10.0.0.9"


def _logon(ip: str, minutes: int) -> dict[str, Any]:
    """erin's successful Windows logon on dc01 from `ip`, each to its own destination: a
    row whose source is no address is not counted by its destination instead."""
    return _event(
        "proxy", "erin", minutes, template_id="windows_nxlog_json", class_uid=3002, status_id=1,
        activity_id=1, device_hostname="dc01", src_endpoint_ip=ip,
        dst_endpoint_ip=None if ip == REAL else f"10.0.9.{minutes}",
    )  # fmt: skip


def _web(ip: str, n: int, device: str | None = None) -> dict[str, Any]:
    """A firewall row naming only its source address: ChatGPT from `ip`."""
    return _event(
        "proxy", "", 55 + n, actor_user_name=None, template_id="paloalto_traffic",
        class_uid=4001, dst_endpoint_hostname="chatgpt.com", src_endpoint_ip=ip,
        device_hostname=device,
    )  # fmt: skip


@pytest.fixture
def logons(two: dict[str, Any]) -> list[dict[str, Any]]:  # noqa: F811
    rows = [_logon(ip, i) for i, ip in enumerate([REAL, *NONE])]
    _write(two, rows)
    return rows


def test_the_ip_addresses_tab_leaves_them_out(
    two: dict[str, Any],  # noqa: F811
    logons: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither the events seen nor a rule match on their logons makes them a row."""
    matches = [Match(str(r["event_id"]), "high", "Local logon") for r in logons]
    monkeypatch.setattr("app.search.entities.visible_matches", lambda *_: matches)
    risk = two["admin"].get("/api/entities/risk", params=Q).json()
    ips = {r["value"]: r for r in risk["ips"]}
    assert REAL in ips and not ips.keys() & set(NONE)
    assert ips[REAL]["high"] == 1
    # The host and the person keep every logon.
    assert next(r for r in risk["hosts"] if r["value"] == "dc01")["events"] == len(logons)


def test_a_persons_addresses_leave_them_out(
    two: dict[str, Any],  # noqa: F811
    logons: list[dict[str, Any]],
) -> None:
    page = two["admin"].get("/api/people/erin/hosts", params={"days": 30}).json()
    assert [a["value"] for a in page["addresses"]] == [REAL]
    assert [(h["value"], h["events"]) for h in page["hosts"]] == [("dc01", len(logons))]


@pytest.mark.parametrize(("kind", "value"), [("user", "erin"), ("host", "dc01")])
def test_the_address_count_leaves_them_out(
    two: dict[str, Any],  # noqa: F811
    logons: list[dict[str, Any]],
    kind: str,
    value: str,
) -> None:
    got = two["admin"].get("/api/entities/summary", params={"kind": kind, "value": value, **Q})
    assert got.status_code == 200, got.text
    assert got.json()["addresses"] == 1 and got.json()["events"] == len(logons)


def test_the_address_page_still_opens(two: dict[str, Any], logons: list[dict[str, Any]]) -> None:  # noqa: F811
    got = two["admin"].get("/api/entities/summary", params={"kind": "ip", "value": "::1", **Q})
    assert got.status_code == 200 and got.json()["events"] == 1


def test_ai_use_from_them_is_no_device(two: dict[str, Any]) -> None:  # noqa: F811
    """Use rows that name only one of them add no device; one from a private address with
    no one behind it is one device."""
    _write(two, [_web(ip, i) for i, ip in enumerate(NONE)] + [_web("10.0.0.77", 9)])
    assert _ai(two)["devices"] == BASE_DEVICES + 1


def test_they_take_no_place_among_the_busiest_addresses_read(
    two: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the busiest addresses are read. Loopback is left out before that cut, so it
    cannot push a real address out: with one address read, it is the real one."""
    _write(
        two, [_logon(REAL, i) for i in range(6)] + [_logon("127.0.0.1", 10 + i) for i in range(9)]
    )
    monkeypatch.setattr("app.search.entity_signals.SEEN_PER_KIND", 1)
    risk = two["admin"].get("/api/entities/risk", params=Q).json()
    assert [r["value"] for r in risk["ips"]] == [REAL]


def test_ai_watch_and_the_ai_flow_name_the_device(two: dict[str, Any]) -> None:  # noqa: F811
    """A use row from loopback on dns01 is dns01's: in AI Watch's first sighting (and its
    item names no address) and as the AI flow's card."""
    app, a, h = two["app"], two["admin"], two["h"]
    app.state.ai_watch._clock = lambda: _event("proxy", "x", -24 * 60)["time"]  # before the data
    res = a.put("/api/ai/watch", json={"enabled": True, "include_unreviewed": True}, headers=h)
    assert res.status_code == 200, res.text
    _write(two, [_web("127.0.0.1", 0, device="dns01")])
    app.state.ai_watch.tick()
    with app.state.meta.connect() as con:
        said = con.execute("SELECT detail FROM audit_log WHERE action = 'ai.sighting'").fetchall()
        items = con.execute("SELECT why, devices FROM alert_items").fetchall()
    text = " ".join(i for r in said for i in json.loads(r[0])["items"])
    assert "dns01" in text and "127.0.0.1" not in text
    assert not any("127.0.0.1" in f"{r[0]} {r[1]}" for r in items)
    cards = a.get("/api/entities/graph", params={"mode": "ai", **Q}).json()["cards"]
    lane = {c["label"] for c in cards if c["lane"] == 0}
    assert "dns01" in lane and "127.0.0.1" not in lane
