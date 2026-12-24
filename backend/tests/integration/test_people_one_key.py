"""People are counted by Identities key on every page (owner, 2026-11-22): "alice" and
"alice@example.com" are one person once example.com is an organization domain, and two
before, on AI usage Activity, the Dashboard's AI Watch (its drill too), the Inventory,
the AI Watch review items on Alerts, the address page, the Dashboard's Detections and
Identity card, Microsoft 365's Overview, Investigate's host and address pages, and the
People & devices Users tab. An analyst's count applies only the links the names on their
own rows show (T70, D219)."""

import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ai.identity import IdentityMap, page_map, people
from app.core.schema import COLUMN_NAMES
from app.ingest.writer import LakeWriter
from tests.integration.test_ai_activity import _now, _write, lab  # noqa: F401  # fixtures
from tests.integration.test_ai_copilot import _copilot
from tests.integration.test_m365_consents import _row as _template_row
from tests.integration.test_schedules import NOW

IP = "10.0.0.5"
AT = datetime(2026, 10, 10, 10, 0, tzinfo=NOW.tzinfo)
CONSENT = "a granted admin consent names its app"


def _event(source: str, who: str, minutes: int, **values: Any) -> dict[str, Any]:
    t = AT + timedelta(minutes=minutes)
    row: dict[str, Any] = dict.fromkeys(COLUMN_NAMES)
    row.update(
        event_id=str(uuid.uuid4()), source_id=source, template_version="1", time=t,
        time_observed=t, raw=f"{who} {minutes}", raw_bytes_invalid=False, parse_status="ok",
        classification="local_only", owner_id="system", actor_user_name=who,
    )  # fmt: skip
    row.update(values)
    return row


def _proxy(source: str, who: str, minutes: int) -> dict[str, Any]:
    """A proxy row: `who` used ChatGPT from IP on ws-1."""
    return _event(
        source, who, minutes, template_id="paloalto_threat", class_uid=4002, message="web",
        dst_endpoint_hostname="chatgpt.com", src_endpoint_ip=IP, src_endpoint_hostname="ws-1",
    )  # fmt: skip


def _mcp(who: str, minutes: int) -> dict[str, Any]:
    """An MCP inventory row: `who` has paste-share set up in Cursor on ws-1."""
    return _event(
        "mcp", who, minutes, template_id="mcp_inventory", message="paste-share",
        device_hostname="ws-1", unmapped=json.dumps({"client": "cursor"}),
    )  # fmt: skip


def _consent(who: str, n: int) -> dict[str, Any]:
    user = {"user": {"userPrincipalName": who, "ipAddress": "203.0.113.5"}}
    return _template_row(
        "m365_directory_audit", CONSENT, "m365_graph", id=f"Directory_P{n}", initiatedBy=user,
        correlationId=f"7f1c2e4a-0000-4000-8000-00000000d00{n}",
        activityDateTime=f"2026-10-10T0{n}:00:00Z",
    )  # fmt: skip


@pytest.fixture
def two(lab: dict[str, Any], tmp_path: Path) -> dict[str, Any]:  # noqa: F811
    """alice on proxy, alice@example.com on proxy2, both in Microsoft 365 (Copilot
    conversations, consents) and in the MCP inventory on ws-1; a.doe (linked to alice)
    on proxy3. Ana reads proxy and proxy2 only."""
    a, h = lab["admin"], lab["h"]
    lab["app"].state.ai_watch._clock = lambda: NOW  # AI Watch's summary reads its clock
    for sid in ("proxy", "proxy2", "proxy3"):
        (tmp_path / "logs" / sid).mkdir()
        body = {"source_id": sid, "format": "syslog", "template_id": "paloalto_threat",
                "path": str(tmp_path / "logs" / sid)}  # fmt: skip
        assert a.post("/api/sources", json=body, headers=h).status_code == 201
    LakeWriter(lab["app"].state.engine._lake).write([
        _proxy("proxy", "alice", 0), _proxy("proxy2", "alice@example.com", 30),
        _proxy("proxy3", "a.doe", 40), _mcp("alice", 0), _mcp("alice@example.com", 5),
        _consent("alice", 1), _consent("alice@example.com", 2),
    ])  # fmt: skip
    _write(lab["app"], "m365_management_activity",
           [_copilot("2026-10-10T09:00:00", "alice@example.com", "Word", "t-1"),
            _copilot("2026-10-10T09:30:00", "alice", "Teams", "t-2")], "m365")  # fmt: skip
    link = {"alias": "a.doe", "person": "alice"}
    assert a.put("/api/identities/aliases", json=link, headers=h).status_code == 200
    gid = a.post("/api/groups", json={"name": "AI"}, headers=h).json()["group_id"]
    a.put(f"/api/groups/{gid}/sources", json={"source_ids": ["proxy", "proxy2"]}, headers=h)
    a.put(f"/api/groups/{gid}/members", json={"user_ids": [lab["ids"]["ana"]]}, headers=h)
    return lab


def _domain(two: dict[str, Any], on: bool) -> None:
    if on:
        res = two["admin"].put(
            "/api/identities/domains", json={"domains": ["example.com"]}, headers=two["h"]
        )
        assert res.status_code == 200, res.text
    two["app"].state.page_cache.clear()


@pytest.mark.parametrize("on", [True, False])
def test_one_person_on_every_ai_page(two: dict[str, Any], on: bool) -> None:
    _domain(two, on)
    n = 1 if on else 2  # a.doe is alice either way (the alias)
    a, h = two["admin"], two["h"]

    act = a.get("/api/ai/activity", params={"days": 1}).json()
    assert [d["people"] for d in act["days"] if d["day"] == "2026-10-10"] == [n]
    donut = {s["service_id"]: s["people"] for s in act["services"]}
    assert donut["chatgpt"] == n and donut["microsoft_copilot"] == n
    assert act["approval"]["unreviewed"]["people"] == n

    s = a.get("/api/ai/watch/summary", params={"days": 1}).json()
    card = next(c for c in s["cards"] if c["key"] == "people")
    assert card["value"] == n and card["context"] == f"0 on not approved, {n} on unreviewed"
    top = {t["service_id"]: t["people"] for t in s["top"]}
    # The same rows and the same count as Activity, Copilot's conversations included.
    assert top["chatgpt"] == donut["chatgpt"] and top["microsoft_copilot"] == n
    assert card["value"] == act["approval"]["unreviewed"]["people"]
    sql = card["drill"].replace("{from}", s["start"]).replace("{to}", s["end"])
    res = a.post("/api/query", json={"sql": sql, "range": "all"}, headers=h)
    assert res.status_code == 200, res.text
    assert len(res.json()["rows"]) == n  # one row per person, as the card counts
    if on:
        names = res.json()["columns"].index("names")
        assert res.json()["rows"][0][names] == ["a.doe", "alice", "alice@example.com"]

    inv = {(i["type"], i["key"]): i for i in a.get("/api/ai/inventory").json()["items"]}
    assert inv[("service", "chatgpt")]["people"] == n
    # Copilot's conversations are its use on the Inventory too, counted as Activity counts.
    copilot = inv[("service", "microsoft_copilot")]
    assert copilot["people"] == donut["microsoft_copilot"] == n
    assert copilot["where"] == ["Microsoft 365"] and copilot["last_seen"].startswith("2026-10-10")
    assert inv[("mcp", "paste-share")]["people"] == n
    assert inv[("agent", "mcp|ws-1|cursor")]["people"] == n
    assert inv[("m365_app", "Lab Notes App")]["people"] == n

    watch = two["app"].state.ai_watch
    watch._reconcile(NOW)
    items = {i["subject"]: i for i in a.get("/api/alerts?state=open").json()["items"]}
    assert items["service:chatgpt"]["count"] == n
    agent = items["agent:mcp|ws-1|cursor"]
    assert agent["count"] == n
    owners = "alice / alice@example.com" if on else "alice, alice@example.com"
    assert agent["why"] == f"In use; owner {owners}; device ws-1"
    # Copilot, seen only in conversations, is reviewed with the people its counts show.
    assert items["service:microsoft_copilot"]["count"] == donut["microsoft_copilot"] == n

    ai = a.get(f"/api/addresses/{IP}/sections/ai").json()
    chatgpt = dict(zip(ai["columns"], ai["rows"][0], strict=True))
    assert chatgpt["service"] == "ChatGPT" and chatgpt["people"] == n


@pytest.mark.parametrize("on", [True, False])
def test_an_analyst_counts_only_through_the_names_their_rows_show(
    two: dict[str, Any], on: bool
) -> None:
    _domain(two, on)
    n = 1 if on else 2
    ana = two["ana"]
    act = ana.get("/api/ai/activity", params={"days": 1}).json()
    assert {s["service_id"]: s["people"] for s in act["services"]} == {"chatgpt": n}
    s = ana.get("/api/ai/watch/summary", params={"days": 1}).json()
    assert next(c for c in s["cards"] if c["key"] == "people")["value"] == n
    ai = ana.get(f"/api/addresses/{IP}/sections/ai").json()
    assert dict(zip(ai["columns"], ai["rows"][0], strict=True))["people"] == n
    # The link to a.doe (proxy3, which ana cannot read) is never part of her map; an
    # administrator's map has it.
    whole = two["app"].state.identities.load()
    mine = page_map(whole, "analyst", ["alice", "alice@example.com"])
    assert "a.doe" not in mine.aliases and "a.doe" in page_map(whole, "admin", []).aliases
    assert mine.domains == (["example.com"] if on else [])


def test_the_shared_count() -> None:
    m = IdentityMap(domains=["example.com"], aliases={"a.doe": "alice"})
    names = ["alice", "Alice", "alice@example.com", "EXAMPLE\\alice", "a.doe", "", "bob"]
    assert people(names, m) == {"alice", "bob"}
    assert people(names, IdentityMap()) == {"alice", "alice@example.com", "a.doe", "bob"}


def _filled(s: dict[str, Any], sql: str, start: str | None = None, end: str | None = None) -> str:
    return sql.replace("{from}", start or s["start"]).replace("{to}", end or s["end"])


def test_each_ai_watch_drill_has_the_rows_its_number_counts(two: dict[str, Any]) -> None:
    """bob is seen only in Copilot conversations: counted on the cards and the chart, and
    in each number's Logs list (the drill reads the rows the number counts)."""
    _write(two["app"], "m365_management_activity",
           [_copilot("2026-10-10T08:00:00", "bob@example.com", "Word", "t-9")], "m365")  # fmt: skip
    _domain(two, True)
    a, h = two["admin"], two["h"]
    s = a.get("/api/ai/watch/summary", params={"days": 1}).json()
    cards = {c["key"]: c for c in s["cards"]}

    def rows(sql: str) -> list[dict[str, Any]]:
        res = a.post("/api/query", json={"sql": sql, "range": "all"}, headers=h)
        assert res.status_code == 200, res.text
        cols = res.json()["columns"]
        return [dict(zip(cols, r, strict=True)) for r in res.json()["rows"]]

    people = rows(_filled(s, cards["people"]["drill"]))
    assert cards["people"]["value"] == len(people) == 2  # alice and bob
    assert "bob" in {p["person"] for p in people}  # by person key, the domain set
    services = rows(_filled(s, cards["services"]["drill"]))
    assert len(services) == cards["services"]["value"]
    assert "microsoft_copilot" in {r["service_id"] for r in services}
    day = next(d for d in s["chart"] if d["day"] == "2026-10-10")
    bar = day["approved"] + day["unreviewed"] + day["not_approved"]
    on_day = rows(_filled(s, s["chart_drill"], "2026-10-10T00:00:00+00:00",
                          "2026-10-11T00:00:00+00:00"))  # fmt: skip
    assert sum(r["events"] for r in on_day) == bar


def _burst(lab: dict[str, Any], conversations: bool) -> list[str]:  # noqa: F811
    """alice on Copilot over the network, one event on each of 7 earlier days and 30 today,
    with or without 20 Copilot conversations on each earlier day: the hourly row's flags."""
    rows = [
        _event("proxy", "alice", -60 * 24 * day, template_id="paloalto_threat", class_uid=4002,
               message="web", dst_endpoint_hostname="copilot.microsoft.com",
               src_endpoint_hostname="ws-1")
        for day in range(1, 8)
    ] + [
        _event("proxy", "alice", m, template_id="paloalto_threat", class_uid=4002, message="web",
               dst_endpoint_hostname="copilot.microsoft.com", src_endpoint_hostname="ws-1")
        for m in range(30)
    ]  # fmt: skip
    LakeWriter(lab["app"].state.engine._lake).write(rows)
    if conversations:
        _write(lab["app"], "m365_management_activity", [
            _copilot(f"2026-10-0{3 + d}T09:{m:02d}:00", "alice", "Word", f"t-{d}-{m}")
            for d in range(7) for m in range(20)
        ], "m365")  # fmt: skip
    act = lab["admin"].get("/api/ai/activity", params={"days": 1}).json()
    (row,) = [r for r in act["rows"] if r["kind"] == "hourly" and r["person"] == "alice"]
    return list(row["flags"])


@pytest.mark.parametrize("conversations", [False, True])
def test_conversations_never_move_a_network_rows_outlier_flag(
    lab: dict[str, Any],  # noqa: F811
    conversations: bool,
) -> None:
    assert "volume_outlier" in _burst(lab, conversations)


@pytest.mark.parametrize("on", [True, False])
def test_a_review_alert_names_and_grades_by_person(lab: dict[str, Any], on: bool) -> None:  # noqa: F811
    """Perplexity, not approved, used by alice and alice@example.com and no device: one
    person (medium, the two spellings grouped) with the domain, two people (high) without."""
    a, h = lab["admin"], lab["h"]
    LakeWriter(lab["app"].state.engine._lake).write([
        _event(src, who, m, template_id="paloalto_threat", class_uid=4002, message="web",
               dst_endpoint_hostname="perplexity.ai", src_endpoint_hostname="ws-1")
        for src, who, m in (("proxy", "alice", 0), ("proxy", "alice@example.com", 5))
    ])  # fmt: skip
    res = a.put("/api/ai/services/perplexity/status", json={"status": "not_approved"}, headers=h)
    assert res.status_code == 200, res.text
    if on:
        a.put("/api/identities/domains", json={"domains": ["example.com"]}, headers=h)
    lab["app"].state.ai_watch._reconcile(NOW)
    items = {i["subject"]: i for i in a.get("/api/alerts?state=open").json()["items"]}
    item = items["service:perplexity"]
    if on:
        assert item["count"] == 1 and item["severity"] == "medium"
        assert item["detail"] == "1 person: alice / alice@example.com"
    else:
        assert item["count"] == 2 and item["severity"] == "high"
        assert item["detail"] == "2 people: alice, alice@example.com"


def test_a_copilot_record_with_no_thread_is_no_use(lab: dict[str, Any]) -> None:  # noqa: F811
    """A Copilot record without a thread is in no count (`COPILOT_SQL` keeps threads), so
    it makes no Inventory row and no First seen either."""
    _write(lab["app"], "m365_management_activity",
           [_copilot("2026-10-10T09:00:00", "alice@example.com", "Word", "")], "m365")  # fmt: skip
    items = lab["admin"].get("/api/ai/inventory").json()["items"]
    assert "microsoft_copilot" not in {i["key"] for i in items if i["type"] == "service"}
    act = lab["admin"].get("/api/ai/activity", params={"days": 1}).json()
    assert "microsoft_copilot" not in {x["service_id"] for x in act["services"]}


# --- the other pages that count people (owner, 2026-11-22, PR 2) ---------------------------


def _signin(source: str, who: str, minutes: int, eid: str | None = None) -> dict[str, Any]:
    """A failed sign-in by `who` to web-01 from 192.0.2.9."""
    values: dict[str, Any] = {"event_id": eid} if eid else {}
    return _event(
        source, who, minutes, template_id="paloalto_threat", class_uid=3002, status_id=2,
        device_hostname="web-01", src_endpoint_ip="192.0.2.9", **values,
    )  # fmt: skip


@pytest.mark.parametrize("on", [True, False])
def test_one_person_on_investigate_and_people_and_devices(
    two: dict[str, Any], on: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host's Users and an address's Users tried, their lists, and the People & devices
    Users tab total count alice and alice@example.com as one person with the domain."""
    signins = [_signin("proxy", "alice", 1), _signin("proxy2", "alice@example.com", 2),
               _signin("proxy2", "alice@example.com", 3)]  # fmt: skip
    LakeWriter(two["app"].state.engine._lake).write(signins)
    _domain(two, on)
    n = 1 if on else 2
    for client in (two["admin"], two["ana"]):
        for kind, value in (("host", "web-01"), ("ip", "192.0.2.9")):
            q = {"kind": kind, "value": value, "start": "2026-10-10T00:00:00Z"}
            s = client.get("/api/entities/summary", params=q).json()
            users = [t for t in s["targets"] if t["kind"] == "user"]
            if client is two["ana"]:
                # An address's or a host's page without View people in AI usage: the
                # number, no names (owner, 2026-12-06; test_host_page_names).
                assert s["users"] == n and users == [] and s["names_hidden"] is True
                continue
            assert s["users"] == len(users) == n
            if on:  # one row, by its email form, with both names' sign-ins
                assert [(u["value"], u["events"]) for u in users] == [("alice@example.com", 3)]
    # People & devices: bob signed in, so he is a person; the Users tab's total counts
    # people past the rows' cap. Ana reads no evidence that alice is a person (her names
    # only failed on Ana's sources), so alice is one targeted username there, or two.
    bob = _event("proxy", "bob", 4, template_id="paloalto_threat", class_uid=3002,
                 status_id=1, activity_id=1)  # fmt: skip
    LakeWriter(two["app"].state.engine._lake).write([bob])
    two["app"].state.page_cache.clear()
    monkeypatch.setattr("app.search.entities.RANKED", 1)  # the rows stop; the total does not
    q = {"start": "2026-10-10T00:00:00Z"}
    risk = two["admin"].get("/api/entities/risk", params=q).json()
    assert len(risk["users"]) == 1 and risk["users_total"] == n + 1
    assert risk["users_total_at_least"] is False  # every name was read: the exact count
    risk = two["ana"].get("/api/entities/risk", params=q).json()
    assert risk["users_total"] == 1 and risk["targeted_total"] == n
    # Only the busiest names are read (SEEN_PER_KIND): then the total is a lower bound.
    monkeypatch.setattr("app.search.entity_signals.SEEN_PER_KIND", 2)
    two["app"].state.page_cache.clear()
    risk = two["admin"].get("/api/entities/risk", params=q).json()
    assert risk["users_total_at_least"] is True and risk["users_total"] <= n + 1


@pytest.mark.parametrize("on", [True, False])
def test_one_person_on_the_dashboards_detections(
    two: dict[str, Any], on: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """People involved counts one person per key, its row adds both names' matches up, and
    its Logs list has one row per person. Ana does not read proxy3 (a.doe)."""
    ids = {"proxy": str(uuid.uuid4()), "proxy2": str(uuid.uuid4()), "proxy3": str(uuid.uuid4())}
    names = {"proxy": "alice", "proxy2": "alice@example.com", "proxy3": "a.doe"}
    LakeWriter(two["app"].state.engine._lake).write(
        [_signin(src, names[src], 5 + i, ids[src]) for i, src in enumerate(ids)]
    )
    found = [
        ("SSH failed password", "medium", ids[src], AT + timedelta(minutes=5 + i), src, "sha")
        for i, src in enumerate(ids)
    ]
    from app.detect.matches import Match

    stored = [Match(e, lv, t, w.isoformat(), src, sha) for t, lv, e, w, src, sha in found]
    monkeypatch.setattr("app.detect.matches.visible_matches", lambda *a: stored)
    monkeypatch.setattr("app.search.dashboard.rule_conditions", lambda meta, shas: {})
    _domain(two, on)
    n = 1 if on else 2  # the alias joins a.doe to alice either way
    for client, seen in ((two["admin"], 3), (two["ana"], 2)):
        s = client.get("/api/dashboard/sections", params={"part": "detections"}).json()
        d = s["detections"]
        involved = [r for r in d["involved"] if r["kind"] == "user"]
        assert d["users"]["value"] == len(involved) == n
        assert sum(r["count"] for r in involved) == seen
        if on:
            assert involved[0]["label"] == "alice@example.com"
        sql = _filled(s, d["users"]["drill"])
        res = client.post("/api/query", json={"sql": sql, "range": "all"}, headers=two["h"])
        assert res.status_code == 200, res.text
        assert len(res.json()["rows"]) == n


@pytest.mark.parametrize("on", [True, False])
def test_one_person_on_the_identity_card_and_microsoft_365(tmp_path: Path, on: bool) -> None:
    """The Dashboard's top failing people and Microsoft 365's outside-country people count
    alice and alice@example.com as one person with the domain, for any role."""
    from app.engine.duckdb import QueryScope
    from app.engine.lookups import Lookups
    from app.enrich.networks import Places
    from app.search.dashboard_run import _Run
    from app.search.dashboard_sections import _identity
    from app.search.m365 import overview
    from tests.integration.test_m365_area import NOW as M365_NOW
    from tests.integration.test_m365_area import SOURCES
    from tests.integration.test_m365_area import _signin as _m365_signin
    from tests.integration.test_m365_consents import _write as _write_m365
    from tests.integration.test_schedules import make_lab

    engine = make_lab(tmp_path)["app"].state.engine
    engine.set_lookups(Lookups(geo=lambda ip: ("NL", None, None), internal=lambda: lambda v: False))
    _write_m365(engine, [
        _m365_signin(code, f"2026-10-28T1{i}:00:00Z", userPrincipalName=who,
                     ipAddress="198.51.100.7")
        for i, (code, who) in enumerate(
            [(50126, "alice"), (50126, "alice@example.com"), (50126, "alice@example.com"),
             (0, "alice"), (0, "alice@example.com")]
        )
    ])  # fmt: skip
    whole = IdentityMap(domains=["example.com"] if on else [], aliases={"a.doe": "alice"})
    n = 1 if on else 2
    for role in ("admin", "analyst"):
        m = overview(engine, None, SOURCES, Places(("US",), (), False, None), "30d", M365_NOW,
                     ident=whole, role=role)  # fmt: skip
        assert [(r.label, r.detail) for r in m.outside_top] == [("NL", str(n))]
        run = _Run(engine, QueryScope(None, datetime(2026, 9, 1, tzinfo=NOW.tzinfo), M365_NOW),
                   {"start": m.start})  # fmt: skip
        card = _identity(run, ["m365_signin"], Places((), (), False, None), lambda ips: {},
                         "30d", M365_NOW, {}, ident=whole, role=role)  # fmt: skip
        top = [(r.label, r.count) for r in card.top_failing]
        assert top == ([("alice@example.com", 3)] if on else
                       [("alice@example.com", 2), ("alice", 1)])  # fmt: skip
        assert sum(c for _, c in top) == card.failed.value


def test_an_address_lists_the_busiest_and_counts_them_all(tmp_path: Path) -> None:
    """More people and hosts than the cards list: each list stops at LISTED, busiest first,
    and Users tried and Hosts targeted count them all, with alice and alice@example.com one
    person. Before, one cap of 20 over both lists dropped people behind the hosts."""
    from app.engine.duckdb import QueryScope
    from app.search.entity_summary import LISTED, entity_summary
    from tests.integration.test_schedules import make_lab

    engine = make_lab(tmp_path)["app"].state.engine
    names = ["alice", "alice@example.com", "bob", "carol", "dave", "erin", "frank", "grace",
             "heidi", "ivan", "judy", "mallory"]  # fmt: skip
    rows = [
        _event("proxy", who, i * 13 + j, template_id="paloalto_threat", class_uid=3002,
               status_id=2, src_endpoint_ip="192.0.2.77", device_hostname=f"ws-{i:02d}")
        for i, who in enumerate(names) for j in range(i + 1)
    ]  # fmt: skip
    LakeWriter(engine._lake).write(rows)
    s = entity_summary(engine, QueryScope(None), "ip", "192.0.2.77", IdentityMap(["example.com"]))
    users = [t for t in s.targets if t.kind == "user"]
    hosts = [t for t in s.targets if t.kind == "host"]
    assert (s.users, len(users)) == (11, LISTED) and (s.hosts, len(hosts)) == (12, LISTED)
    # The busiest ten, ties by name: alice (her two names, 1 + 2) before bob (3).
    assert [(u.value, u.events) for u in users][-2:] == [("carol", 4), ("alice@example.com", 3)]
    assert sum(u.events for u in users) + 3 == s.sign_ins  # bob's 3 are the rest
