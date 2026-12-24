"""Who had an address at the time (ADR-0020 row 1): AI usage and the AI flow name the
person and machine behind DNS queries that carry only an address."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.ai.addresses import OBS_SQL, Span
from app.ai.usage import _use_ctes
from app.api import addresses as addresses_api
from app.engine.duckdb import QueryScope
from tests.integration.test_ai_usage import lab as ai_lab  # noqa: F401  # fixture
from tests.integration.test_schedules import NOW

USERID = (
    "<14>Oct 10 10:30:00 pa-fw01 1,2026/10/10 10:30:00,012345678901,USERID,login,,"
    "2026/10/10 10:30:00,vsys1,10.20.1.5,example\\carol,dc01.example.internal,0,1,,,,ad-dc,"
    "syslog,,,,,,,,pa-fw01" + "," * 40
)
# Too old to count: more than 12 hours before the DNS queries.
USERID_OLD = (
    USERID.replace("Oct 10 10:30:00", "Oct  9 20:00:00")
    .replace("2026/10/10 10:30:00", "2026/10/09 20:00:00")
    .replace("10.20.1.5", "10.20.1.7")
    .replace("carol", "mallory")
)
LOGON = {
    "EventTime": "2026-10-10T10:45:00.000000+00:00",
    "Hostname": "DC01.corp.example",
    "EventType": "AUDIT_SUCCESS",
    "SeverityValue": 2,
    "Severity": "INFO",
    "EventID": 4624,
    "SourceName": "Microsoft-Windows-Security-Auditing",
    "Channel": "Security",
    "SubjectUserName": "DC01$",
    "TargetUserName": "bob",
    "LogonType": "3",
    "IpAddress": "10.20.1.6",
    "IpPort": "50000",
    "WorkstationName": "WS-0042",
}


def userid_line(user: str, ip: str, at: str = "10:30:00") -> str:
    """A User-ID login of `user` on `ip` at this time on 10 October."""
    return (
        USERID.replace("10:30:00", at).replace("10.20.1.5", ip).replace("carol", user)
    )  # fmt: skip


def logon_line(user: str, ip: str, at: str = "10:45:00") -> str:
    """A Windows logon of `user` from `ip`, as a domain controller sends it."""
    event = {**LOGON, "EventTime": f"2026-10-10T{at}.000000+00:00", "TargetUserName": user,
             "IpAddress": ip}  # fmt: skip
    head = f"<14>Oct 10 {at} DC01 Microsoft-Windows-Security-Auditing[4]: "
    return head + json.dumps(event)


def add_source(lab: dict[str, Any], tmp_path: Path, sid: str, tid: str, lines: list[str]) -> None:
    folder = tmp_path / "logs" / sid
    folder.mkdir()
    (folder / "a.log").write_text("\n".join(lines) + "\n")
    body = {"source_id": sid, "format": "syslog", "path": str(folder), "template_id": tid}
    assert lab["admin"].post("/api/sources", json=body, headers=lab["h"]).status_code == 201, sid
    lab["app"].state.ingest.run_once()
    lab["app"].state.page_cache.clear()


@pytest.fixture
def lab(ai_lab: dict[str, Any], tmp_path: Path) -> dict[str, Any]:  # noqa: F811  # fixture
    add_source(ai_lab, tmp_path, "userid", "paloalto_userid", [USERID, USERID_OLD])
    add_source(
        ai_lab, tmp_path, "dc_logons", "windows_nxlog_json", [logon_line("bob", "10.20.1.6")]
    )
    return ai_lab


def test_observations_come_from_logons_and_user_id(lab: dict[str, Any]) -> None:
    res = lab["admin"].post(
        "/api/query",
        json={"sql": f"WITH {OBS_SQL} SELECT ip, who, host FROM addr_ev ORDER BY ip"},
        headers=lab["h"],
    )
    assert res.status_code == 200, res.text
    rows = {tuple(r) for r in res.json()["rows"]}
    assert ("10.20.1.5", "example\\carol", None) in rows
    assert ("10.20.1.6", "bob", "WS-0042") in rows


def test_ai_usage_names_people_behind_addresses(lab: dict[str, Any]) -> None:
    # The rule the Inventory, Activity, and AI Watch read (`Usage.all_services`).
    start = datetime(2026, 10, 9, tzinfo=UTC)
    found, _ = lab["app"].state.ai_usage.all_services(QueryScope(None, start, None))
    got = {u.service.id: u for u in found}
    assert got["chatgpt"].people == ["example\\carol"]
    assert got["claude"].people == ["bob"] and got["claude"].top_machines == ["WS-0042"]
    # The 10.20.1.7 mapping is older than 12 hours, so DeepSeek stays an address.
    assert got["deepseek"].people == [] and got["deepseek"].top_machines == ["10.20.1.7"]


def test_ai_flow_and_one_person(lab: dict[str, Any]) -> None:
    rng = {"start": "2026-10-09T00:00:00Z"}
    g = lab["admin"].get("/api/entities/graph", params={"mode": "ai", **rng}).json()
    people = {c["label"] for c in g["cards"] if c["lane"] == 0}
    assert "bob" in people and "10.20.1.6" not in people
    one = (
        lab["admin"]
        .get("/api/entities/graph", params={"mode": "ai", "kind": "user", "value": "bob", **rng})
        .json()
    )
    dests = {c["label"] for c in one["cards"] if c["lane"] == 3}
    assert {"Claude", "OpenAI API"} <= dests


def test_lookup_endpoint_is_scoped_and_audited(lab: dict[str, Any]) -> None:
    res = lab["admin"].get("/api/addresses/10.20.1.6", params={"at": "2026-10-10T11:00:00Z"})
    assert res.status_code == 200, res.text
    holders = {(x["kind"], x["name"]) for x in res.json()["holders"]}
    assert holders == {("user", "bob"), ("host", "WS-0042")}
    assert lab["admin"].get("/api/addresses/not-an-ip").status_code == 400
    # ana reads only Linux sources: nothing to say about this address.
    assert lab["ana"].get("/api/addresses/10.20.1.6").json()["holders"] == []
    # A time without a zone is UTC: the same answer as with Z.
    naive = lab["admin"].get("/api/addresses/10.20.1.6", params={"at": "2026-10-10T11:00:00"})
    assert naive.json()["at"] == "2026-10-10T11:00:00+00:00"
    with lab["app"].state.meta.connect() as con:
        rows = con.execute(
            "SELECT outcome FROM audit_log WHERE action = 'address.lookup' ORDER BY rowid"
        ).fetchall()
    assert [r[0] for r in rows] == ["success", "failure", "success", "success"]  # failures too


def test_ip_entity_names_who_had_it(lab: dict[str, Any]) -> None:
    g = (
        lab["admin"]
        .get(
            "/api/entities/graph",
            params={
                "mode": "entity",
                "kind": "ip",
                "value": "10.20.1.6",
                "start": "2026-10-09T00:00:00Z",
                "end": "2026-10-10T12:00:00Z",
            },
        )
        .json()
    )
    root = next(c for c in g["cards"] if c["lane"] == 0)
    assert root["sublabel"] == "IP address · bob, WS-0042"


def test_a_kerberos_ticket_from_a_dual_stack_controller_names_the_ipv4_address(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """A domain controller that listens on IPv6 writes an IPv4 client as ::ffff:10.20.1.9.
    Stored like that, the sign-in named nobody behind 10.20.1.9, the address the firewall
    and DNS rows of the same machine carry."""
    ticket = {
        **LOGON,
        "EventTime": "2026-10-10T10:50:00.000000+00:00",
        "EventID": 4768,
        "TargetUserName": "heidi",
        "IpAddress": "::ffff:10.20.1.9",
        "IpPort": "49812",
    }
    del ticket["WorkstationName"], ticket["SubjectUserName"], ticket["LogonType"]
    folder = tmp_path / "logs" / "dc_kerberos"
    folder.mkdir()
    (folder / "a.log").write_text(json.dumps(ticket) + "\n")
    body = {
        "source_id": "dc_kerberos",
        "format": "json",
        "path": str(folder),
        "template_id": "windows_nxlog_json",
    }
    assert lab["admin"].post("/api/sources", json=body, headers=lab["h"]).status_code == 201
    lab["app"].state.ingest.run_once()
    res = lab["admin"].post(
        "/api/query",
        json={"sql": f"WITH {OBS_SQL} SELECT ip, who FROM addr_ev WHERE who = 'heidi'"},
        headers=lab["h"],
    )
    assert res.status_code == 200, res.text
    assert res.json()["rows"] == [["10.20.1.9", "heidi"]]


def test_the_lookup_names_people_only_with_view_people_in_ai_usage(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0029 G6: without View people in AI usage the lookup shows machines, kinds,
    times, and sources, and no person: spans carry no person, sign-in spans (they exist
    only to name one) and people among the holders are left out, and it says `masked` when
    it hid someone. The administrator, who always has the permission, sees them as before."""
    admin, h = lab["admin"], lab["h"]
    body = {"source_ids": ["dns", "claude", "userid", "dc_logons"]}
    assert admin.put(f"/api/groups/{lab['gid']}/sources", json=body, headers=h).status_code == 200
    real = addresses_api.spans

    def with_signin(*args: Any) -> list[Span]:
        """The lab's spans plus a sign-in on the logon's machine (row 5a)."""
        if args[2] == "10.20.1.8":  # DHCP leases only: no person to hide
            return [Span("dhcp", "2026-10-10T10:00:00+00:00", None, True, None, "WS-0050",
                         "00:00:5e:00:53:0b", "fw")]  # fmt: skip
        found = real(*args)
        if args[2] != "10.20.1.6":
            return found
        signin = Span("signin", "2026-10-10T10:40:00+00:00", None, False, "dana", "WS-0042",
                      None, "m365")  # fmt: skip
        return [*found, signin]

    monkeypatch.setattr(addresses_api, "spans", with_signin)
    at = {"at": "2026-10-10T11:00:00Z"}
    for ip, person in (("10.20.1.6", "bob"), ("10.20.1.5", "carol")):
        named = admin.get(f"/api/addresses/{ip}", params=at).json()
        assert named["masked"] is False and person in json.dumps(named)
        res = lab["ana"].get(f"/api/addresses/{ip}", params=at)
        assert res.status_code == 200, res.text
        got = res.json()
        assert got["masked"] is True
        for name in ("bob", "carol", "dana"):
            assert name not in json.dumps(got).lower()
        assert got["holders"] == [x for x in named["holders"] if x["kind"] != "user"]
        # Every span but the sign-ins, with what it was, when, where from, and the machine.
        keep = [{**x, "person": None} for x in named["spans"] if x["kind"] != "signin"]
        assert got["spans"] == keep and keep
    six = admin.get("/api/addresses/10.20.1.6", params=at).json()
    assert {x["kind"] for x in six["spans"]} == {"logon", "signin"}
    masked = lab["ana"].get("/api/addresses/10.20.1.6", params=at).json()
    assert [(x["kind"], x["name"]) for x in masked["holders"]] == [("host", "WS-0042")]
    # Nothing to hide (G2's `mask_person`): the same answer for both, no notice.
    leases = lab["ana"].get("/api/addresses/10.20.1.8", params=at).json()
    assert leases["masked"] is False and leases["spans"][0]["machine"] == "WS-0050"
    assert leases == admin.get("/api/addresses/10.20.1.8", params=at).json()
    with lab["app"].state.meta.connect() as con:
        rows = con.execute(
            "SELECT outcome FROM audit_log WHERE action = 'address.lookup'"
        ).fetchall()
    assert [r[0] for r in rows] == ["success"] * 8  # audited as before, for every caller


# --- ADR-0048 C1, C6, T5: a row is one address in one hour, with its first and last event.
# The lab's two ChatGPT lookups from 10.20.1.5 are at 11:00:00 and 11:01:00: one row.
START = datetime(2026, 10, 9, tzinfo=UTC)


def services(lab: dict[str, Any], sources: list[str] | None = None) -> dict[str, Any]:
    """Use per service as the Inventory, Activity, and AI Watch read it, for these sources."""
    lab["app"].state.page_cache.clear()
    found, _ = lab["app"].state.ai_usage.all_services(QueryScope(sources, START, None))
    return {u.service.id: u for u in found}


def matches(lab: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
    """How each service's row found its person (`rm`): level, how, names, count, reason."""

    def build(pairs: list[tuple[str, str]], rollup: bool = False) -> str:
        cols = "service_id, level, how, mnames, mcount, mwhy"
        return f"WITH {_use_ctes(pairs, rollup)} SELECT {cols} FROM rm ORDER BY 1"  # fixed text

    rows = lab["app"].state.ai_usage.run(build, QueryScope(None, START, None), "test").rows
    return {r[0]: tuple(r[1:]) for r in rows}


def test_a_row_across_a_handover_names_nobody_on_ai_usage(
    lab: dict[str, Any], tmp_path: Path
) -> None:
    """carol had 10.20.1.5 from 10:30 (User-ID). dave takes it at 11:00:30, between the
    row's two lookups: neither is named, least of all dave for both, and the address
    counts as the service's machine."""
    assert services(lab)["chatgpt"].people == ["example\\carol"]
    add_source(lab, tmp_path, "userid_late", "paloalto_userid",
               [userid_line("dave", "10.20.1.5", "11:00:30")])  # fmt: skip
    got = services(lab)
    assert got["chatgpt"].people == [] and got["chatgpt"].events == 2
    assert (got["chatgpt"].machines, got["chatgpt"].top_machines) == (1, ["10.20.1.5"])
    assert got["claude"].people == ["bob"]  # a row inside one hold keeps its person
    how = matches(lab)
    assert how["chatgpt"] == ("possible", None, ["carol", "example\\dave"], 2, "handover")
    assert how["claude"] == ("attributed", "logon", None, None, None)
    assert how["deepseek"] == ("none", None, None, None, None)


def counts(lab: dict[str, Any]) -> dict[str, Any]:
    """People and devices on ChatGPT as each AI page counts them."""
    a, h = lab["admin"], lab["h"]
    lab["app"].state.page_cache.clear()
    act = a.get("/api/ai/activity", params={"days": 1}).json()
    app = lab["app"]
    clock, app.state.auth.clock = app.state.auth.clock, lambda: NOW  # the Dashboard's "now"
    try:
        summary = a.get("/api/ai/watch/summary", params={"days": 1}).json()
    finally:
        app.state.auth.clock = clock
    card = next(c for c in summary["cards"] if c["key"] == "people")
    sql = card["drill"].replace("{from}", summary["start"]).replace("{to}", summary["end"])
    drill = a.post("/api/query", json={"sql": sql, "range": "all"}, headers=h)
    assert drill.status_code == 200, drill.text
    inv = {(i["type"], i["key"]): i for i in a.get("/api/ai/inventory").json()["items"]}
    return {
        "card": card["value"],
        "devices": card["devices"] or 0,
        "drill": len(drill.json()["rows"]),
        "donut": {s["service_id"]: s for s in act["services"]}["chatgpt"]["people"],
        "top": {t["service_id"]: t["people"] for t in summary["top"]}["chatgpt"],
        "inventory": inv[("service", "chatgpt")]["people"],
    }


def test_possible_rows_are_not_counted_as_people(
    lab: dict[str, Any], tmp_path: Path, pin_now: Callable[[datetime], None]
) -> None:
    """D115, C6: once the row is possible, the Dashboard's AI Watch card, its Logs query,
    AI usage Activity, and the Inventory count one person fewer and one device more."""
    pin_now(NOW)
    before = counts(lab)
    assert (before["donut"], before["top"], before["inventory"]) == (1, 1, 1)
    add_source(lab, tmp_path, "userid_late", "paloalto_userid",
               [userid_line("dave", "10.20.1.5", "11:00:30")])  # fmt: skip
    after = counts(lab)
    assert (after["donut"], after["top"], after["inventory"]) == (0, 0, 0)
    assert after["card"] == before["card"] - 1 == after["drill"]
    assert after["devices"] == before["devices"] + 1


def test_ai_flow_shows_a_possible_row_as_a_device(lab: dict[str, Any], tmp_path: Path) -> None:
    """The AI flow reads the same rule (ADR-0029 C7), one event at a time: two people
    logged on from 10.20.1.6 in the same second both held it, so its use shows under the
    machine, not under either name."""
    rng = {"start": "2026-10-09T00:00:00Z"}

    def lane() -> set[str]:
        lab["app"].state.page_cache.clear()
        g = lab["admin"].get("/api/entities/graph", params={"mode": "ai", **rng}).json()
        return {c["label"] for c in g["cards"] if c["lane"] == 0}

    before = lane()
    assert "bob" in before
    add_source(lab, tmp_path, "dc_more", "windows_nxlog_json", [logon_line("dave", "10.20.1.6")])
    people = lane()
    # The logons name the workstation, so the use is the machine's.
    assert people - before == {"ws-0042"} and before - people == {"bob"}


def test_a_viewer_without_the_second_logon_source_sees_attributed_where_an_admin_sees_possible(
    ai_lab: dict[str, Any],  # noqa: F811  # fixture
    tmp_path: Path,
) -> None:
    """Scope (ADR-0048, D107 C4): two logon sources disagree about 10.20.1.5 inside the row.
    A viewer who reads only the first sees what it says; nothing from the source they
    cannot read reaches a name or a count."""
    add_source(ai_lab, tmp_path, "logons_a", "windows_nxlog_json",
               [logon_line("alice", "10.20.1.5", "10:50:00")])  # fmt: skip
    add_source(ai_lab, tmp_path, "logons_b", "windows_nxlog_json",
               [logon_line("bob", "10.20.1.5", "11:00:30")])  # fmt: skip
    everything = services(ai_lab)["chatgpt"]
    assert everything.people == [] and everything.top_machines == ["WS-0042"]
    mine = services(ai_lab, ["dns", "logons_a"])["chatgpt"]
    assert mine.people == ["alice"] and mine.top_machines == ["WS-0042"]
