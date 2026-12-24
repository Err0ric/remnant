"""A DNS lookup counts once (owner, 2026-11-27, D294): one per client, queried name, and
second, from whichever line kind the source logs (its client queries, or its answers when
it logs none), never the server's own query to a forwarder. The same count on AI usage, the
daily AI rollup, the Dashboard, the AI watch alert path, the AI flow, and the address page."""

import os
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ai import rollup as rollup_mod
from app.ai import usage as usage_mod
from app.ai.catalog import NON_USAGE
from app.ai.rollup import AiRollup
from app.ai.usage import Usage
from app.core.ids import new_event_id
from app.engine.ai_hosts import ONE_KIND
from app.engine.duckdb import QueryScope
from app.ingest.writer import LakeWriter
from app.search import rollup_status
from tests.integration.test_schedules import NOW, _lake_rows, make_lab

SERVER, FORWARDER = "dns01.corp.example", "203.0.113.53"
# (activity_id, src, dst, second of the minute) per record.
Rec = tuple[int, str | None, str | None, int]
# service: (source, template, name, records, lookups a day)
CASES: dict[str, tuple[str, str, str, list[Rec], int]] = {
    # A forwarding Windows DNS server: Rcv Q, Snd Q (to the forwarder), Rcv R, Snd R.
    "chatgpt": ("win_dns", "dns_windows", "chatgpt.com", [
        (1, "10.20.1.5", None, 0), (1, None, FORWARDER, 0), (2, None, FORWARDER, 0),
        (2, None, "10.20.1.5", 0),
    ], 1),
    # Unbound with queries and replies; the reply is logged in the next second.
    "claude": ("unbound_qr", "dns_unbound", "claude.ai", [
        (1, "10.20.1.6", None, 0), (2, "10.20.1.6", None, 1),
    ], 1),
    # Unbound with `log-replies` only: every lookup is a reply.
    "perplexity": ("unbound_r", "dns_unbound", "www.perplexity.ai", [
        (2, "10.20.1.9", None, 0), (2, "10.20.1.9", None, 30),
    ], 2),
    "deepseek": ("bind", "dns_bind", "chat.deepseek.com", [(1, "10.20.1.7", "10.20.0.53", 0)], 1),
    "microsoft_copilot": ("pdns", "dns_powerdns", "copilot.microsoft.com", [
        (1, "10.20.1.8", None, 0),
    ], 1),
    # One client asking the same name twice in one second, then again in another second.
    "openai_api": ("bind_twice", "dns_bind", "api.openai.com", [
        (1, "10.20.1.10", "10.20.0.53", 5), (1, "10.20.1.10", "10.20.0.53", 5),
        (1, "10.20.1.10", "10.20.0.53", 6),
    ], 2),
    # Two clients, the same name, the same second.
    "anthropic_api": ("pdns_two", "dns_powerdns", "api.anthropic.com", [
        (1, "10.20.1.11", None, 9), (1, "10.20.1.12", None, 9),
    ], 2),
    # A Windows DNS log of answers only (Response ticked alone): no client address is known,
    # so lookups count per name and second for the server as the machine. A forwarded
    # lookup whose two answers fall in different seconds is two.
    "google_ai_api": ("win_answers", "dns_windows", "generativelanguage.googleapis.com", [
        (2, None, FORWARDER, 10), (2, None, "10.20.1.20", 11),
    ], 2),
    # ... and two clients asking one name in one second are one.
    "github_copilot": ("win_answers", "dns_windows", "githubcopilot.com", [
        (2, None, "10.20.1.20", 20), (2, None, "10.20.1.21", 20),
    ], 1),
}  # fmt: skip
CLIENT_HOST, CLIENT_2 = "ws-0042.corp.example", "ws-0043.corp.example"
RANDOM = "xk7q9z2w4.example.org"
DAYS = (NOW - timedelta(days=2), NOW - timedelta(hours=1))  # a closed day and today
ONE = {"gemini": len(DAYS), "mistral": 2 * len(DAYS)}  # Sysmon 22; a client-side log
ONCE = {sid: c[4] * len(DAYS) for sid, c in CASES.items()} | ONE
# Before this change (main) every record counted as one use.
ROWS = {sid: len(c[3]) * len(DAYS) for sid, c in CASES.items()} | ONE


def _rows(source: str, template: str, at: datetime, n: int) -> list[dict[str, Any]]:
    return [{**r, "class_uid": 4003, "classification": "local_only"} for r in
            _lake_rows(source, template, at, n)]  # fmt: skip


@pytest.fixture
def lab(tmp_path: Any) -> dict[str, Any]:
    out = make_lab(tmp_path)
    app = out["app"]
    rows = []
    for at in DAYS:
        for source, template, name, records, _ in CASES.values():
            for r, (activity, src, dst, sec) in zip(
                _rows(source, template, at, len(records)), records, strict=True
            ):
                r.update(activity_id=activity, message=name, src_endpoint_ip=src,
                         dst_endpoint_ip=dst, device_hostname=SERVER,
                         time=at.replace(second=sec, microsecond=0))  # fmt: skip
                rows.append(r)
        # Sysmon event 22: the client machine's own record, no address on either side.
        (sysmon,) = _rows("win_sysmon", "windows_evtx", at, 1)
        sysmon.update(activity_id=1, message="DNS query", dst_endpoint_hostname="gemini.google.com",
                      device_hostname="LAPTOP-ALICE.corp.example")  # fmt: skip
        rows.append(sysmon)
        # A client-side DNS log: who asked by host name only, the resolver as destination.
        # Two machines asking one name in one second: two lookups.
        named = zip(_rows("client_dns", "client_dns", at, 2), (CLIENT_HOST, CLIENT_2), strict=True)
        for client, host in named:
            client.update(activity_id=1, message="chat.mistral.ai", src_endpoint_ip=None,
                          src_endpoint_hostname=host, dst_endpoint_ip="10.20.0.53",
                          time=at.replace(second=50, microsecond=0))  # fmt: skip
            rows.append(client)
        # A random-looking name asked twice in one second (the library's DGA query).
        for r in _rows("bind_rand", "dns_bind", at, 2):
            r.update(activity_id=1, message=RANDOM, src_endpoint_ip="10.20.1.13",
                     dst_endpoint_ip="10.20.0.53", time=at.replace(second=40, microsecond=0))  # fmt: skip
            rows.append(r)
    LakeWriter(app.state.engine._lake).write(rows)
    rollup: AiRollup = app.state.ai_rollup
    rollup._clock = lambda: NOW
    app.state.ai_watch._clock = lambda: NOW + timedelta(hours=1)
    out["rollup"] = rollup
    return out


def week() -> QueryScope:
    return QueryScope(None, NOW - timedelta(days=7), NOW + timedelta(hours=1))


def _events(usage: Usage) -> dict[str, int]:
    found, _ = usage.all_services(week())
    return {
        u.service.id: u.events
        for u in found
        if u.service.kind != NON_USAGE and u.service.id in ONCE
    }


def test_ai_usage_counts_each_lookup_once_from_events(lab: dict[str, Any]) -> None:
    """Before (main): every record counted, `ROWS`; Windows 4 a lookup, Unbound 2."""
    app = lab["app"]
    assert ROWS["chatgpt"] == 8 and ROWS["claude"] == 4
    assert _events(Usage(app.state.engine, app.state.ai_catalog)) == ONCE


def test_the_rollup_and_the_dashboard_count_the_same_once(lab: dict[str, Any]) -> None:
    lab["rollup"].run()
    closed = DAYS[0].date().isoformat()
    assert {f"unbound_r|{closed}", f"win_dns|{closed}"} <= set(lab["rollup"].covered(week()))
    usage = _events(lab["app"].state.ai_usage)
    assert usage == ONCE
    res = lab["admin"].get("/api/ai/watch/summary?days=7")
    assert res.status_code == 200, res.text
    top = {t["service_id"]: t["events"] for t in res.json()["top"] if t["service_id"] in ONCE}
    assert len(top) == 10 and top == {sid: usage[sid] for sid in top}  # the top 10 shown


def _built_by_main(lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The rollup as main built it (every record counted, its key the catalog alone), then
    the update: returns the closed days it covered."""
    rollup = lab["rollup"]
    new = usage_mod.rollup_build_sql

    def old(pairs: list[tuple[str, str]]) -> str:
        sql = new(pairs).replace(usage_mod.USE_ROW, usage_mod.NOT_BROWSER)
        return sql.replace(usage_mod.N_EXPR, "count(*)").replace(f"QUALIFY {ONE_KIND}", "")

    monkeypatch.setattr(AiRollup, "catalog_key", AiRollup._domains_key)
    monkeypatch.setattr(rollup_mod, "rollup_build_sql", old)
    rollup.run()
    rollup.refresh_today()
    covered: list[str] = rollup.covered(week())
    assert covered and rollup.today(week()) is not None
    assert _events(lab["app"].state.ai_usage) == ROWS
    monkeypatch.undo()
    return covered


# Kept closed days count as main did, today counts once: each case is on one of each.
MIXED = {sid: ROWS[sid] // 2 + ONCE[sid] // 2 for sid in ONCE}


def test_kept_days_stay_readable_until_the_corrected_ones_are_swapped_in(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner, 2026-11-27 (3): the corrected rollup is built in the background and swapped in
    when complete; meanwhile pages read the kept days (never events) and say so."""
    rollup, app = lab["rollup"], lab["app"]
    covered = _built_by_main(lab, monkeypatch)
    # After the update: closed days still come from the kept build, today from events.
    assert rollup.covered(week()) == covered and rollup.today(week()) is None
    assert _events(app.state.ai_usage) == MIXED
    assert rollup.rebuilding()
    for path in ("/api/ai/watch/summary?days=7", "/api/ai/activity?days=7", "/api/ai/inventory"):
        res = lab["admin"].get(path)
        assert res.status_code == 200 and res.json()["recalculating"] is True, path
    # A routine recalculation, not a fault: the Page rollups row keeps its state and says
    # how many days are left.
    kept = len(rollup._closed_days())
    health = rollup_status.status("ai_rollup", rollup, rollup_status.RunLog(), NOW)
    assert health.recalculating == (kept, 0) and "recalculat" not in (health.reason or "")
    report = rollup.run()  # builds every corrected day out of sight, then swaps them in
    assert report.built >= len(covered)
    assert rollup.covered(week()) == covered and not rollup.rebuilding()
    app.state.page_cache.clear()
    for path in ("/api/ai/activity?days=7", "/api/ai/inventory"):
        assert lab["admin"].get(path).json()["recalculating"] is False, path
    assert not (rollup.folder / rollup_mod.STAGE).exists()  # no second copy left
    assert _events(app.state.ai_usage) == ONCE


def test_a_rebuild_resumes_after_a_restart_and_a_late_day_is_built_in_place(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rollup, app = lab["rollup"], lab["app"]
    covered = _built_by_main(lab, monkeypatch)
    lake, folder = app.state.engine._lake, rollup.folder

    def restarted(budget: int) -> AiRollup:
        r = AiRollup(app.state.engine, app.state.ai_catalog, lake, folder, lambda: NOW, budget)
        app.state.ai_rollup = r  # what AI usage plans with
        app.state.ai_usage._rollup = r
        app.state.ai_usage.cache = None  # a restart starts with no kept answers
        return r

    first = restarted(2)
    staged = first.run()  # two corrected days staged, the rest still to build
    # Kept days are readable, so none is pending; two of them have their corrected copy.
    assert staged.built == 2 and staged.pending == 0
    assert first.recalculating() == (len(first._closed_days()), 2)
    assert first.rebuilding() and (folder / rollup_mod.STAGE).is_dir()
    assert first.covered(week()) == covered and _events(app.state.ai_usage) == MIXED
    # Late events on a kept day: that day is no longer kept; it is read from events, then
    # built in place by the rule now in force.
    closed = DAYS[0].date().isoformat()
    late = _rows("bind", "dns_bind", DAYS[0] + timedelta(minutes=30), 1)
    late[0].update(activity_id=1, message="chat.deepseek.com", src_endpoint_ip="10.20.1.7")
    LakeWriter(lake).write(late)
    assert f"bind|{closed}" not in first.covered(week())
    second = restarted(60)  # a restart in the middle: the staged days are kept
    report = second.run()
    assert report.built >= len(covered) - 2  # the rest staged, the late day built in place
    assert report.pending == 0
    assert second.covered(week()) == covered and not second.rebuilding()
    assert not (folder / rollup_mod.STAGE).exists()
    assert _events(app.state.ai_usage) == ONCE | {"deepseek": ONCE["deepseek"] + 1}


def test_a_stop_inside_a_swap_resumes_and_keeps_every_day(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of PR 766: a stop between a day's part file and its manifest, then a restart,
    must not lose that day's rows."""
    rollup, app = lab["rollup"], lab["app"]
    covered = _built_by_main(lab, monkeypatch)
    real = os.replace

    def stop_after_a_part(src: Any, dst: Any) -> None:
        real(src, dst)
        if rollup_mod.STAGE in str(src) and Path(dst).name == rollup_mod.PART:
            raise KeyboardInterrupt  # the server stops here

    monkeypatch.setattr(rollup_mod.os, "replace", stop_after_a_part)
    with pytest.raises(KeyboardInterrupt):
        rollup.run()
    monkeypatch.undo()
    assert rollup.covered(week()) == covered  # the moved part is read as its kept day
    restarted = AiRollup(
        app.state.engine, app.state.ai_catalog, app.state.engine._lake, rollup.folder,
        lambda: NOW,
    )  # fmt: skip
    app.state.ai_usage._rollup, app.state.ai_usage.cache = restarted, None
    restarted.run()
    assert restarted.covered(week()) == covered and not restarted.rebuilding()
    assert not (rollup.folder / rollup_mod.STAGE).exists()
    assert _events(app.state.ai_usage) == ONCE


def test_a_staged_day_goes_with_its_lake_day(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rollup, app = lab["rollup"], lab["app"]
    _built_by_main(lab, monkeypatch)
    small = AiRollup(
        app.state.engine, app.state.ai_catalog, app.state.engine._lake, rollup.folder,
        lambda: NOW, 1,
    )  # fmt: skip
    small.run()
    (staged,) = (rollup.folder / rollup_mod.STAGE).glob("source=*/day=*")
    shutil.rmtree(app.state.engine._lake / staged.parent.name / staged.name)  # retention
    assert small.run().removed >= 2  # the kept day and its staged copy
    assert not staged.exists()


def test_a_catalog_change_still_makes_kept_days_unreadable(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rollup, app = lab["rollup"], lab["app"]
    _built_by_main(lab, monkeypatch)
    table = app.state.ai_catalog.domain_table()
    monkeypatch.setattr(app.state.ai_catalog, "domain_table", lambda: table[:-1])
    assert rollup.covered(week()) == [] and not rollup.rebuilding()


def test_the_ai_watch_alert_path_reads_lookups_from_one_line_kind(lab: dict[str, Any]) -> None:
    """A Windows server's answers and its own forwarded query name no machine, and an
    answer-only source still raises its service."""
    app = lab["app"]
    sql = app.state.ai_watch._sql(NOW - timedelta(days=7))
    rows = app.state.engine.run(sql, QueryScope(None), timeout_s=30.0).rows
    machines: dict[str, set[str]] = {}
    for _src, kind, name, _who, machine, *_ in rows:
        if kind == "service":
            machines.setdefault(name, set()).add(machine)
    assert machines["chatgpt"] == {"10.20.1.5"}  # never the DNS server
    assert machines["claude"] == {"10.20.1.6"}
    assert machines["perplexity"] == {"10.20.1.9"}
    assert machines["mistral"] == {CLIENT_HOST, CLIENT_2}  # asked by host name: not onward
    # Answers only: no client is known, so the server is the machine.
    assert machines["google_ai_api"] == machines["github_copilot"] == {SERVER}


def test_a_check_that_starts_inside_a_lookup_never_raises_the_dns_server(
    lab: dict[str, Any],
) -> None:
    """Each line is stamped on its own: when a check's cursor is the client's query, the
    next check reads only that lookup's answers, and must still see the query (D294)."""
    app = lab["app"]
    at = NOW - timedelta(minutes=10)
    lines = [(1, "10.20.1.77", None), (1, None, FORWARDER), (2, None, FORWARDER),
             (2, None, "10.20.1.77")]  # fmt: skip
    rows = _rows("win_dns", "dns_windows", at, len(lines))
    for i, (r, (activity, src, dst)) in enumerate(zip(rows, lines, strict=True)):
        r.update(activity_id=activity, message="mistral.ai", src_endpoint_ip=src,
                 dst_endpoint_ip=dst, device_hostname=SERVER, time=at,
                 time_observed=at + timedelta(milliseconds=i))  # fmt: skip
    LakeWriter(app.state.engine._lake).write(rows)

    def machines(since: datetime) -> set[str]:
        sql = app.state.ai_watch._sql(since)
        got = app.state.engine.run(sql, QueryScope(None), timeout_s=30.0).rows
        return {m for _s, kind, name, _w, m, *_ in got if kind == "service" and name == "mistral"}

    assert machines(at - timedelta(seconds=1)) == {"10.20.1.77"}
    assert machines(at) == set()  # the cursor on the query: its answers stay out


def test_the_ai_flow_counts_each_lookup_once(lab: dict[str, Any]) -> None:
    span = {"start": (NOW - timedelta(days=7)).isoformat(), "end": NOW.isoformat()}
    g = lab["admin"].get("/api/entities/graph", params={"mode": "ai", **span})
    assert g.status_code == 200, g.text
    cards = g.json()["cards"]
    # Read live from events (no rollup day built): the network rows, once per lookup, by
    # the client each lookup names. The DNS server is a machine only for the log of answers
    # alone (3 lookups a day), never for a forwarded query or a query-logging source's answers.
    clients = {c["label"]: c["events"] for c in cards if c["lane"] == 0}
    assert clients[SERVER] == (2 + 1) * len(DAYS)
    want: dict[str, int] = {}
    for _source, _t, _name, records, n in CASES.values():
        ips = sorted({src for _a, src, _d, _s in records if src})
        for ip in ips:
            want[ip] = want.get(ip, 0) + n * len(DAYS) // len(ips)
    shown = {ip: n for ip, n in clients.items() if ip in want}  # the lane shows the first few
    assert {"10.20.1.9", "10.20.1.10"} <= set(shown)  # answers only; twice in one second
    assert shown == {ip: want[ip] for ip in shown}


def test_the_address_page_names_count_each_lookup_once(lab: dict[str, Any], tmp_path: Any) -> None:
    # The section runs for a caller with a source of a DNS template (`requires`).
    (tmp_path / "logs" / "unbound").mkdir()
    body = {"source_id": "unbound_qr", "format": "syslog", "path": str(tmp_path / "logs" / "unbound"),
            "template_id": "dns_unbound"}  # fmt: skip
    assert lab["admin"].post("/api/sources", json=body, headers=lab["h"]).status_code == 201
    span = {"start": (NOW - timedelta(days=7)).isoformat(), "end": NOW.isoformat()}

    def names(ip: str) -> list[tuple[str, int]]:
        res = lab["admin"].get(f"/api/addresses/{ip}/sections/dns", params=span)
        assert res.status_code == 200, res.text
        s = res.json()
        got = [dict(zip(s["columns"], r, strict=True)) for r in s["rows"]]
        return [(r["name"], r["queries"]) for r in got]

    assert names("10.20.1.6") == [("claude.ai", 2)]  # a query and a later reply: was 4
    assert names("10.20.1.9") == [("www.perplexity.ai", 4)]  # replies only, two a day
    assert names("10.20.1.10") == [("api.openai.com", 4)]  # two in one second: was 6


def _span() -> dict[str, str]:
    return {"start": (NOW - timedelta(days=7)).isoformat(), "end": NOW.isoformat()}


def test_a_windows_log_of_answers_only_counts_per_name_and_second_for_the_server(
    lab: dict[str, Any],
) -> None:
    """No client address is known: a forwarded lookup whose answers fall in two seconds is
    two, two clients asking one name in one second are one, and the server is the machine."""
    found, _ = Usage(lab["app"].state.engine, lab["app"].state.ai_catalog).all_services(week())
    got = {u.service.id: (u.events, u.top_machines) for u in found}
    assert got["google_ai_api"] == (2 * len(DAYS), [SERVER])
    assert got["github_copilot"] == (1 * len(DAYS), [SERVER])


def _register(lab: dict[str, Any], tmp_path: Any) -> None:
    """The address page's sections run for a caller with a source of a DNS template."""
    folder = tmp_path / "logs" / "unbound"
    folder.mkdir(exist_ok=True)
    body = {"source_id": "unbound_qr", "format": "syslog", "path": str(folder),
            "template_id": "dns_unbound"}  # fmt: skip
    assert lab["admin"].post("/api/sources", json=body, headers=lab["h"]).status_code == 201


def test_a_link_opens_the_records_its_count_was_read_from(
    lab: dict[str, Any], tmp_path: Any
) -> None:
    """Unbound with queries and replies: the count and its Logs link read the query lines
    only (records equal lookups here, since no record repeats within a second)."""
    _register(lab, tmp_path)
    span = _span()

    def section(name: str) -> list[tuple[int, str]]:
        res = lab["admin"].get(f"/api/addresses/10.20.1.6/sections/{name}", params=span)
        assert res.status_code == 200, res.text
        s = res.json()
        col = "queries" if name == "dns" else "events"
        return [(dict(zip(s["columns"], r, strict=True))[col], link)
                for r, link in zip(s["rows"], s["links"], strict=True)]  # fmt: skip

    for name in ("dns", "ai"):
        ((count, link),) = section(name)
        assert count == 2
        res = lab["admin"].post("/api/query", json={"sql": link, **span}, headers=lab["h"])
        assert res.status_code == 200, res.text
        assert len(res.json()["rows"]) == count, name  # the replies stay out


def test_the_library_dns_queries_count_lookups_per_second(lab: dict[str, Any]) -> None:
    """Each fails if its per-second count is taken out: the same name twice in one second
    from one client (api.openai.com, RANDOM), and two answers in one second with no client
    (githubcopilot.com) are one lookup each."""
    from app.search.library import LIBRARY_DIR, load_dir
    from app.search.params import bind, compile_sql, identity_values

    start, end = NOW - timedelta(days=7), NOW + timedelta(hours=1)
    queries = {f"{p.id}/{q.id}": q for p in load_dir(LIBRARY_DIR) for q in p.queries}

    def run(ref: str, given: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        q = queries[ref]
        values = bind(q.params, given or {}, start, end, q.sql) | identity_values(q.sql, None)
        res = lab["app"].state.engine.run(compile_sql(q.sql), QueryScope(None, start, end), values)
        return [dict(zip(res.columns, r, strict=True)) for r in res.rows]

    by_service = {r["service"]: r["queries"] for r in run("dns_ai/ai_services_dns")}
    assert (by_service["OpenAI API"], by_service["GitHub Copilot"]) == (4, 2)
    device = {
        (r["device"], r["service"]): r["queries"] for r in run("dns_ai/ai_services_by_device")
    }
    assert device[("10.20.1.10", "OpenAI API")] == 4
    top = {r["name"]: r["queries"] for r in run("dns_ai/dns_top_domains")}
    assert (top["api.openai.com"], top["githubcopilot.com"], top[RANDOM]) == (4, 2, 2)
    odd = {r["name"]: r["queries"] for r in run("dns_ai/dns_random_looking_names")}
    assert odd[RANDOM] == 2
    names = run("addresses/dns_names_from_ip", {"ip": "10.20.1.10"})
    assert [(r["name"], r["queries"]) for r in names] == [("api.openai.com", 4)]


def test_the_activity_by_hour_link_opens_the_counted_records(lab: dict[str, Any]) -> None:
    """Unbound with queries and replies: the row's link opens its query lines only."""
    from app.ai.activity import events_sql

    app = lab["app"]
    sql = events_sql(app.state.ai_catalog.domain_table(), "claude", ["10.20.1.6"], [])
    lo, hi = (NOW - timedelta(days=7)).isoformat(), (NOW + timedelta(hours=1)).isoformat()
    sql = sql.replace("{from}", lo).replace("{to}", hi)
    rows = app.state.engine.run(sql, QueryScope(None, NOW - timedelta(days=7), NOW)).rows
    assert len(rows) == ONCE["claude"]  # was 4 with the replies


def _replies_only_client(lab: dict[str, Any]) -> None:
    """A client with only replies on a source whose other clients' queries are logged (a
    resolver whose query log was turned on partway, or two resolvers in one source)."""
    for at in DAYS:
        (r,) = _rows("unbound_qr", "dns_unbound", at, 1)
        r.update(activity_id=2, message="claude.ai", src_endpoint_ip="10.20.1.30",
                 time=at.replace(second=33, microsecond=0))  # fmt: skip
        LakeWriter(lab["app"].state.engine._lake).write([r])


def test_one_address_takes_the_line_kind_of_its_sources_whole_day(
    lab: dict[str, Any], tmp_path: Any
) -> None:
    """Review of PR 766: the address page's AI services, its link, and Names looked up all
    read the source's day: its queries count, so this client's replies count for none."""
    _replies_only_client(lab)
    _register(lab, tmp_path)
    span = _span()
    for name in ("ai", "dns"):
        res = lab["admin"].get(f"/api/addresses/10.20.1.30/sections/{name}", params=span)
        assert res.status_code == 200, res.text
        assert res.json()["rows"] == [], name
    assert _events(Usage(lab["app"].state.engine, lab["app"].state.ai_catalog)) == ONCE


def test_the_ai_flow_for_one_machine_takes_the_line_kind_of_the_whole_day(
    lab: dict[str, Any],
) -> None:
    """The flow focused on the forwarding Windows DNS server reads only its rows: its
    answers on a source that logs queries never make it a machine using ChatGPT."""
    span = {"start": (NOW - timedelta(days=7)).isoformat(), "end": NOW.isoformat()}
    g = lab["admin"].get(
        "/api/entities/graph", params={"mode": "ai", "kind": "user", "value": SERVER, **span}
    )
    assert g.status_code == 200, g.text
    labels = {c["label"] for c in g.json()["cards"]}
    assert "ChatGPT" not in labels  # its answers and forwarded query on win_dns
    assert {"Gemini API", "GitHub Copilot"} & labels  # the log of answers alone is its


def test_the_library_dns_queries_key_a_client_by_host_name_too(lab: dict[str, Any]) -> None:
    """Two machines named only by host name asking one name in one second: two lookups,
    as AI usage counts them (review of PR 766)."""
    from app.search.library import LIBRARY_DIR, load_dir
    from app.search.params import bind, compile_sql, identity_values

    start, end = NOW - timedelta(days=7), NOW + timedelta(hours=1)
    queries = {f"{p.id}/{q.id}": q for p in load_dir(LIBRARY_DIR) for q in p.queries}

    def run(ref: str) -> list[dict[str, Any]]:
        q = queries[ref]
        values = bind(q.params, {}, start, end, q.sql) | identity_values(q.sql, None)
        res = lab["app"].state.engine.run(compile_sql(q.sql), QueryScope(None, start, end), values)
        return [dict(zip(res.columns, r, strict=True)) for r in res.rows]

    assert {r["service"]: r["queries"] for r in run("dns_ai/ai_services_dns")}["Mistral"] == 4
    top = {r["name"]: (r["queries"], r["clients"]) for r in run("dns_ai/dns_top_domains")}
    assert top["chat.mistral.ai"] == (4, 2)


def test_the_ai_watch_check_reads_a_busy_dns_source_well_inside_its_cap(
    lab: dict[str, Any],
) -> None:
    """A source that logs queries and answers, tens of thousands a day: the check of the
    last hour decides each answer by its source's day once, not once per answer (it timed
    out at 30 s on such a source and then failed every hour)."""
    app = lab["app"]
    watch = app.state.ai_watch
    day = NOW.replace(hour=0)
    (base,) = _rows("dns_busy", "dns_unbound", day, 1)
    rows = []
    for i in range(60_000):
        at = day + timedelta(seconds=i * 13 * 3600 // 60_000)
        client = f"10.20.{i % 200 // 100}.{i % 100 + 1}"
        name = "chatgpt.com" if i % 50 == 0 else f"n{i % 997}.example.org"
        rows.append({**base, "event_id": new_event_id(), "activity_id": 1 + i % 2,
                     "message": name, "src_endpoint_ip": client, "device_hostname": SERVER,
                     "time": at, "time_observed": at})  # fmt: skip
    LakeWriter(app.state.engine._lake).write(rows)
    start = time.monotonic()
    watch._check_events(watch.settings(), NOW + timedelta(hours=1))
    assert time.monotonic() - start < 10.0
    with app.state.meta.connect() as con:
        cursor = con.execute("SELECT cursor FROM ai_watch WHERE id = 1").fetchone()["cursor"]
    assert datetime.fromisoformat(cursor) > NOW + timedelta(minutes=59)  # it moved
