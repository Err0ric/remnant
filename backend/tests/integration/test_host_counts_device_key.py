"""A host page's failed sign-ins agree between the summary and the lane (BACKLOG PL14), and a
device's person is chosen by Identities key: "alice" and "alice@example.com" signing in on
one machine are one person once example.com is an organization domain (D107 C2, D219), and
two names an administrator linked are one person in the same-person test on every path, with
nothing of the link in any SQL text or answer (ADR-0048 C2; owner, 2026-12-06)."""

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from app.ingest.writer import LakeWriter
from tests.integration.test_ai_activity import _now, lab  # noqa: F401  # fixtures
from tests.integration.test_people_one_key import AT, _domain, _event, two  # noqa: F401

START = "2026-10-10T00:00:00Z"


def _signin(who: str, minutes: int, message: str, template: str, **values: Any) -> dict[str, Any]:
    """A sign-in by `who` on web-77 from 198.51.100.77 (failed unless `status_id` says)."""
    return _event(
        "proxy", who, minutes, **{"template_id": template, "class_uid": 3002, "activity_id": 1,
        "status_id": 2, "device_hostname": "web-77", "src_endpoint_ip": "198.51.100.77",
        "message": message, **values},
    )  # fmt: skip


def _m365(who: str, minutes: int, app: str, code: str) -> dict[str, Any]:
    ok = {"status_id": 1} if code == "0" else {}
    return _signin(who, minutes, app, "m365_signin", status_code=code, **ok)


@pytest.mark.parametrize(("kind", "value"), [("host", "web-77"), ("ip", "198.51.100.77")])
def test_a_pages_sign_ins_agree_between_the_summary_and_the_lane(
    two: dict[str, Any],  # noqa: F811
    kind: str,
    value: str,
) -> None:
    """Microsoft 365 sign-in lines are app names: "Microsoft Teams" carries no digit, yet its
    sign-ins are counted by outcome like "Office 365 Exchange Online"'s and sshd's, so each
    outcome card holds what the summary counts for it (PL14, the review of #723)."""
    LakeWriter(two["app"].state.engine._lake).write([
        _m365("alice", 1, "Microsoft Teams", "50126"),
        _m365("alice", 2, "Office 365 Exchange Online", "50126"),
        _signin("bob", 3, "Failed password for bob from 192.0.2.9 port 4022 ssh2", "linux_sshd"),
        # Not real failures (D158): interrupted, expired, and an unknown code.
        _m365("alice", 4, "Microsoft Teams", "50074"),
        _m365("alice", 5, "Office 365 Exchange Online", "50074"),
        _m365("alice", 6, "Microsoft Office", "70044"),
        _m365("alice", 7, "Microsoft Office", "99999"),
        _m365("alice", 8, "Microsoft Teams", "0"),
        _m365("alice", 9, "Office 365 SharePoint Online", "0"),
        _signin("bob", 10, "Accepted password for bob from 192.0.2.9 port 4023 ssh2",
                "linux_sshd", status_id=1),
    ])  # fmt: skip
    a, h = two["admin"], two["h"]
    q = {"kind": kind, "value": value, "start": START}
    s = a.get("/api/entities/summary", params=q).json()
    g = a.get("/api/entities/graph", params={"mode": "entity", **q}).json()
    lane = {c["label"]: c for c in g["cards"] if c["lane"] == 2}
    slices = {x["key"]: x["count"] for x in s["sign_in_slices"]}
    did: dict[str, int] = {}
    for act in s["activities"]:
        did[act["outcome"]] = did.get(act["outcome"], 0) + act["events"]
    assert s["failed"] == slices["failed"] == did["failed"] == lane["Sign-in failed"]["events"] == 3
    assert s["succeeded"] == did["succeeded"] == lane["Sign-in succeeded"]["events"] == 3
    # Not counted: the interrupted, expired, and other slices together.
    not_counted = slices["interrupted"] + slices["expired"] + slices["other"]
    assert not_counted == did["not_counted"] == 4
    assert lane["Sign-in interrupted or expired"]["events"] == 4
    assert not {"Microsoft Teams", "Microsoft Office"} & set(lane)  # no card by app name
    # Every lane card's search finds exactly its own events.
    for card in lane.values():
        body = {"sql": card["search_sql"], "range": "all"}
        res = a.post("/api/query", json=body, headers=h)
        assert res.status_code == 200, res.text
        assert len(res.json()["rows"]) == card["events"], card["label"]


IP = "10.0.0.9"


def _device(signers: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """ws-9 holds IP by DHCP; each (source, name) signs in to Microsoft 365 on ws-9; then IP,
    with no name or machine of its own, reaches Perplexity."""
    dhcp = _event(
        "proxy", "", 0, template_id="paloalto_system", actor_user_name=None,
        message=f"DHCP lease started ip {IP}, mac 00:11:22:33:44:59, hostname ws-9",
        unmapped=json.dumps({"subtype": "dhcp"}),
    )  # fmt: skip
    signins = [
        _event(src, who, 5 + i, template_id="m365_signin", class_uid=3002, activity_id=1,
               status_id=1, device_hostname="ws-9", src_endpoint_ip="203.0.113.10")
        for i, (src, who) in enumerate(signers)
    ]  # fmt: skip
    use = _event(
        "proxy", "", 30, template_id="paloalto_threat", class_uid=4002, message="web",
        actor_user_name=None, dst_endpoint_hostname="perplexity.ai", src_endpoint_ip=IP,
    )  # fmt: skip
    return [dhcp, *signins, use]


def _people(client: Any) -> int:
    act = client.get("/api/ai/activity", params={"days": 1}).json()
    found = [s["people"] for s in act["services"] if s["service_id"] == "perplexity"]
    assert found, act["services"]
    return int(found[0])


@pytest.mark.parametrize("on", [True, False])
def test_a_device_signed_in_under_two_forms_of_one_name_is_one_person(
    two: dict[str, Any],  # noqa: F811
    on: bool,
) -> None:
    signers = [("proxy", "alice"), ("proxy2", "alice@example.com")]
    LakeWriter(two["app"].state.engine._lake).write(_device(signers))
    _domain(two, on)
    for client in (two["admin"], two["ana"]):
        # One person with the domain; "several" (no one named) without it.
        assert _people(client) == (1 if on else 0)


def test_two_people_on_a_device_still_name_nobody(two: dict[str, Any]) -> None:  # noqa: F811
    LakeWriter(two["app"].state.engine._lake).write(
        _device([("proxy", "alice@example.com"), ("proxy", "bob@example.com")])
    )
    _domain(two, True)
    assert _people(two["admin"]) == _people(two["ana"]) == 0


def test_an_alias_joins_a_devices_sign_ins_and_nothing_reaches_a_caller_without_its_source(
    two: dict[str, Any],  # noqa: F811
) -> None:
    """a.doe is linked to alice, on proxy3, which ana cannot read. The administrator sees
    both names sign in on the device, one person by the link, so alice is the person; ana
    sees only alice sign in, and alice is the person: nothing of a.doe reaches her. Without
    the link the administrator's two names are two people, and no one is named."""
    LakeWriter(two["app"].state.engine._lake).write(
        _device([("proxy", "alice"), ("proxy3", "a.doe")])
    )
    _domain(two, True)
    assert _people(two["ana"]) == _people(two["admin"]) == 1
    _unlink(two)
    assert _people(two["ana"]) == 1
    assert _people(two["admin"]) == 0


def _unlink(two: dict[str, Any]) -> None:  # noqa: F811
    link = {"alias": "a.doe", "person": None}
    res = two["admin"].put("/api/identities/aliases", json=link, headers=two["h"])
    assert res.status_code == 200, res.text
    two["app"].state.page_cache.clear()


def test_succeeded_is_the_succeeded_card_and_the_lines_shown_by_their_own_words(
    two: dict[str, Any],  # noqa: F811
) -> None:
    """Palo Alto "User-ID login" keeps its words in the lane (SPEC); the summary's Succeeded
    is Sign-in succeeded and those cards together, and says how many are on them."""
    ip = "10.20.3.30"
    LakeWriter(two["app"].state.engine._lake).write([
        *(_event("proxy", "alice", m, template_id="paloalto_userid", class_uid=3002,
                 activity_id=1, status_id=1, message="User-ID login", src_endpoint_ip=ip)
          for m in (1, 2)),
        _event("proxy", "alice", 3, template_id="paloalto_userid", class_uid=3002,
               activity_id=2, status_id=1, message="User-ID logout", src_endpoint_ip=ip),
        _event("proxy", "alice", 4, template_id="m365_signin", class_uid=3002, activity_id=1,
               status_id=1, status_code="0", message="Microsoft Teams", src_endpoint_ip=ip),
    ])  # fmt: skip
    q = {"kind": "ip", "value": ip, "start": START}
    s = two["admin"].get("/api/entities/summary", params=q).json()
    g = two["admin"].get("/api/entities/graph", params={"mode": "entity", **q}).json()
    lane = {c["label"]: c["events"] for c in g["cards"] if c["lane"] == 2}
    assert lane["User-ID login"] == s["succeeded_by_line"] == 2
    assert s["succeeded"] == lane["Sign-in succeeded"] + lane["User-ID login"] == 3


# --- every path the organization domains reach (`address_ctes`) --------------------------


def _filled(s: dict[str, Any], sql: str) -> str:
    return sql.replace("{from}", s["start"]).replace("{to}", s["end"])


def _rows(client: Any, h: dict[str, str], sql: str) -> list[dict[str, Any]]:
    res = client.post("/api/query", json={"sql": sql, "range": "all"}, headers=h)
    assert res.status_code == 200, res.text
    cols = res.json()["columns"]
    return [dict(zip(cols, r, strict=True)) for r in res.json()["rows"]]


@pytest.mark.parametrize("on", [True, False])
def test_every_path_names_the_machines_person_by_key(
    two: dict[str, Any],  # noqa: F811
    on: bool,
) -> None:
    """The Logs SQL behind AI Watch and the library (`{{org_domains}}`), an address page's AI
    services, the person page's AI services and timeline, and the AI flow all name alice
    on ws-9 once example.com is an organization domain, and nobody without it. An analyst
    reading the same rows gets the same answer as an administrator."""
    LakeWriter(two["app"].state.engine._lake).write(
        _device([("proxy", "alice"), ("proxy2", "alice@example.com")])
    )
    _domain(two, on)
    _every_path(two, on, {"alice", "alice@example.com"})


def _at_once(names: list[tuple[str, str]], at: datetime = AT) -> list[dict[str, Any]]:
    """Each (source, name) logs on from IP at `at` (10:00:00), the same instant, so each
    holds it until the next login (none); then IP, with no name or machine of its own,
    reaches Perplexity 10 and 50 minutes after the hour: one hour row, one event each for
    the AI flow."""
    hour = at.replace(minute=0, second=0)
    logons = [
        _event(src, who, 0, template_id="windows_nxlog_json", class_uid=3002, activity_id=1,
               status_id=1, src_endpoint_ip=IP, time=at, time_observed=at)
        for src, who in names
    ]  # fmt: skip
    use = [
        _event("proxy", "", 0, template_id="paloalto_threat", class_uid=4002, message="web",
               actor_user_name=None, dst_endpoint_hostname="perplexity.ai", src_endpoint_ip=IP,
               time=hour + timedelta(minutes=m), time_observed=hour + timedelta(minutes=m))
        for m in (10, 50)
    ]  # fmt: skip
    return [*logons, *use]


@pytest.mark.parametrize("linked", [True, False])
def test_every_path_names_one_person_for_two_linked_names(
    two: dict[str, Any],  # noqa: F811
    linked: bool,
) -> None:
    """alice and a.doe (linked to alice) both hold IP for the whole row, from sources ana
    reads too. With the link every path names alice, for the administrator and for ana (her
    scoped map holds the link, since she reads a.doe's account); without it they are two
    people and every path names nobody."""
    LakeWriter(two["app"].state.engine._lake).write(
        _at_once([("proxy", "alice"), ("proxy2", "a.doe")])
    )
    if not linked:
        _unlink(two)
    _every_path(two, linked, {"alice", "a.doe"})


def _every_path(two: dict[str, Any], on: bool, names: set[str]) -> None:  # noqa: F811
    a, h, n = two["admin"], two["h"], 1 if on else 0
    for client in (a, two["ana"]):
        s = client.get("/api/ai/watch/summary", params={"days": 1}).json()
        card = next(c for c in s["cards"] if c["key"] == "services")
        rows = {r["service_id"]: r for r in _rows(client, h, _filled(s, card["drill"]))}
        assert rows["perplexity"]["people"] == n  # usage.drill_sql
        ai = client.get(f"/api/addresses/{IP}/sections/ai").json()
        row = dict(zip(ai["columns"], ai["rows"][0], strict=True))
        assert (row["service"], row["people"]) == ("Perplexity", n)  # usage.answer_sql
    lib = a.get("/api/library").json()
    q = next(
        x for p in lib["packs"] + lib["needs"] for x in p["queries"]
        if x["id"] == "ai_services_in_use"
    )  # fmt: skip
    found = {r["service"]: r["people"] for r in _rows(a, h, q["sql"])}
    assert found["Perplexity"] == n  # the library's builtin, answer_sql
    # The person page and the AI flow show people only with View people in AI usage (D242).
    act = a.get("/api/ai/people/alice/activity", params={"days": 1}).json()
    assert ("perplexity" in {x["service_id"] for x in act["services"]}) is on  # person_ai
    tl = a.get("/api/people/alice/timeline", params={"days": 1}).json()
    first = [
        r for r in tl["rows"] if r["kind"] == "ai_first" and "perplexity" in r["title"].lower()
    ]
    assert bool(first) is on  # timeline
    g = a.get(
        "/api/entities/graph", params={"mode": "ai", "kind": "service", "value": "perplexity"}
    ).json()
    people = {c["label"] for c in g["cards"] if c["lane"] == 0 and c["group"] == "People"}
    assert bool(people & names) is on  # ai_graph.ai_sql


def _texts(value: Any) -> list[str]:
    """Every string inside an answer."""
    if isinstance(value, dict):
        return [t for v in value.values() for t in _texts(v)]
    if isinstance(value, list):
        return [t for v in value for t in _texts(v)]
    return [value] if isinstance(value, str) else []


def test_no_alias_value_reaches_caller_sql_or_answers(two: dict[str, Any]) -> None:  # noqa: F811
    """The alias lists are bound by the server for the same-person test only. alice and a.doe
    (on proxy3, which ana cannot read) hold IP at once; zz.ghost, linked to alice, is in no
    event. AI usage, AI Watch, and the address page's AI section name alice for both callers
    and hold neither alias anywhere; nothing of a.doe reaches ana from any AI page. Every
    SQL text a page hands out (AI Watch's drills, the library's builtin, the address page's
    AI links) names no Identities value and runs as the caller's own search, which binds
    the lists cut to the caller's scope (D219), with the same count as the page."""
    LakeWriter(two["app"].state.engine._lake).write(
        _at_once([("proxy", "alice"), ("proxy3", "a.doe")])
    )
    link = {"alias": "zz.ghost", "person": "alice"}
    assert two["admin"].put("/api/identities/aliases", json=link, headers=two["h"]).is_success
    two["app"].state.page_cache.clear()
    a, h = two["admin"], two["h"]
    lib = a.get("/api/library").json()
    builtin = next(
        x["sql"] for p in lib["packs"] + lib["needs"] for x in p["queries"]
        if x["id"] == "ai_services_in_use"
    )  # fmt: skip
    pages = [
        ("/api/ai/activity", {"days": 1}),
        ("/api/ai/watch/summary", {"days": 1}),
        (f"/api/addresses/{IP}/sections/ai", {}),
    ]
    # The person page lists every linked account to an administrator by design (D223).
    person = [
        ("/api/ai/people/alice/activity", {"days": 1}),
        ("/api/people/alice/timeline", {"days": 1}),
        ("/api/entities/graph", {"mode": "ai", "kind": "service", "value": "perplexity"}),
    ]
    callers = ((a, {"zz.ghost"}, []), (two["ana"], {"zz.ghost", "a.doe"}, person))
    for client, hidden, more in callers:
        answers = [client.get(path, params=q).json() for path, q in pages + more]
        found = {w for x in answers for t in _texts(x) for w in hidden if w in t}
        assert not found, found
        act, s, ai = answers[:3]
        assert {x["service_id"]: x["people"] for x in act["services"]}["perplexity"] == 1
        assert dict(zip(ai["columns"], ai["rows"][0], strict=True))["people"] == 1
        card = next(c for c in s["cards"] if c["key"] == "services")["drill"]
        sqls = [builtin, card, *(c["drill"] for c in s["cards"] if c.get("drill"))]
        sqls += [x for x in ai["links"] if x]
        for sql in sqls:
            assert not [w for w in ("id_from", "id_to", "zz.ghost", "a.doe") if w in sql], sql
            res = client.post("/api/query", json={"sql": _filled(s, sql), "range": "all"},
                              headers=h)  # fmt: skip
            assert res.status_code == 200, (res.text, sql[:200])
        people = {r["service_id"]: r["people"] for r in _rows(client, h, _filled(s, card))}
        assert people["perplexity"] == 1, people
        mine = {r["service"]: r["people"] for r in _rows(client, h, builtin)}
        assert mine["Perplexity"] == 1, mine


# --- the Identities a search or a page scans (`ScopedIdentities`) -------------------------


def _drill(client: Any, h: dict[str, str], s: dict[str, Any], start: datetime) -> int:
    """AI Watch's services drill for Perplexity, run in Logs from `start` to the window's end."""
    card = next(c for c in s["cards"] if c["key"] == "services")["drill"]
    body = {"sql": _filled(s, card), "start": start.isoformat(), "end": s["end"]}
    res = client.post("/api/query", json=body, headers=h)
    assert res.status_code == 200, res.text
    cols = res.json()["columns"]
    rows = [dict(zip(cols, r, strict=True)) for r in res.json()["rows"]]
    return next((int(r["people"]) for r in rows if r["service_id"] == "perplexity"), 0)


def _top(client: Any, days: int = 1) -> int:
    s = client.get("/api/ai/watch/summary", params={"days": days}).json()
    return int({t["service_id"]: t["people"] for t in s["top"]}["perplexity"])


def test_a_search_never_counts_with_a_narrower_scan(two: dict[str, Any]) -> None:  # noqa: F811
    """A search keeps the Identities its scope shows for a minute. ana runs AI Watch's drill
    from 10:30, where her rows show no a.doe, then from 10:00, where they do: the second
    run scans its own range, so alice and a.doe are one person there, as AI Watch counts
    them (owner rule 4: one source per number)."""
    LakeWriter(two["app"].state.engine._lake).write(
        _at_once([("proxy", "alice"), ("proxy2", "a.doe")])
    )
    ana, h = two["ana"], two["h"]
    s = ana.get("/api/ai/watch/summary", params={"days": 1}).json()
    assert _top(ana) == 1
    _drill(ana, h, s, AT + timedelta(minutes=30))
    assert _drill(ana, h, s, AT) == 1


def test_a_search_from_inside_a_minute_reads_that_minute(two: dict[str, Any]) -> None:  # noqa: F811
    """alice and a.doe log on at 10:00:40. A search from 10:00:30 reads them, and scans
    Identities from 10:00:30 too, not from the next whole minute, so it counts one person,
    as AI Watch does. The AI flow from 10:00:30 binds the whole map's aliases for the same
    test (`IdentityStore.match_aliases`), so it has one person too."""
    LakeWriter(two["app"].state.engine._lake).write(
        _at_once([("proxy", "alice"), ("proxy2", "a.doe")], AT + timedelta(seconds=40))
    )
    ana, h = two["ana"], two["h"]
    _view_people(two)
    s = ana.get("/api/ai/watch/summary", params={"days": 1}).json()
    assert _top(ana) == 1
    assert _drill(ana, h, s, AT + timedelta(seconds=30)) == 1
    q = {"mode": "ai", "kind": "service", "value": "perplexity",
         "start": (AT + timedelta(seconds=30)).isoformat(), "end": s["end"]}  # fmt: skip
    g = ana.get("/api/entities/graph", params=q).json()
    assert len([c for c in g["cards"] if c["lane"] == 0 and c["group"] == "People"]) == 1


def _view_people(two: dict[str, Any]) -> None:  # noqa: F811
    grant = {"view_ai_people": True}
    res = two["admin"].patch(f"/api/users/{two['ids']['ana']}", json=grant, headers=two["h"])
    assert res.status_code == 200, res.text


def test_a_page_never_counts_with_a_narrower_scan(two: dict[str, Any]) -> None:  # noqa: F811
    """alice and a.doe held IP three days ago. ana's timeline over one day keeps the
    Identities that day shows (no a.doe); her person page, timeline, and AI flow over seven
    days scan their own range, so alice and a.doe are one person on each, as AI usage
    counts them."""
    LakeWriter(two["app"].state.engine._lake).write(
        _at_once([("proxy", "alice"), ("proxy2", "a.doe")], AT - timedelta(days=3))
    )
    ana = two["ana"]
    _view_people(two)
    act = ana.get("/api/ai/activity", params={"days": 7}).json()
    assert {x["service_id"]: x["people"] for x in act["services"]}["perplexity"] == 1
    assert ana.get("/api/people/alice/timeline", params={"days": 1}).status_code == 200
    page = ana.get("/api/ai/people/alice/activity", params={"days": 7}).json()
    assert "perplexity" in {x["service_id"] for x in page["services"]}
    tl = ana.get("/api/people/alice/timeline", params={"days": 7}).json()
    assert [r for r in tl["rows"] if r["kind"] == "ai_first" and "erplexity" in r["title"]]
    q = {"mode": "ai", "kind": "service", "value": "perplexity",
         "start": (AT - timedelta(days=7)).isoformat()}  # fmt: skip
    g = ana.get("/api/entities/graph", params=q).json()
    assert {c["label"] for c in g["cards"] if c["lane"] == 0 and c["group"] == "People"} == {
        "alice"
    }
