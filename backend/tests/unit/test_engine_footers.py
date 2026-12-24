"""One rule each for three things the engine repeated: what a Parquet footer says is read
once per file version (`reads._footer`, four caches), the day folders a range
touches (`reads._day_range`), and a query's profile is read once and feeds the
result, the memory line, and the trace line (`duckdb._profile`)."""

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq
import pytest
from structlog.testing import capture_logs

import app.engine.duckdb as engine_mod
import app.engine.reads as reads_mod
from app.engine.duckdb import MB, QueryEngine, QueryScope
from app.engine.reads import NO_TIME


def _write(path: Path, hour: int, template: str, class_uid: int, rows: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    day = path.parent.name.removeprefix("day=")
    duckdb.connect().execute(
        f"COPY (SELECT TIMESTAMPTZ '{day} {hour:02d}:00:00+00' + i * INTERVAL 1 MINUTE AS time,"
        f" TIMESTAMPTZ '{day} 23:00:00+00' AS time_observed, '{template}' AS template_id,"
        f" {class_uid} AS class_uid FROM range({rows}) t(i)) TO '{path}' (FORMAT parquet)"
    )
    return path


def _facts(eng: QueryEngine, f: Path) -> list[Any]:
    return [
        eng.file_rows(str(f)),
        eng._time_min(f),
        eng._time_max(f),
        eng._may_hold(f, "template_id", {"linux_sshd"}),
        eng._may_hold(f, "template_id", {"paloalto"}),
        eng._may_hold(f, "class_uid", {"3002"}),
        eng._may_hold(f, "class_uid", {"4001"}),
    ]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = pq.read_metadata

    def counted(path: Any, *a: Any, **k: Any) -> Any:
        seen.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(reads_mod.pq, "read_metadata", counted)
    return seen


def test_a_footer_is_read_once_per_file_version(tmp_path: Path, reads: list[str]) -> None:
    eng = QueryEngine(tmp_path)
    f = _write(tmp_path / "source=a" / "day=2026-10-09" / "part-1.parquet", 8, "linux_sshd", 3002)
    at = datetime(2026, 10, 9, 8, tzinfo=UTC)
    first = [2, at, at.replace(minute=1), True, False, True, False]
    assert _facts(eng, f) == first
    assert len(reads) == 5  # rows, earliest, latest, and one per column asked about
    assert _facts(eng, f) == first and len(reads) == 5
    # The file changes: every cache reads it again, and only then.
    stamp = f.stat().st_mtime_ns
    _write(f, 10, "paloalto", 4001, rows=3)
    os.utime(f, ns=(stamp + 10**9, stamp + 10**9))
    at = datetime(2026, 10, 9, 10, tzinfo=UTC)
    second = [3, at, at.replace(minute=2), False, True, False, True]
    assert _facts(eng, f) == second and len(reads) == 10
    assert _facts(eng, f) == second and len(reads) == 10


def test_an_unreadable_footer_and_a_missing_file(tmp_path: Path, reads: list[str]) -> None:
    eng = QueryEngine(tmp_path)
    bad = tmp_path / "part-bad.parquet"
    bad.write_bytes(b"x" * 10_240)
    # Unknown, and a file whose statistics are unknown counts as holding the value.
    unknown = [None, None, None, True, True, True, True]
    assert _facts(eng, bad) == unknown and len(reads) == 5
    assert _facts(eng, bad) == unknown and len(reads) == 5  # remembered per version too
    gone = tmp_path / "part-gone.parquet"
    assert _facts(eng, gone) == [None, None, None, False, False, False, False]
    assert len(reads) == 5  # nothing to read
    assert gone not in eng._time_cache and str(gone) not in eng._rows_cache
    empty = _write(tmp_path / "day=2026-10-09" / "part-0.parquet", 8, "x", 1, rows=0)
    assert eng._time_max(empty) == NO_TIME and eng._time_min(empty) is None


def test_a_full_cache_is_emptied_before_the_next_entry(tmp_path: Path) -> None:
    eng = QueryEngine(tmp_path)
    f = _write(tmp_path / "day=2026-10-09" / "part-1.parquet", 8, "linux_sshd", 3002)
    eng._rows_cache.update({str(i): (0, None) for i in range(50_001)})
    assert eng.file_rows(str(f)) == 2
    assert list(eng._rows_cache) == [str(f)]


def test_only_the_day_folders_of_the_range_are_listed(tmp_path: Path) -> None:
    files = {
        day: str(_write(tmp_path / "source=a" / f"day={day}" / "part-1.parquet", 8, "x", 1))
        for day in ("2026-10-08", "2026-10-09", "2026-10-10")
    }
    eng = QueryEngine(tmp_path)

    def listed(start: datetime | None, end: datetime | None) -> tuple[list[str], dict[str, str]]:
        scope = QueryScope(None, start, end)
        return eng._lake_globs(eng._source_dirs(scope), scope, frozenset()), eng.first_days(scope)

    d9, d10 = datetime(2026, 10, 9, 0, 30, tzinfo=UTC), datetime(2026, 10, 10, 0, 30, tzinfo=UTC)
    assert listed(None, None) == (sorted(files.values()), {"a": "2026-10-08"})
    assert listed(d9, None) == ([files["2026-10-09"], files["2026-10-10"]], {"a": "2026-10-09"})
    assert listed(None, d9) == ([files["2026-10-08"], files["2026-10-09"]], {"a": "2026-10-08"})
    assert listed(d9, d9) == ([files["2026-10-09"]], {"a": "2026-10-09"})
    assert listed(d10, d10) == ([files["2026-10-10"]], {"a": "2026-10-10"})


def test_one_profile_feeds_the_result_and_both_log_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "source=a" / "day=2026-10-09" / "part-1.parquet", 8, "x", 1, rows=500)
    eng = QueryEngine(tmp_path, memory_budget_mb=2048, max_concurrent=1)
    eng.trace = True
    profiles: list[dict[str, Any]] = []
    real = engine_mod._profile

    def spy(con: Any) -> dict[str, Any]:
        profiles.append(real(con))
        return profiles[-1]

    monkeypatch.setattr(engine_mod, "_profile", spy)
    # A second query holds the only share of a one-query budget: this one falls back.
    fell_back = engine_mod.Grant(256, True, True)
    monkeypatch.setattr(eng._ledger, "take", lambda large, wait_s: fell_back)
    with capture_logs() as logs:
        res = eng.run("SELECT max(template_id) AS t FROM events", QueryScope(None), large=True)
    (info,) = profiles  # read once
    assert res.rows == [["x"]]
    assert res.rows_read == int(info["cumulative_rows_scanned"])
    peak = int(info["system_peak_buffer_memory"]) // MB
    memory = next(e for e in logs if e["event"] == "query.memory")
    assert (memory["peak_mb"], memory["fell_back"], memory["limit_mb"]) == (peak, True, 256)
    trace = next(e for e in logs if e["event"] == "query.trace")
    assert trace["peak_mb"] == peak and trace["limit_mb"] == 256
    assert [o["op"] for o in trace["slowest"]] == [
        o["op"] for o in sorted(engine_mod._operators(info, []), key=lambda o: -float(o["ms"]))[:6]
    ]
    assert trace["slowest"]
