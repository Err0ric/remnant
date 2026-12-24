"""What was made or kept while a person could read a source is not given to them once they
no longer may (CLAUDE.md rule 13; owner, 2026-12-23): every surface that returns stored,
cached, or freshly read data, after each way of losing access.

ana reads win_dc through one thing only: the group Both, or being an administrator. lin_auth
she keeps. Each surface is opened first while she may (it must show win_dc, or the test
would prove nothing), then again after the change."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest

from app.ingest.normalizer import Normalizer, SourceSpec
from app.ingest.records import DecodedLine
from app.ingest.writer import LakeWriter
from tests.integration.test_report_equals_pages import _added_before
from tests.integration.test_schedules import NOW, WIN_ID, make_lab

LOST = "win_dc"
ALL = "SELECT source_id, count(*) AS n FROM events GROUP BY 1 ORDER BY 1"
DAY = {"start": (NOW - timedelta(days=30)).isoformat(), "end": NOW.isoformat()}


@pytest.fixture
def lab(tmp_path: Any, pin_now: Callable[[datetime], None]) -> dict[str, Any]:
    pin_now(NOW)
    out = make_lab(tmp_path)
    _added_before(out)
    app, admin, h = out["app"], out["admin"], out["h"]
    # AI traffic in win_dc, so the AI pages have something of it to show.
    norm = Normalizer(
        SourceSpec(source_id=LOST, format="json", classification="local_only"),
        clock=lambda: NOW,
    )
    rows = []
    for i in range(6):
        at = (NOW - timedelta(hours=i + 1)).isoformat()
        line = json.dumps({"time": at, "message": f"lookup {i}"})
        row = norm.normalize(DecodedLine(text=line, bytes_invalid=False, truncated=False))
        assert row is not None
        row["dst_endpoint_hostname"] = "api.openai.com"
        row["src_endpoint_ip"] = "192.0.2.77"
        rows.append(row)
    LakeWriter(tmp_path / "data" / "lake").write(rows)
    with app.state.meta.connect() as con:
        con.executemany(
            "INSERT OR REPLACE INTO retention_marks VALUES (?, '2026-08-01', ?)",
            [(s, NOW.isoformat()) for s in (LOST, "lin_auth")],
        )
    out["both"] = admin.post("/api/groups", json={"name": "Both"}, headers=h).json()["group_id"]
    mcp = {"enabled": True, "endpoint_local": True}
    assert admin.put("/api/mcp/settings", json=mcp, headers=h).status_code == 200
    app.state.alert_items._clock = out["clock"]
    return out


# --- the ways to lose access ---------------------------------------------------------------


def _patch(lab: dict[str, Any], **body: Any) -> None:
    res = lab["admin"].patch(f"/api/users/{lab['ids']['ana']}", json=body, headers=lab["h"])
    assert res.status_code == 200, res.text


def _both(lab: dict[str, Any], sources: list[str]) -> None:
    url = f"/api/groups/{lab['both']}"
    ana = {"user_ids": [lab["ids"]["ana"]]}
    assert lab["admin"].put(f"{url}/members", json=ana, headers=lab["h"]).status_code == 200
    res = lab["admin"].put(f"{url}/sources", json={"source_ids": sources}, headers=lab["h"])
    assert res.status_code == 200, res.text


def _sign_out(lab: dict[str, Any]) -> None:
    url = f"/api/users/{lab['ids']['ana']}/signout"
    assert lab["admin"].post(url, headers=lab["h"]).status_code < 300


@dataclass(frozen=True)
class Way:
    may: Callable[[dict[str, Any]], None]  # how ana reads win_dc at first
    lose: Callable[[dict[str, Any]], None]
    refused: bool  # every request is refused after it


READS = lambda lab: _both(lab, [LOST, "lin_auth"])  # noqa: E731
WAYS = {
    "source removed": Way(READS, lambda lab: _both(lab, []), False),
    "demoted": Way(lambda lab: _patch(lab, role="admin"), lambda lab: _patch(lab, role="analyst"),
                   False),
    "disabled": Way(READS, lambda lab: _patch(lab, disabled=True), True),
    "signed out": Way(READS, _sign_out, True),
}  # fmt: skip


# --- the surfaces --------------------------------------------------------------------------

Open = Callable[[], Any]


def _get(lab: dict[str, Any], path: str, **params: Any) -> Open:
    return lambda: lab["ana"].get(f"/api{path}", params=params)


def _post(lab: dict[str, Any], path: str, body: Any) -> Open:
    return lambda: lab["ana"].post(f"/api{path}", json=body)


def _report(lab: dict[str, Any]) -> str:
    res = lab["ana"].post("/api/reports", json={"month": "2026-09"})
    assert res.status_code == 201, res.text
    return str(res.json()["report_id"])


def _rule_run(lab: dict[str, Any]) -> str:
    res = lab["ana"].post(f"/api/rules/{WIN_ID}/run", json=DAY)
    assert res.status_code == 200 and res.json()["match_count"], res.text
    return str(res.json()["run_id"])


def _search(lab: dict[str, Any]) -> None:
    body = {"id": "by_source", "name": "By source", "sql": ALL, "visibility": "shared"}
    assert lab["ana"].post("/api/searches", json=body).status_code == 201


def _schedule(lab: dict[str, Any]) -> tuple[str, str]:
    _search(lab)
    body = {"kind": "search", "target_id": "by_source", "cron": "daily",
            "lookback_minutes": 43200, "shared": True, "threshold_kind": "above", "threshold_value": 0}  # fmt: skip
    res = lab["ana"].post("/api/schedules", json=body)
    assert res.status_code == 201, res.text
    sid = res.json()["schedule_id"]
    run = lab["ana"].post(f"/api/schedules/{sid}/run")
    assert run.status_code == 200, run.text
    return sid, run.json()["run_id"]


def _alert(lab: dict[str, Any], subject: str = WIN_ID) -> str:
    item = lab["app"].state.alert_items.raise_item(
        "rule", subject, f"Failed logon on {LOST}", ref_id="r", sources=[LOST],
        range_start=DAY["start"], range_end=DAY["end"],
    )  # fmt: skip
    return str(item.item_id)


def _mcp(sql: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "run_query", "arguments": {"sql": sql}}}  # fmt: skip


SURFACES: dict[str, Callable[[dict[str, Any]], Open]] = {
    "report": lambda lab: _get(lab, f"/reports/{_report(lab)}"),
    "report print": lambda lab: _post(lab, f"/reports/{_report(lab)}/print", {}),
    "rule run": lambda lab: _get(lab, f"/rules/runs/{_rule_run(lab)}"),
    "rule matches": lambda lab: _get(lab, f"/rules/runs/{_rule_run(lab)}/matches"),
    "scheduled result": lambda lab: _get(lab, "/schedules/{}/runs/{}".format(*_schedule(lab))),
    "alert": lambda lab: _get(lab, f"/alerts/{_alert(lab)}"),
    "alert events": lambda lab: _get(lab, f"/alerts/{_alert(lab, 'ext:x')}/events"),
    "saved search run": lambda lab: (_search(lab), _post(lab, "/searches/by_source/run", DAY))[1],
    "search": lambda lab: _post(lab, "/query", {"sql": ALL}),
    "search export": lambda lab: _post(lab, "/query/export", {"sql": ALL}),
    "API token, MCP": lambda lab: _post(lab, "/mcp", _mcp(ALL)),
    "sources": lambda lab: _get(lab, "/sources"),
}

# Lists and cached pages: what bob, who never read win_dc, gets is what ana must get.
PAGES: dict[str, Callable[[dict[str, Any]], tuple[str, dict[str, Any]]]] = {
    "report list": lambda lab: (_report(lab), ("/reports", {}))[1],
    "rule runs": lambda lab: (_rule_run(lab), ("/rules/runs", {}))[1],
    "scheduled results": lambda lab: (_schedule(lab), ("/schedules", {}))[1],
    "alerts": lambda lab: (_alert(lab), ("/alerts", {}))[1],
    "alert lines": lambda lab: (_alert(lab), ("/alerts/lines", {}))[1],
    "alert count": lambda lab: (_alert(lab), ("/alerts/count", {}))[1],
    "alert metrics": lambda lab: (_alert(lab), ("/alerts/metrics", {}))[1],
    "Dashboard (cached)": lambda lab: ("/dashboard/sections", {"window": "7d"}),
    "Overview (cached)": lambda lab: ("/overview", {}),
    "AI usage (cached)": lambda lab: ("/ai/activity", DAY),
    "AI Inventory": lambda lab: ("/ai/inventory", {}),
    "AI Inventory count (cached)": lambda lab: ("/ai/inventory/count", {}),
    "AI Inventory export": lambda lab: ("/ai/inventory/export", {"format": "json"}),
}
MOVING = {"generated_at", "elapsed_ms", "mine", "computed_at", "as_of", "age_s"}


def _still(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: _still(v) for k, v in x.items() if k not in MOVING}
    return [_still(v) for v in x] if isinstance(x, list) else x


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("surface", SURFACES)
def test_nothing_of_a_lost_source_is_opened(lab: dict[str, Any], surface: str, way: str) -> None:
    w = WAYS[way]
    w.may(lab)
    opened = SURFACES[surface](lab)
    first = opened()
    assert first.status_code in (200, 204), first.text
    bare = {"report print": 404, "alert events": 403}  # nothing to name the source in
    assert surface in bare or LOST in first.text, "it must show the source at first"
    w.lose(lab)
    after = opened()
    if w.refused:
        assert after.status_code == 401
    elif surface in bare:
        assert after.status_code == bare[surface]
    else:
        assert LOST not in after.text


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("page", PAGES)
def test_a_page_is_what_someone_who_never_read_it_gets(
    lab: dict[str, Any], page: str, way: str
) -> None:
    w = WAYS[way]
    w.may(lab)
    path, params = PAGES[page](lab)

    def body(who: str) -> Any:
        res = lab[who].get(f"/api{path}", params=params)
        assert res.status_code == 200, res.text
        return _still(res.json())

    assert body("ana") != body("bob"), "ana must see more than bob at first"
    # The change itself empties the page cache; a cache kept through it must not show it either.
    lab["app"].state.page_cache.clear = lambda: None
    body("ana")
    w.lose(lab)
    if w.refused:
        assert lab["ana"].get(f"/api{path}", params=params).status_code == 401
    else:
        assert body("ana") == body("bob")


# --- what runs on its own ------------------------------------------------------------------


def _due(lab: dict[str, Any]) -> str:
    """ana's scheduled search over win_dc, due now, with one earlier run."""
    sid, _ = _schedule(lab)
    lab["clock"].now += timedelta(minutes=1)  # the next run is the newest
    with lab["app"].state.meta.connect() as con:
        con.execute("UPDATE schedules SET next_run_at = ?", (lab["clock"].now.isoformat(),))
        con.execute("DELETE FROM alert_items")
    return sid


def _runs(lab: dict[str, Any], sid: str) -> list[dict[str, Any]]:
    rows = lab["admin"].get("/api/schedules").json()
    runs: list[dict[str, Any]] = next(s for s in rows if s["schedule_id"] == sid)["recent"]
    return runs


@pytest.mark.parametrize("way", ["source removed", "demoted", "disabled"])
def test_a_scheduled_search_stops_and_raises_nothing(lab: dict[str, Any], way: str) -> None:
    WAYS[way].may(lab)
    sid = _due(lab)
    WAYS[way].lose(lab)
    lab["app"].state.schedules.tick()
    last = _runs(lab, sid)[0]
    assert (last["status"], last["row_count"]) == ("paused", None)
    assert lab["admin"].get("/api/alerts").json()["items"] == []


@pytest.mark.parametrize("way", ["source removed", "demoted", "disabled"])
def test_a_scheduled_search_that_loses_access_while_it_runs(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    WAYS[way].may(lab)
    sid = _due(lab)
    engine, run = lab["app"].state.engine, lab["app"].state.engine.run

    def then_lose(*args: Any, **kw: Any) -> Any:
        got = run(*args, **kw)
        if kw.get("name") == "schedule.run":
            WAYS[way].lose(lab)
        return got

    monkeypatch.setattr(engine, "run", then_lose)
    lab["app"].state.schedules.tick()
    monkeypatch.setattr(engine, "run", run)
    # It read the source while its owner still could; what it kept opens only for readers.
    res = lab["bob"].get(f"/api/schedules/{sid}/runs/{_runs(lab, sid)[0]['run_id']}")
    assert LOST not in res.text and LOST not in lab["bob"].get("/api/alerts").text
    if way != "disabled":
        res = lab["ana"].get(f"/api/schedules/{sid}/runs/{_runs(lab, sid)[0]['run_id']}")
        assert LOST not in res.text and LOST not in lab["ana"].get("/api/alerts").text


@pytest.mark.parametrize("way", ["demoted", "disabled"])
def test_the_monthly_report_is_not_made_for_an_owner_who_may_not(
    lab: dict[str, Any], way: str
) -> None:
    WAYS["demoted"].may(lab)  # only an administrator can own it
    res = lab["ana"].put("/api/reports/monthly-run", json={"on": True})
    assert res.status_code == 200, res.text
    WAYS[way].lose(lab)
    lab["app"].state.monthly_run.tick()
    assert lab["admin"].get("/api/reports").json()["reports"] == []


@pytest.mark.parametrize("way", ["source removed", "demoted", "disabled"])
def test_a_page_kept_fresh_is_dropped(lab: dict[str, Any], way: str) -> None:
    WAYS[way].may(lab)
    path = "/api/dashboard/sections?window=7d"
    assert lab["ana"].get(path).status_code == 200
    refresher = lab["app"].state.refresher
    assert refresher.tick() == 1
    WAYS[way].lose(lab)
    assert refresher.tick() == 0 and not refresher._watched


@pytest.mark.parametrize("way", WAYS)
def test_an_mcp_batch_gives_nothing_once_access_is_lost(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    WAYS[way].may(lab)
    engine, run = lab["app"].state.engine, lab["app"].state.engine.run
    reads: list[int] = []

    def then_lose(*args: Any, **kw: Any) -> Any:
        got = run(*args, **kw)
        if "GROUP BY 1 ORDER BY 1" in str(args[0]):
            reads.append(1)
            if len(reads) == 1:
                WAYS[way].lose(lab)
        return got

    monkeypatch.setattr(engine, "run", then_lose)
    res = lab["ana"].post("/api/mcp", json=[{**_mcp(ALL), "id": i} for i in range(3)])
    assert reads and res.status_code in (401, 403) and LOST not in res.text


def test_an_mcp_batch_reads_no_source_gained_since_it_began(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its answer is checked against what the caller could read at the start: a source given
    and taken away meanwhile would pass."""
    _both(lab, ["lin_auth"])
    server = lab["app"].state.mcp
    handle = server.handle

    def meanwhile(*args: Any) -> Any:
        _both(lab, ["lin_auth", LOST])
        got = handle(*args)
        _both(lab, ["lin_auth"])
        return got

    monkeypatch.setattr(server, "handle", meanwhile)
    res = lab["ana"].post("/api/mcp", json=[_mcp(ALL)])
    assert res.status_code == 200 and "lin_auth" in res.text and LOST not in res.text


def test_an_auditor_who_becomes_an_analyst_loses_the_audit_log(lab: dict[str, Any]) -> None:
    _patch(lab, role="admin")
    path = "/api/audit/events/export"
    assert lab["ana"].get("/api/audit/events").status_code == 200
    export = lab["ana"].get(path)
    assert export.status_code == 200, export.text
    _patch(lab, role="analyst")
    assert lab["ana"].get("/api/audit/events").status_code == 403
    assert lab["ana"].get(path).status_code == 403
