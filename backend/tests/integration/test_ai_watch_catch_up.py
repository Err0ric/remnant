"""AI Watch's check of new events never reads everything since its last good check at once
(D304): an hour at a time, moving on also where there is no AI use, smaller where the
server cannot read an hour, and what it leaves out is said."""

import json
import re
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from app.ai import watch as watch_mod
from app.core.errors import QueryFailedError, QueryMemoryError
from app.core.ids import new_event_id
from app.ingest.writer import LakeWriter
from tests.integration.test_ai_usage import lab  # noqa: F401  # fixture
from tests.integration.test_dns_lookups_count_once import NOW, _rows

BOUNDS = re.compile(r"time_observed > TIMESTAMPTZ '([^']+)'( AND time_observed <= TIMESTAMPTZ '([^']+)')?")  # fmt: skip


@pytest.fixture
def watch(lab: dict[str, Any]) -> Any:  # noqa: F811
    w = lab["app"].state.ai_watch
    lab["now"] = NOW
    w._clock = lambda: lab["now"]
    _cursor(lab, NOW)
    return w


def _cursor(lab: dict[str, Any], to: datetime | None = None) -> datetime:  # noqa: F811
    with lab["app"].state.meta.connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO ai_watch (id, enabled, include_unreviewed, sensitive,"
            " target_ids, cursor, updated_at) VALUES (1, 0, 0, 1, '[]', ?, ?)",
            (NOW.isoformat(), NOW.isoformat()),
        )
        if to is not None:
            con.execute("UPDATE ai_watch SET cursor = ? WHERE id = 1", (to.isoformat(),))
        row = con.execute("SELECT cursor FROM ai_watch WHERE id = 1").fetchone()
    return datetime.fromisoformat(row["cursor"])


def _dns(lab: dict[str, Any], at: list[datetime], name: str,  # noqa: F811
         source: str = "dns_busy") -> None:  # fmt: skip
    (base,) = _rows(source, "dns_unbound", NOW, 1)
    LakeWriter(lab["app"].state.engine._lake).write([
        {**base, "event_id": new_event_id(), "activity_id": 1, "message": name,
         "src_endpoint_ip": f"10.20.9.{i % 200 + 1}", "time": t, "time_observed": t}
        for i, t in enumerate(at)
    ])  # fmt: skip


def _slices(w: Any, monkeypatch: pytest.MonkeyPatch, fails: Any = None) -> list[Any]:
    """Every (from, to) the check of new events asks the engine for; `fails` says which
    raise. The last one has no end: here it is given NOW."""
    asked: list[Any] = []
    run = w._engine.run

    def seen(sql: str, *args: Any, **more: Any) -> Any:
        found = set(BOUNDS.findall(sql))
        if found:
            (span,) = found
            lo, hi = (
                datetime.fromisoformat(span[0]),
                datetime.fromisoformat(span[2] or NOW.isoformat()),
            )
            asked.append((lo, hi))
            if fails is not None and (exc := fails(lo, hi)) is not None:
                raise exc
        return run(sql, *args, **more)

    monkeypatch.setattr(w._engine, "run", seen)
    return asked


def _heavy(lo: datetime, hi: datetime) -> Exception:
    return QueryMemoryError("Out of disk overflow space", "ai_watch")


@pytest.mark.slow
def test_a_month_behind_on_a_busy_dns_source_catches_up_an_hour_at_a_time(
    lab: dict[str, Any],  # noqa: F811
    watch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = NOW - timedelta(days=30)
    _dns(lab, [start + timedelta(seconds=43 * i) for i in range(60_000)], "www.example.org")
    first = start + timedelta(days=3, minutes=5)
    _dns(lab, [first, NOW - timedelta(hours=2)], "chat.mistral.ai")
    _cursor(lab, start)
    asked = _slices(watch, monkeypatch)
    monkeypatch.setattr(watch_mod, "CATCH_UP_S", 0.5)
    raised: list[str] = []
    raise_use = watch._raise_use
    monkeypatch.setattr(
        watch, "_raise_use", lambda kind, name, *a, **k: (raised.append(name), raise_use(kind, name, *a, **k))[1]
    )  # fmt: skip
    places, settings = [start], watch.settings()
    while places[-1] < NOW - watch_mod.SETTLED:
        watch._check_events(settings, NOW)
        places.append(_cursor(lab))
        assert places[-1] > places[-2]  # every round gets further
        assert len(places) < 800
    assert max(hi - lo for lo, hi in asked) == watch_mod.SLICE
    assert [lo for lo, _ in asked[1:]] == [hi for _, hi in asked[:-1]]  # nothing between them
    assert (asked[0][0], asked[-1][1]) == (start, NOW)
    assert raised.count("mistral") == 2  # both uses were found, a month apart


def test_its_place_moves_on_when_the_source_with_ai_use_goes_quiet_for_a_month(
    lab: dict[str, Any],  # noqa: F811
    watch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """How it fell behind: the one source that showed AI use stopped, the others stayed busy,
    and with nothing found the place stayed at that source's last line."""
    last = NOW
    _dns(lab, [last - timedelta(minutes=1)], "chat.mistral.ai")
    watch._check_events(watch.settings(), last)
    busy = [NOW + timedelta(minutes=7 * i) for i in range(30 * 24 * 60 // 7)]
    _dns(lab, busy, "www.example.org", source="dns_other")
    monkeypatch.setattr(watch_mod, "SLICE", timedelta(hours=12))  # 60 reads, not 720
    asked = _slices(watch, monkeypatch)
    for step in range(1, 30 * 2 + 1):
        now = NOW + timedelta(hours=12 * step)
        watch._check_events(watch.settings(), now)
        assert _cursor(lab) == now - watch_mod.SETTLED
    assert max(hi - lo for lo, hi in asked) == watch_mod.SLICE
    # A line written a little late, received before the last check, is still found.
    _dns(lab, [now - timedelta(minutes=2)], "chat.mistral.ai")
    rows, _ = watch._new_rows(_cursor(lab), now + timedelta(seconds=30))
    assert [r[0] for r in rows] == ["dns_busy"]


def test_an_hour_too_heavy_is_read_in_smaller_pieces(
    lab: dict[str, Any],  # noqa: F811
    watch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cursor(lab, NOW - timedelta(hours=6))
    small = timedelta(minutes=10)
    asked = _slices(watch, monkeypatch, lambda lo, hi: _heavy(lo, hi) if hi - lo > small else None)
    for _ in range(200):
        watch.tick()
        lab["now"] += timedelta(seconds=30)
        if _cursor(lab) >= NOW - watch_mod.SETTLED:
            break
    assert _cursor(lab) >= NOW - watch_mod.SETTLED
    assert watch.progress().skipped == []
    read = sorted((lo, hi) for lo, hi in asked if hi - lo <= small)
    at = NOW - timedelta(hours=6)
    for lo, hi in read:
        assert lo <= at  # no time between two pieces was left out
        at = max(at, hi)


def test_a_minute_that_can_never_be_read_is_left_out_and_said(
    lab: dict[str, Any],  # noqa: F811
    watch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = NOW - timedelta(hours=2)
    _cursor(lab, NOW - timedelta(hours=3))
    _slices(watch, monkeypatch, lambda lo, hi: _heavy(lo, hi) if lo <= bad < hi else None)
    for _ in range(400):
        watch.tick()
        lab["now"] += timedelta(seconds=30)
        if _cursor(lab) > NOW - timedelta(minutes=30):
            break
    ((lo, hi),) = watch.progress().skipped
    assert lo <= bad < hi and hi - lo <= watch_mod.LEAST
    with lab["app"].state.meta.connect() as con:
        rows = con.execute(
            "SELECT outcome, detail FROM audit_log WHERE action = 'ai.watch_skipped'"
        ).fetchall()
    assert [(r["outcome"], json.loads(r["detail"])) for r in rows] == [
        ("failure", {"start": lo.isoformat(), "end": hi.isoformat(), "reason": "QueryMemoryError"})
    ]
    got = lab["admin"].get("/api/health-checks").json()["ai_watch_behind"]
    assert len(got["skipped"]) == 1
    assert lab["ana"].get("/api/health-checks").json()["ai_watch_behind"] is None


def test_another_kind_of_failure_never_leaves_anything_out(
    lab: dict[str, Any],  # noqa: F811
    watch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = NOW - timedelta(hours=3)
    _cursor(lab, at)
    _slices(watch, monkeypatch, lambda lo, hi: QueryFailedError("Binder Error: no such column"))
    for _ in range(300):
        watch.tick()
        lab["now"] += timedelta(seconds=30)
    assert _cursor(lab) == at and watch.progress().skipped == []
    assert [f.job for f in watch.jobs.failing("ai_watch.events")] == ["ai_watch.events"]


def test_a_step_that_keeps_failing_is_tried_less_and_less(
    lab: dict[str, Any],  # noqa: F811
    watch: Any,
) -> None:
    tries: list[datetime] = []

    def fails() -> int:
        tries.append(lab["now"])
        raise QueryFailedError("no answer")

    watch._steps = lambda: [("events", fails)]
    for _ in range(12 * 120):  # 12 hours of rounds
        watch.tick()
        lab["now"] += timedelta(seconds=30)
    gaps = [b - a for a, b in pairwise(tries)]
    assert gaps[:5] == [timedelta(seconds=s) for s in (30, 30, 60, 120, 240)]
    assert max(gaps) == watch_mod.RETRY_MAX and len(tries) < 35
    assert watch.jobs.failing("ai_watch.events")[0].count == len(tries)  # still said
    n = len(tries)
    watch.check_now()  # by hand it never waits
    assert len(tries) == n + 1


def test_health_says_how_far_behind_it_is(lab: dict[str, Any], watch: Any) -> None:  # noqa: F811
    lab["app"].state.config.schedules.enabled = True

    def said() -> Any:
        return lab["admin"].get("/api/health-checks").json()["ai_watch_behind"]

    _cursor(lab, NOW - timedelta(minutes=6))
    assert said() is None
    _cursor(lab, NOW - timedelta(days=30))
    got = said()
    assert got["behind"] is True and got["skipped"] == []
    assert datetime.fromisoformat(got["checked_to"]) == NOW - timedelta(days=30)


def test_a_slice_cut_at_the_limit_loses_no_row(
    lab: dict[str, Any],  # noqa: F811
    watch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lines received in the same instant, across the limit of one read."""
    monkeypatch.setattr(watch_mod, "BATCH", 10)
    base = NOW - timedelta(minutes=30)
    _dns(lab, [base + timedelta(seconds=i // 4) for i in range(38)], "chat.mistral.ai")
    at, rows = NOW - timedelta(hours=1), 0
    for _ in range(20):
        got, at = watch._new_rows(at, NOW)
        rows += sum(str(r[0]) == "dns_busy" for r in got)
        if not got:
            break
    assert rows == 38
