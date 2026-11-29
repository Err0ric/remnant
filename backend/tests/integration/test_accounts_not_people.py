"""Machine, service, and built-in accounts are not people (owner, 2026-11-27; D292).

`CORP\\DC01$`, `NT AUTHORITY\\SYSTEM`, and `ANONYMOUS LOGON` sign in on every Windows
machine. They are left out of the People & devices Users list and its total (shown under
the Accounts filter instead), and on the AI pages their rows name no one: they count for
their machine, on the Dashboard's AI Watch tiles, AI usage, the Inventory, the address
page, and each number's Logs query."""

import json
import uuid
from typing import Any

import pytest

from app.ingest.writer import LakeWriter
from app.search.identity import named_person
from tests.integration.test_ai_activity import _now, lab  # noqa: F401  # fixtures
from tests.integration.test_ai_activity import _write as _lake
from tests.integration.test_ai_copilot import _copilot
from tests.integration.test_people_one_key import _event, _mcp, two  # noqa: F401  # fixture

ACCOUNTS = ["CORP\\DC01$", "NT AUTHORITY\\SYSTEM", "ANONYMOUS LOGON"]
KERBEROS = "WS01$@CORP.EXAMPLE"  # a machine account as a service ticket (4769) names it
PEOPLE = ["bob", "carol", "dave"]
Q = {"start": "2026-10-10T00:00:00Z"}
# The fixture alone has one device with no person: its DNS rows name only an address.
BASE_DEVICES = 1


def _logon(who: str, minutes: int) -> dict[str, Any]:
    """A successful Windows logon by `who` on dc01 from 10.0.0.9."""
    return _event(
        "proxy", who, minutes, template_id="windows_nxlog_json", class_uid=3002, status_id=1,
        activity_id=1, device_hostname="dc01", src_endpoint_ip="10.0.0.9",
    )  # fmt: skip


def _web(who: str, n: int) -> dict[str, Any]:
    """A firewall row: `who` (its User-ID) used ChatGPT from its own machine."""
    return _event(
        "proxy", who, 50 + n, template_id="paloalto_threat", class_uid=4002, message="web",
        dst_endpoint_hostname="chatgpt.com", src_endpoint_ip=f"10.0.0.{70 + n}",
        src_endpoint_hostname=f"ws-{70 + n}",
    )  # fmt: skip


def _write(two: dict[str, Any], rows: list[dict[str, Any]]) -> None:  # noqa: F811
    LakeWriter(two["app"].state.engine._lake).write(rows)
    two["app"].state.page_cache.clear()


def test_they_are_not_users_on_people_and_devices(two: dict[str, Any]) -> None:  # noqa: F811
    others = ["svc_backup", "Administrator"]
    _write(two, [_logon(w, i) for i, w in enumerate(["erin", *ACCOUNTS, KERBEROS, *others])])
    risk = two["admin"].get("/api/entities/risk", params=Q).json()
    users = {r["value"] for r in risk["users"]}
    accounts = {r["value"] for r in risk["accounts"]}
    assert accounts == {
        "dc01$", "system", "anonymous logon", "ws01$@corp.example", "svc_backup", "administrator",
    }  # fmt: skip
    assert "erin" in users and not users & accounts
    assert risk["accounts_total"] == 6 and risk["users_total"] == len(users)
    assert not any(named_person(n) for r in risk["accounts"] for n in r["names"])
    # Ranked and opened as a user is: the same row, with its events and its Logs query.
    system = next(r for r in risk["accounts"] if r["value"] == "system")
    assert system["kind"] == "user" and system["events"] == 1 and system["search_sql"]


def test_a_link_to_a_person_makes_the_name_theirs(two: dict[str, Any]) -> None:  # noqa: F811
    """An administrator who signs in as Administrator and is linked in Identities is one
    person, with both names; the name is no account on its own row."""
    link = {"alias": "administrator", "person": "erin"}
    assert (
        two["admin"].put("/api/identities/aliases", json=link, headers=two["h"]).status_code == 200
    )
    _write(two, [_logon("erin", 0), _logon("Administrator", 1)])
    risk = two["admin"].get("/api/entities/risk", params=Q).json()
    erin = next(r for r in risk["users"] if r["value"] == "erin")
    assert erin["names"] == ["Administrator", "erin"] and risk["accounts"] == []


def test_a_linked_name_seen_alone_is_still_the_person(two: dict[str, Any]) -> None:  # noqa: F811
    """Only the Administrator sign-in is in range: the row is erin's, by the link."""
    link = {"alias": "administrator", "person": "erin"}
    assert (
        two["admin"].put("/api/identities/aliases", json=link, headers=two["h"]).status_code == 200
    )
    _write(two, [_logon("Administrator", 1)])
    risk = two["admin"].get("/api/entities/risk", params=Q).json()
    erin = next(r for r in risk["users"] if r["value"] == "erin")
    assert erin["names"] == ["Administrator"] and risk["accounts"] == []


def test_busy_accounts_do_not_push_people_out_of_the_names_read(
    two: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the busiest names are read. People and accounts are cut apart, so six busy
    machine accounts leave erin's one sign-in in Users, and the accounts' own count says
    it is a lower bound."""
    machines = [f"CORP\\WS{i:02d}$" for i in range(6)]
    rows = [_logon(m, 10 * i + j) for i, m in enumerate(machines) for j in range(5)]
    _write(two, [_logon("erin", 0), *rows])
    monkeypatch.setattr("app.search.entity_signals.SEEN_PER_KIND", 5)
    risk = two["admin"].get("/api/entities/risk", params=Q).json()
    assert "erin" in {r["value"] for r in risk["users"]}
    assert risk["accounts_total"] == 5 and risk["accounts_total_at_least"] is True
    assert risk["users_total_at_least"] is False


def _ai(two: dict[str, Any]) -> dict[str, Any]:  # noqa: F811
    a, h = two["admin"], two["h"]
    act = a.get("/api/ai/activity", params={"days": 1}).json()
    summary = a.get("/api/ai/watch/summary", params={"days": 1}).json()
    card = next(c for c in summary["cards"] if c["key"] == "people")
    sql = card["drill"].replace("{from}", summary["start"]).replace("{to}", summary["end"])
    drill = a.post("/api/query", json={"sql": sql, "range": "all"}, headers=h)
    assert drill.status_code == 200, drill.text
    inv = {(i["type"], i["key"]): i for i in a.get("/api/ai/inventory").json()["items"]}
    address = a.get("/api/addresses/10.0.0.70/sections/ai").json()
    graph = a.get("/api/entities/graph", params={"mode": "ai", **Q}).json()
    return {
        # The address page's AI services for the first new name's address, and the
        # People lane of the AI flow (names in lower case).
        "address": [
            dict(zip(address["columns"], r, strict=True))["people"] for r in address["rows"]
        ],
        "lane": {c["label"].lower() for c in graph["cards"] if c["lane"] == 0},
        "day": next(d["people"] for d in act["days"] if d["day"] == "2026-10-10"),
        "donut": {s["service_id"]: s for s in act["services"]}["chatgpt"]["people"],
        "card": card["value"],
        "devices": card["devices"] or 0,
        "top": {t["service_id"]: t["people"] for t in summary["top"]}["chatgpt"],
        "drill": len(drill.json()["rows"]),
        "inventory": inv[("service", "chatgpt")]["people"],
    }


@pytest.mark.parametrize("names", [PEOPLE, ACCOUNTS], ids=["people", "accounts"])
def test_ai_pages_count_them_as_devices(two: dict[str, Any], names: list[str]) -> None:  # noqa: F811
    """Three more names use ChatGPT, each from its own machine. Three people add three to
    every people count and no device; three accounts add no one and three devices. The
    fixture alone has two people (alice, alice@example.com; a.doe is alice)."""
    _write(two, [_web(w, i) for i, w in enumerate(names)])
    got = _ai(two)
    people = 5 if names is PEOPLE else 2
    counts = ("day", "donut", "card", "top", "drill", "inventory")
    assert {k: got[k] for k in counts} == dict.fromkeys(counts, people)
    assert got["devices"] == BASE_DEVICES + (0 if names is PEOPLE else 3)
    assert got["address"] == ([1] if names is PEOPLE else [0])
    logged = {n.lower() for n in names}
    # The lane lists its busiest cards only: people are among them, accounts never.
    assert bool(got["lane"] & logged) is (names is PEOPLE)
    # A person's own page lists the service; an account's page lists none, since its use
    # is its machine's.
    page = two["admin"].get(f"/api/ai/people/{names[0]}/activity", params={"days": 1}).json()
    assert [s["service_id"] for s in page["services"]] == (["chatgpt"] if names is PEOPLE else [])


def test_a_name_with_a_trailing_space_is_the_same_account(two: dict[str, Any]) -> None:  # noqa: F811
    _write(two, [_web("DC01$ ", 0), _web(" NT AUTHORITY\\SYSTEM", 1)])
    got = _ai(two)
    assert got["card"] == got["drill"] == got["donut"] == 2
    assert got["devices"] == BASE_DEVICES + 2


def test_an_address_names_no_account_as_its_person(two: dict[str, Any]) -> None:  # noqa: F811
    """A service account's logon from an address does not make it the person there: use
    from that address stays a device's."""
    web = _event(
        "proxy", "", 55, actor_user_name=None, template_id="paloalto_traffic", class_uid=4001,
        dst_endpoint_hostname="chatgpt.com", src_endpoint_ip="10.0.0.9",
    )  # fmt: skip
    _write(two, [_logon("svc_backup", 0), web])
    got = _ai(two)
    assert got["card"] == got["drill"] == 2 and got["devices"] == BASE_DEVICES + 1


def test_use_under_a_machine_account_is_the_persons_who_had_the_address(
    two: dict[str, Any],  # noqa: F811
) -> None:
    """A firewall row named by a machine account is read as a row with no name: erin
    held its address (her logon), so the use is hers, as the same row unnamed would be.
    A machine account in its Kerberos form names no one either."""
    named = _event(
        "proxy", "CORP\\WS09$", 55, template_id="paloalto_traffic", class_uid=4001,
        dst_endpoint_hostname="chatgpt.com", src_endpoint_ip="10.0.0.9",
    )  # fmt: skip
    hosted = {**named, "event_id": str(uuid.uuid4()), "src_endpoint_hostname": "ws-9"}
    _write(two, [_logon("erin", 0), named, hosted, _web(KERBEROS, 1)])
    got = _ai(two)
    assert got["card"] == got["drill"] == got["donut"] == 3  # alice twice, and erin
    # The Kerberos-named row's machine; ws-9 is erin's, also on the row that names it.
    assert got["devices"] == BASE_DEVICES + 1


def test_a_hosts_or_an_addresss_own_page_keeps_every_name(two: dict[str, Any]) -> None:  # noqa: F811
    """Not changed, on purpose (D292, the owner's choice): the page of one host or one
    address lists every name that signed in there. A successful root sign-in from an
    outside address must stay on that address's page, so the accounts stay too."""
    root = _event(
        "proxy", "root", 30, template_id="linux_sshd", class_uid=3002, status_id=1,
        activity_id=1, device_hostname="dc01", src_endpoint_ip="203.0.113.9",
    )  # fmt: skip
    _write(two, [_logon(w, i) for i, w in enumerate(["erin", *ACCOUNTS])] + [root])
    a = two["admin"]
    host = a.get("/api/entities/summary", params={"kind": "host", "value": "dc01", **Q}).json()
    assert host["users"] == 5
    ip = a.get("/api/entities/summary", params={"kind": "ip", "value": "203.0.113.9", **Q}).json()
    assert ip["users"] == 1 and [t["value"] for t in ip["targets"] if t["kind"] == "user"] == [
        "root"
    ]


def test_the_ai_flow_of_a_person_has_the_rows_read_as_theirs(two: dict[str, Any]) -> None:  # noqa: F811
    """erin held 10.0.0.9; a firewall row from it named by a machine account is hers on
    her AI services, so her AI flow shows it too (the same rows, read the same way)."""
    named = _event(
        "proxy", "CORP\\WS09$", 55, template_id="paloalto_traffic", class_uid=4001,
        dst_endpoint_hostname="chatgpt.com", src_endpoint_ip="10.0.0.9",
        src_endpoint_hostname="ws-9",  # with its machine named: the address is still asked
    )  # fmt: skip
    _write(two, [_logon("erin", 0), named])
    a = two["admin"]
    page = a.get("/api/ai/people/erin/activity", params={"days": 1}).json()
    assert [s["service_id"] for s in page["services"]] == ["chatgpt"]
    q = {"mode": "ai", "kind": "user", "value": "erin", **Q}
    cards = a.get("/api/entities/graph", params=q).json()["cards"]
    assert any(c["id"].endswith("svc:chatgpt") for c in cards)


def test_ai_watchs_check_names_the_machine_not_the_account(two: dict[str, Any]) -> None:  # noqa: F811
    """AI Watch's own check reads new network rows itself: a first sighting under a machine
    account is its machine's, as on the pages."""
    app, a, h = two["app"], two["admin"], two["h"]
    app.state.ai_watch._clock = lambda: _event("proxy", "x", -24 * 60)["time"]  # before the data
    res = a.put("/api/ai/watch", json={"enabled": True, "include_unreviewed": True}, headers=h)
    assert res.status_code == 200, res.text
    _write(two, [_web("CORP\\DC01$", 0), _web("bob", 1)])
    app.state.ai_watch.tick()
    with app.state.meta.connect() as con:
        rows = con.execute("SELECT detail FROM audit_log WHERE action = 'ai.sighting'").fetchall()
    items = " ".join(i for r in rows for i in json.loads(r[0])["items"])
    assert "DC01$" not in items and "ws-70" in items and "bob" in items


def test_what_is_counted_as_before_on_the_ai_pages(two: dict[str, Any]) -> None:  # noqa: F811
    """Not changed, on purpose (D292): the owner of an MCP server is the operating system
    account that ran the tool, and a Copilot conversation's account is a signed-in
    Microsoft 365 account. Both count as before, `root` and `admin@example.com` included."""
    before = {
        (i["type"], i["key"]): i for i in two["admin"].get("/api/ai/inventory").json()["items"]
    }
    _write(two, [_mcp("root", 20)])
    _lake(two["app"], "m365_management_activity",
          [_copilot("2026-10-10T09:40:00", "admin@example.com", "Word", "t-9")], "m365")  # fmt: skip
    two["app"].state.page_cache.clear()
    inv = {(i["type"], i["key"]): i for i in two["admin"].get("/api/ai/inventory").json()["items"]}
    for key in (("mcp", "paste-share"), ("service", "microsoft_copilot")):
        assert inv[key]["people"] == before[key]["people"] + 1
