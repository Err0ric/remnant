"""Every path that names the person behind an address reads the same look-back before its
range (`addresses.match_scope`, the longest cap): a hold that started before the range and
runs into it names its person on AI usage's rows and panels, AI Watch, the Inventory, the
address page, the person page, the timeline, and the AI flow alike, from events or from
the daily AI rollup. A hold that starts in the range, or ends before it, gives what it gave
before, and two names linked in Identities are one person across the look-back too."""

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from app.ai.rollup import AiRollup
from app.ai.usage import Usage
from app.engine.duckdb import QueryScope
from app.ingest.writer import LakeWriter
from app.search.ai_graph import ai_graph
from tests.integration.test_ai_activity import _now, lab  # noqa: F401  # fixtures
from tests.integration.test_ai_rollup import NO_ALIASES, _by_service, _dns
from tests.integration.test_ai_rollup import lab as rollup_lab  # noqa: F401  # fixture
from tests.integration.test_people_one_key import _event, two  # noqa: F401  # fixtures
from tests.integration.test_schedules import NOW, _lake_rows

IP = "10.0.0.9"
W0 = -22 * 60  # _event minutes from 2026-10-10 10:00: 2026-10-09 12:00, where days=1 starts
START, END = "2026-10-09T12:00:00+00:00", "2026-10-10T12:00:00+00:00"
ALICE = ("alice", "a.doe")  # `two` links the name a.doe to alice


def _logon(m: int, who: str = "alice") -> dict[str, Any]:
    return _event("proxy", who, m, template_id="windows_nxlog_json", class_uid=3002,
                  activity_id=1, status_id=1, src_endpoint_ip=IP)  # fmt: skip


def _vpn(m: int) -> dict[str, Any]:
    return _event("proxy", "alice", m, template_id="paloalto_globalprotect", activity_id=1,
                  unmapped=json.dumps({"private_ip": IP}))  # fmt: skip


def _use(m: int) -> dict[str, Any]:
    """IP, with no name or machine of its own, reaches Perplexity."""
    return _event("proxy", "", m, template_id="paloalto_threat", class_uid=4002, message="web",
                  actor_user_name=None, dst_endpoint_hostname="perplexity.ai",
                  src_endpoint_ip=IP)  # fmt: skip


# alice's holds of IP around one row of use, 12:10 to 12:50 on the range's first hour.
HOLDS = {
    "logon 30 min before": ([_logon(W0 - 30), _logon(W0 + 20)], True),
    "vpn 23 h before": ([_vpn(W0 - 23 * 60)], True),  # the longest cap, 24 h, reaches it
    "linked name before": ([_logon(W0 - 30, "a.doe"), _logon(W0 + 20)], True),  # one person
    "logon inside": ([_logon(W0 + 20)], False),  # alice from 12:20 only: possible
    "vpn 25 h before": ([_vpn(W0 - 25 * 60), _logon(W0 + 20)], False),  # ended at 11:00
}


@pytest.mark.parametrize("case", list(HOLDS))
def test_every_path_reads_the_same_look_back(two: dict[str, Any], case: str) -> None:  # noqa: F811
    """The reviewer's example of PR 863: AI usage's panels and AI Watch named alice, while
    the Activity row said possible, the person page, timeline, and address page showed
    nothing, and the AI flow named her for the 12:50 use only. An analyst gets the
    administrator's numbers."""
    holds, named = HOLDS[case]
    LakeWriter(two["app"].state.engine._lake).write([*holds, _use(W0 + 10), _use(W0 + 50)])
    two["app"].state.page_cache.clear()
    a, n = two["admin"], 1 if named else 0
    for c in (a, two["ana"]):
        act = c.get("/api/ai/activity", params={"days": 1}).json()
        assert act["start"] == START
        slices = {s["service_id"]: s["people"] for s in act["services"]}
        assert slices["perplexity"] == n  # the panels (Usage.days)
        row = next(r for r in act["rows"] if r["service_id"] == "perplexity")
        assert row["level"] == ("attributed" if named else "possible")  # the rows
        s = c.get("/api/ai/watch/summary", params={"days": 1}).json()
        assert {t["service_id"]: t["people"] for t in s["top"]}["perplexity"] == n
        inv = c.get("/api/ai/inventory", params={"days": 1}).json()
        assert {i["key"]: i["people"] for i in inv["items"]}["perplexity"] == n
        ai = c.get(f"/api/addresses/{IP}/sections/ai", params={"start": START, "end": END})
        found = [dict(zip(ai.json()["columns"], r, strict=True)) for r in ai.json()["rows"]]
        assert [(x["service"], x["people"]) for x in found] == [("Perplexity", n)]
    if named:
        assert row["person"] not in ALICE  # the analyst's is masked (D242); the level stays
    # The person page, timeline, and AI flow show people only with View people (D242).
    act = a.get("/api/ai/activity", params={"days": 1}).json()
    row = next(r for r in act["rows"] if r["service_id"] == "perplexity")
    assert (row["person"] in ALICE) is named  # a row gives a name as logged
    page = a.get("/api/ai/people/alice/activity", params={"days": 1}).json()
    assert ("perplexity" in {x["service_id"] for x in page["services"]}) is named
    tl = a.get("/api/people/alice/timeline", params={"days": 1}).json()
    first = [r for r in tl["rows"] if r["kind"] == "ai_first" and "erplex" in r["title"]]
    assert bool(first) is named
    q = {"mode": "ai", "kind": "service", "value": "perplexity", "start": START, "end": END}
    g = a.get("/api/entities/graph", params=q).json()
    # The AI flow matches each event on its own: alice's logon at 12:20 holds the 12:50 use
    # in every case, and only a hold from before the range names the 12:10 one.
    lane = {x["label"]: (x["group"], x["events"]) for x in g["cards"] if x["lane"] == 0}
    assert lane.pop("alice") == ("People", 2 if named else 1)
    assert [group for group, _ in lane.values()] == ([] if named else ["Addresses"])


def _user_id(at: datetime) -> list[dict[str, Any]]:
    """alice logs on to 10.0.0.5 by User-ID at `at` (a hold of up to 12 hours)."""
    return [
        {**r, "src_endpoint_ip": "10.0.0.5", "actor_user_name": "alice", "activity_id": 1}
        for r in _lake_rows("userid", "paloalto_userid", at, 1)
    ]


@pytest.mark.parametrize("minute", [0, 30])  # a whole day from the rollup; a head day
def test_the_rollup_reads_the_day_before_from_its_identity_file(
    rollup_lab: dict[str, Any],  # noqa: F811
    minute: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A range read from the daily AI rollup takes who had an address the day before from
    that day's identity file, never opening its events, and gives the answer events give:
    alice logged on at 20:00 the evening before, and her address reached ChatGPT at 00:40."""
    app, rollup = rollup_lab["app"], rollup_lab["rollup"]
    day = datetime(2026, 10, 8, tzinfo=NOW.tzinfo)
    LakeWriter(app.state.engine._lake).write(
        [*_user_id(day - timedelta(hours=4)), *_dns("dns_a", day + timedelta(minutes=40), 1)]
    )
    scope = QueryScope(None, day + timedelta(minutes=minute), NOW)
    engine, catalog = app.state.engine, app.state.ai_catalog
    live = _by_service(Usage(engine, catalog), scope)
    assert live["chatgpt"][1] == 1  # alice

    def flow(r: AiRollup | None) -> set[str]:
        g = ai_graph(engine, catalog, scope, "service", "chatgpt", None, r, aliases=NO_ALIASES)
        return {c.label for c in g.cards if c.lane == 0 and c.group == "People"}

    assert "alice" in flow(None)
    rollup.run()
    skipped: list[str] = []
    run = engine.run
    monkeypatch.setattr(
        engine, "run", lambda *a, **k: skipped.extend(k.get("skip_days") or ()) or run(*a, **k)
    )
    assert _by_service(app.state.ai_usage, scope) == live
    assert {"userid|2026-10-07", "dns_a|2026-10-07"} <= set(skipped)
    assert {"userid|2026-10-07", "dns_a|2026-10-07"} <= set(rollup.plan(scope)[0])
    assert "alice" in flow(rollup)
