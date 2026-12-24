"""GET /api/overview (ADR-0008): numbers read as the viewer, cached, audited once."""

import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.integration.test_schedules import WIN_ID, make_lab, run_now, schedule


@pytest.fixture
def lab(tmp_path: Path) -> dict[str, Any]:
    out = make_lab(tmp_path)
    out["app"].state.overview._clock = out["clock"]
    return out


def fresh(lab: dict[str, Any]) -> None:
    lab["app"].state.overview._cache.clear()


def audits(lab: dict[str, Any], user: str) -> int:
    with sqlite3.connect(lab["db"]) as db:
        (n,) = db.execute(
            "SELECT count(*) FROM audit_log WHERE action = 'overview.view' AND user_id = ?",
            (lab["ids"].get(user, user),),
        ).fetchone()
    return int(n)


def test_volume_matches_a_direct_query_and_covers_24_hours(lab: dict[str, Any]) -> None:
    o = lab["admin"].get("/api/overview").json()
    assert len(o["hours"]) == 24 and o["hours"][-1] == "2026-10-10T12:00:00+00:00"
    totals = {v["source_id"]: sum(v["counts"]) for v in o["volume"]}
    assert set(totals) == {"lin_auth", "win_dc"} and all(n > 0 for n in totals.values())
    res = (
        lab["admin"]
        .post(
            "/api/query",
            json={
                "sql": "SELECT source_id, count(*) FROM events GROUP BY 1 ORDER BY 1",
                "start": o["hours"][0],
                "end": o["generated_at"],
            },
            headers=lab["h"],
        )
        .json()
    )
    assert {r[0]: r[1] for r in res["rows"]} == totals
    states = {s["source_id"]: s["state"] for s in o["sources"]}
    assert states == {"lin_auth": "reading", "win_dc": "reading"}
    assert all(s["last_event_at"] for s in o["sources"])


def test_analysts_see_only_their_sources_and_no_alert_health(lab: dict[str, Any]) -> None:
    o = lab["ana"].get("/api/overview").json()
    assert [v["source_id"] for v in o["volume"]] == ["lin_auth"]
    assert [s["source_id"] for s in o["sources"]] == ["lin_auth"]
    assert o["alerts"] is None
    assert lab["admin"].get("/api/overview").json()["alerts"] == {
        "targets": [],
        "failed_deliveries": 0,
    }


def test_detections_leave_out_runs_the_viewer_cannot_read(lab: dict[str, Any]) -> None:
    s = schedule(lab["admin"], lab["h"], kind="rule", target_id=WIN_ID, shared=True).json()
    run_now(lab, lab["admin"], s["schedule_id"], lab["h"])
    (d,) = lab["admin"].get("/api/overview").json()["detections"]
    assert (d["kind"], d["name"], d["count"]) == ("rule", "Failed logon", 6)
    assert lab["ana"].get("/api/overview").json()["detections"] == []


def test_flagged_searches_and_paused_schedules_are_listed(lab: dict[str, Any]) -> None:
    sid = schedule(lab["ana"], shared=True, threshold_kind="above", threshold_value=0).json()[
        "schedule_id"
    ]
    run_now(lab, lab["ana"], sid)
    lab["ana"].patch(f"/api/schedules/{sid}", json={"paused": True})
    o = lab["bob"].get("/api/overview").json()
    (d,) = o["detections"]
    assert (d["kind"], d["schedule_id"], d["count"]) == ("search", sid, 1)
    assert [p["schedule_id"] for p in o["paused"]] == [sid]
    # Ana paused it herself: listed, and marked as her choice, so the Dashboard does not
    # report it as detection that stopped (D236 is about pauses nobody chose).
    assert [p["by_person"] for p in o["paused"]] == [True]
    # A pause the system made carries its own reason, and is not marked as a person's.
    with lab["app"].state.meta.connect() as con:
        con.execute(
            "UPDATE schedules SET paused_reason = ? WHERE schedule_id = ?",
            ("The owner no longer has access to every source", sid),
        )
    lab["app"].state.overview._cache = {}
    (paused,) = lab["bob"].get("/api/overview").json()["paused"]
    assert paused["by_person"] is False and paused["reason"].startswith("The owner no longer")


def test_cached_for_a_minute_audited_once_and_never_across_an_access_change(
    lab: dict[str, Any],
) -> None:
    lab["ana"].get("/api/overview")
    lab["ana"].get("/api/overview")
    assert audits(lab, "ana") == 1
    lab["admin"].put(f"/api/groups/{lab['gid']}/sources", json={"source_ids": []}, headers=lab["h"])
    o = lab["ana"].get("/api/overview").json()
    assert o["volume"] == [] and o["sources"] == []
    assert audits(lab, "ana") == 2


def test_source_errors_are_hidden_from_non_admins(lab: dict[str, Any]) -> None:
    ingest = lab["app"].state.ingest
    with ingest._lock:
        st = ingest._status["lin_auth"]
        ingest._status["lin_auth"] = replace(st, error="Cannot read /srv/logs/lin/auth.log")
    fresh(lab)
    (mine,) = lab["ana"].get("/api/overview").json()["sources"]
    assert mine["state"] == "error" and "/srv" not in (mine["error"] or "")
    admin = {s["source_id"]: s for s in lab["admin"].get("/api/overview").json()["sources"]}
    assert "/srv/logs" in admin["lin_auth"]["error"]


def test_each_source_has_a_typical_count_and_a_mark_per_hour(lab: dict[str, Any]) -> None:
    for v in lab["admin"].get("/api/overview").json()["volume"]:
        assert len(v["typical"]) == len(v["counts"]) == len(v["marks"]) == 24
        assert set(v["marks"]) <= {"", "busy", "quiet"}


def test_ingest_status_is_seeded_from_stored_events(
    lab: dict[str, Any], pin_now: Callable[[datetime], None]
) -> None:
    pin_now(datetime(2026, 10, 10, 13, 0, tzinfo=UTC))  # after this file's event dates
    # QA F8: after a restart, Health showed "never" for sources that had data.
    from app.background import _seed_last_events
    from app.ingest.watcher import IngestService

    ingest: IngestService = lab["app"].state.ingest
    with ingest._lock:
        ingest._status.clear()
    _seed_last_events(ingest, lab["app"].state.engine)
    status = ingest.status()
    assert status["lin_auth"].last_event_at is not None


def test_a_steady_source_that_stops_has_a_gap_and_rates_are_per_minute(
    lab: dict[str, Any],
) -> None:
    """F55: five empty hours from a source that sends every hour are called out, while the
    other sources kept flowing, with the 24 h total and a current rate per source."""
    from datetime import datetime, timedelta

    from app.ingest.writer import LakeWriter
    from tests.integration.test_schedules import _lake_rows

    o = lab["admin"].get("/api/overview").json()
    first = datetime.fromisoformat(o["hours"][0])
    lake = lab["app"].state.engine._lake
    for i in range(23):
        if 9 <= i < 14:
            continue  # nothing from 09:00 to 14:00 in the window
        LakeWriter(lake).write(
            _lake_rows("fw_gap", "generic_syslog", first + timedelta(hours=i), 3)
        )
    fresh(lab)
    o = lab["admin"].get("/api/overview").json()
    (fw,) = [v for v in o["volume"] if v["source_id"] == "fw_gap"]
    assert fw["total"] == 18 * 3
    (gap,) = fw["gaps"]
    assert gap["start"] == (first + timedelta(hours=9)).isoformat()
    assert gap["end"] == (first + timedelta(hours=14)).isoformat() and gap["hours"] == 5
    assert gap["ongoing"] is False
    assert o["events_24h"] == sum(v["total"] for v in o["volume"])
    assert all(isinstance(s["rate_per_min"], float) for s in o["sources"])


def test_volume_is_whole_when_sources_times_hours_pass_the_row_limit(
    lab: dict[str, Any],
) -> None:
    """The volume read is one row per source, so the engine's row limit (100,000; 20 here)
    is never reached by hours: with a row per source and hour, 521 sources sending every
    hour of the 192 read passed it, and the sources sorted last lost their newest hours
    (a false gap, a low total) with no sign."""
    from datetime import datetime, timedelta

    from app.ingest.writer import LakeWriter
    from tests.integration.test_schedules import _lake_rows

    first = datetime.fromisoformat(lab["admin"].get("/api/overview").json()["hours"][0])
    lake = lab["app"].state.engine._lake
    for i in range(-24, 23):  # every complete hour, and the day before for the baseline
        LakeWriter(lake).write(
            _lake_rows("zz_last", "generic_syslog", first + timedelta(hours=i), 3)
        )
    lab["app"].state.engine._max_limit = 20
    fresh(lab)
    o = lab["admin"].get("/api/overview").json()
    (last,) = [v for v in o["volume"] if v["source_id"] == "zz_last"]
    assert last["counts"] == [3] * 23 + [0] and last["total"] == 69 and last["gaps"] == []
    assert o["events_24h"] == sum(v["total"] for v in o["volume"])


def test_last_received_and_rates_read_every_source_past_the_row_limit(
    lab: dict[str, Any],
) -> None:
    """LAST_SEEN_SQL and RATE_SQL ended in a literal LIMIT 10000, which the engine never
    marks as cut, so past it the sources sorted last lost their last-received time and rate
    with no sign. Their LIMIT is now the number of sources read: with a default row limit of
    2, all three sources are there."""
    from datetime import timedelta

    from app.ingest.writer import LakeWriter
    from tests.integration.test_schedules import _lake_rows

    svc, now = lab["app"].state.overview, lab["clock"]()
    lake = lab["app"].state.engine._lake
    LakeWriter(lake).write(_lake_rows("zz_last", "generic_syslog", now - timedelta(minutes=5), 2))
    three = {"lin_auth", "win_dc", "zz_last"}
    assert set(svc._rates(None, now)) == three and set(svc._last_seen(None, now)[0]) == three
    lab["app"].state.engine._default_limit = 2
    assert set(svc._rates(None, now)) == three and set(svc._last_seen(None, now)[0]) == three
    newest = svc.newest_event("zz_last", 1, now)
    assert newest is not None and newest.received == now - timedelta(minutes=5)


def test_health_and_the_footer_read_one_source_summary(lab: dict[str, Any]) -> None:
    """Handoff item 4: one condition per source and one summary, from the server."""
    from app.ingest.status import SourceStatus

    lab["app"].state.server_events.ensure_source()
    ingest = lab["app"].state.ingest
    with ingest._lock:  # read, with nothing refused for days
        ingest._status["server_events"] = SourceStatus(last_pass_at=datetime.now(UTC))
    fresh(lab)
    o = lab["admin"].get("/api/overview").json()
    by_id = {s["source_id"]: s for s in o["sources"]}
    refusals = by_id["server_events"]
    assert refusals["quiet_expected"] is True and refusals["condition"] == "healthy"
    summary = o["source_summary"]
    on = [s for s in o["sources"] if s["condition"] != "paused"]
    assert summary["total"] == len(on)
    assert summary["healthy"] == sum(1 for s in on if s["condition"] == "healthy")
    assert [q["source_id"] for q in summary["quiet"]] == [
        q["source_id"] for q in summary["quiet"] if by_id[q["source_id"]]["condition"] == "quiet"
    ]
    assert "server_events" not in [q["source_id"] for q in summary["quiet"]]
    assert (summary["longest_wait"] or {}).get("source_id") != "server_events"
    assert "reading_issue" not in refusals
    listed = {s["source_id"]: s for s in lab["admin"].get("/api/sources").json()}
    assert listed["server_events"]["built_in"] is True
    assert listed["server_events"]["quiet_expected"] is True
    assert not any(s["built_in"] for k, s in listed.items() if k != "server_events")


def test_paused_schedules_are_listed_for_those_who_see_the_schedule(lab: dict[str, Any]) -> None:
    # One rule (`schedule_definitions.sees`): the owner, an administrator, or anyone when shared.
    sid = schedule(lab["ana"]).json()["schedule_id"]
    lab["ana"].patch(f"/api/schedules/{sid}", json={"paused": True})

    def listed(who: str) -> tuple[list[str], list[str]]:
        fresh(lab)
        h = lab["h"] if who == "admin" else {}
        paused = lab[who].get("/api/overview", headers=h).json()["paused"]
        mine = lab[who].get("/api/schedules", headers=h).json()
        return [p["schedule_id"] for p in paused], [s["schedule_id"] for s in mine]

    assert listed("ana") == ([sid], [sid])
    assert listed("admin") == ([sid], [sid])
    assert listed("bob") == ([], [])
    lab["ana"].patch(f"/api/schedules/{sid}", json={"shared": True})
    assert listed("bob") == ([sid], [sid])
