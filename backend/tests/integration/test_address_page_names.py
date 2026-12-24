"""The address page names no person without View people in AI usage (owner, 2026-12-06).

Its summary ("What it did", "Users tried"), its DHCP and VPN history, and the card of How
it connects leave names out for a viewer without the permission; the counts, machines,
kinds, and times read the same for every viewer. bob, an analyst in ana's group granted
the permission, and the administrator, who always has it, see the names as before. "Who had this address" is
`test_addresses.test_the_lookup_names_people_only_with_view_people_in_ai_usage` (G6).
"""

import json
from pathlib import Path
from typing import Any

import pytest

from app.search.address_page import Section, hide_people
from tests.integration.test_addresses import add_source
from tests.integration.test_addresses import lab as address_lab  # noqa: F401  # fixture
from tests.integration.test_ai_usage import lab as ai_lab  # noqa: F401  # fixture
from tests.integration.test_example_searches import _gp

IP = "10.20.1.6"  # bob's logon on WS-0042 (test_addresses), dave's VPN tunnel here
RANGE = {"start": "2026-10-09T00:00:00Z", "end": "2026-10-10T12:00:00Z"}
PEOPLE = ("bob", "dave")


@pytest.fixture
def lab(address_lab: dict[str, Any], tmp_path: Path) -> dict[str, Any]:  # noqa: F811  # fixture
    """ana (analyst, without View people) and bob (analyst, with it) read the logon,
    User-ID, and GlobalProtect sources that name the people who had the address."""
    tunnel = _gp("10:30:00", "gateway-connected", "dave", "LAPTOP-D", IP)
    tunnel = tunnel.replace("Oct  9", "Oct 10").replace("2026/10/09", "2026/10/10")
    add_source(address_lab, tmp_path, "gp", "paloalto_globalprotect", [tunnel])
    admin, h = address_lab["admin"], address_lab["h"]
    body = {"source_ids": ["userid", "dc_logons", "gp"]}
    res = admin.put(f"/api/groups/{address_lab['gid']}/sources", json=body, headers=h)
    assert res.status_code == 200
    grant = {"view_ai_people": True}
    res = admin.patch(f"/api/users/{address_lab['ids']['bob']}", json=grant, headers=h)
    assert res.status_code == 200, res.text
    return address_lab


def _summary(client: Any, ip: str = IP) -> dict[str, Any]:
    res = client.get("/api/entities/summary", params={"kind": "ip", "value": ip, **RANGE})
    assert res.status_code == 200, res.text
    out: dict[str, Any] = res.json()
    return out


def test_what_it_did_names_no_user_without_view_people(lab: dict[str, Any]) -> None:
    named, hidden = _summary(lab["bob"]), _summary(lab["ana"])
    assert "bob" in {a["user"] for a in named["activities"]}
    assert "bob" in {a["user"] for a in _summary(lab["admin"])["activities"]}
    assert named["names_hidden"] is False
    assert hidden["names_hidden"] is True
    assert all(a["user"] is None for a in hidden["activities"])
    # Rows by different users are one row: every event is still counted, once.
    assert sum(a["events"] for a in hidden["activities"]) == sum(
        a["events"] for a in named["activities"]
    )
    # Each row's events in Logs, with no name written in.
    for a in hidden["activities"]:
        assert not any(p in a["search_sql"].lower() for p in PEOPLE), a["search_sql"]


def test_users_tried_lists_no_name_without_view_people(lab: dict[str, Any]) -> None:
    named, hidden = _summary(lab["bob"]), _summary(lab["ana"])
    assert "bob" in {t["value"] for t in named["targets"] if t["kind"] == "user"}
    admin = _summary(lab["admin"])
    assert "bob" in {t["value"] for t in admin["targets"] if t["kind"] == "user"}
    assert [t for t in hidden["targets"] if t["kind"] == "user"] == []
    # The numbers are the same for every viewer who reads the same sources.
    assert hidden["users"] > 0
    for key in ("users", "sign_ins", "succeeded", "failed", "hosts", "events"):
        assert hidden[key] == named[key], key
    hosts = [t for t in named["targets"] if t["kind"] == "host"]
    assert [t for t in hidden["targets"] if t["kind"] == "host"] == hosts


def test_a_record_line_says_no_user_without_view_people(lab: dict[str, Any]) -> None:
    """carol's User-ID record on 10.20.1.5 reads as a summary of its fields: the user is one."""
    named, hidden = _summary(lab["admin"], "10.20.1.5"), _summary(lab["ana"], "10.20.1.5")
    assert any("carol" in a["example"] for a in named["activities"])
    assert hidden["names_hidden"] is True
    assert not any("carol" in a["example"] for a in hidden["activities"])


def test_an_address_with_no_names_reads_the_same_for_every_viewer(lab: dict[str, Any]) -> None:
    """Nothing to hide: no notice, the same answer (G2's `mask_person` keeps a row with no
    person as it is)."""
    admin, h = lab["admin"], lab["h"]
    body = {"source_ids": ["dns"]}
    assert admin.put(f"/api/groups/{lab['gid']}/sources", json=body, headers=h).status_code == 200
    params = {"kind": "ip", "value": "10.20.1.5", "start": RANGE["start"]}
    hidden = lab["ana"].get("/api/entities/summary", params=params).json()
    assert hidden["events"] and hidden["names_hidden"] is False
    assert not any(a["user"] for a in hidden["activities"])


def _dhcp(client: Any) -> dict[str, Any]:
    res = client.get(f"/api/addresses/{IP}/sections/dhcp", params=RANGE)
    assert res.status_code == 200, res.text
    out: dict[str, Any] = res.json()
    return out


def test_vpn_history_names_no_person_without_view_people(lab: dict[str, Any]) -> None:
    named, hidden = _dhcp(lab["admin"]), _dhcp(lab["ana"])
    col = named["columns"].index("person")
    assert [r[col] for r in named["rows"]] == ["dave"] and named["masked"] is False
    assert [r[col] for r in hidden["rows"]] == ["Hidden"] and hidden["masked"] is True
    assert "dave" not in json.dumps(hidden).lower()
    # The tunnel itself, its laptop and times, and the count, as for every viewer.
    keep = [[v for i, v in enumerate(r) if i != col] for r in named["rows"]]
    assert [[v for i, v in enumerate(r) if i != col] for r in hidden["rows"]] == keep
    assert hidden["count"] == named["count"] == 1


def test_other_sections_are_unchanged_without_view_people(lab: dict[str, Any]) -> None:
    """No section but the DHCP and VPN history has a person column: no notice anywhere."""
    for name in ("dns", "access", "ai"):
        res = lab["ana"].get(f"/api/addresses/{IP}/sections/{name}", params=RANGE)
        assert res.status_code == 200, res.text
        assert res.json()["masked"] is False, name


def _root(client: Any) -> str:
    params = {"mode": "entity", "kind": "ip", "value": IP, **RANGE}
    res = client.get("/api/entities/graph", params=params)
    assert res.status_code == 200, res.text
    root = next(c for c in res.json()["cards"] if c["lane"] == 0)
    return str(root["sublabel"])


def test_how_it_connects_names_the_machine_only_without_view_people(lab: dict[str, Any]) -> None:
    named, hidden = _root(lab["admin"]), _root(lab["ana"])
    assert any(p in named for p in PEOPLE), named
    assert hidden.startswith("IP address") and not any(p in hidden.lower() for p in PEOPLE)
    # bob's logon names WS-0042: the machine stays, the person goes.
    machines = [x for x in named.split(" · ", 1)[1].split(", ") if x not in PEOPLE]
    assert machines == ["WS-0042"] and hidden == "IP address · WS-0042"


def test_an_empty_person_is_no_name_to_hide() -> None:
    """An empty or missing person stays as it is, with no notice; a name reads "Hidden"."""
    cols = ["kind", "device", "person"]
    empty = Section("dhcp", "paloalto/who_had_ip@1", "who_had_ip", "ok", 2, cols,
                    [["VPN tunnel", "LAPTOP-D", ""], ["DHCP lease", "ws-1", None]])  # fmt: skip
    assert hide_people(empty) is False
    assert empty.rows == [["VPN tunnel", "LAPTOP-D", ""], ["DHCP lease", "ws-1", None]]
    named = Section("dhcp", "paloalto/who_had_ip@1", "who_had_ip", "ok", 2, cols,
                    [["VPN tunnel", "LAPTOP-D", "dave"], ["VPN tunnel", "LAPTOP-E", ""]])  # fmt: skip
    assert hide_people(named) is True
    assert [r[2] for r in named.rows] == ["Hidden", ""]
