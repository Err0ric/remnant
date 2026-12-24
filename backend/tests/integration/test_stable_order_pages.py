"""The Dashboard, Health, and Overview give one answer: each query whose rows are cut by a
LIMIT, read first row first, or listed as they come has a total order, and each list sorted
in Python breaks a tie in time by an id. The lake is the one of `test_stable_order.py`'s
kind (eight files per source, four DuckDB threads, everything at one instant); stored rows
are written in both orders. Before the fix each test here saw more than one answer."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.auth.users import User
from app.core.schema import arrow_schema
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.lookups import Lookups
from app.meta.db import MetaDB
from app.search import health, overview
from app.search.dashboard import changes_drill
from app.search.dashboards import DashboardStore
from tests.integration.test_stable_order import FILES, T, _one_answer, _row

SCOPE = QueryScope(None, T - timedelta(days=1), T + timedelta(days=1))


def _rows() -> list[dict[str, Any]]:
    rows = []
    for i in range(300):  # machines that last reported at one instant
        rows.append(_row(f"o-{i:03d}", "otel", "generic_syslog", device_hostname=f"ws-{i:03d}"))
    for i in range(200):  # each machine's queue reported twice at one instant
        for q in (3, 9):
            attr = {"queued_at_send": str(q), "install_id": "x", "seq": str(q)}
            rows.append(_row(
                f"h-{i:03d}-{q}", "hooks", "claude_hooks", device_hostname=f"ws-{i:03d}",
                message="claude_hooks.pre_tool_use", unmapped=json.dumps({"attr": attr}),
            ))  # fmt: skip
    for i in range(200):  # changes made at one instant, each its own correlation id
        rows.append(_row(
            f"c-{i:03d}", "m365", "m365_directory_audit", message="Add member to role.",
            actor_user_name="alice@example.com", metadata_correlation_uid=f"c-{i:03d}",
        ))  # fmt: skip
    for i in range(240):  # many sources, one line each
        rows.append(_row(f"s-{i:03d}", f"src{i:03d}", "generic_syslog"))
    return rows


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> QueryEngine:
    lake = tmp_path_factory.mktemp("lake")
    by_file: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for n, row in enumerate(_rows()):
        by_file.setdefault((row["source_id"], n % FILES), []).append(row)
    for (source, n), rows in by_file.items():
        out = lake / f"source={source}" / "day=2026-10-09"
        out.mkdir(parents=True, exist_ok=True)
        table = pa.Table.from_pylist(rows, schema=arrow_schema())
        pq.write_table(table, out / f"part-{n}.parquet", row_group_size=64)
    engine = QueryEngine(lake, threads=4)
    engine.set_lookups(Lookups(geo=lambda v: None, internal=lambda: lambda v: False))
    return engine


def _sql(engine: QueryEngine, sql: str, params: dict[str, Any] | None = None) -> Any:
    rows = engine.run(sql, SCOPE, params, timeout_s=30).rows
    return [[sorted(v) if isinstance(v, list) else v for v in r] for r in rows]


@pytest.mark.parametrize(
    ("name", "sql", "params"),
    [
        ("health: agents", health.AGENT_SQL, {"sources": ["otel"], "since": T}),
        ("health: hooks queues", health.HOOKS_SQL, {"since": T}),
        (
            "health: watched devices",
            health.DEVICE_SQL,
            {"keys": [f"ws-{i:03d}" for i in range(300)]},
        ),
        ("overview: last seen", overview.LAST_SEEN_SQL, {"rows": 10_000}),
        ("overview: rate", overview.RATE_SQL, {"since": T.isoformat(), "rows": 10_000}),
        (
            "dashboard: admin changes",
            changes_drill().replace("{from}", str(SCOPE.start)).replace("{to}", str(SCOPE.end)),
            None,
        ),
    ],
)
def test_a_page_query_gives_its_rows_in_one_order(
    engine: QueryEngine, name: str, sql: str, params: dict[str, Any] | None
) -> None:
    assert _one_answer(lambda: _sql(engine, sql, params)), name


def test_a_queue_reported_twice_at_one_instant_shows_one_depth(engine: QueryEngine) -> None:
    rows = _one_answer(lambda: _sql(engine, health.HOOKS_SQL, {"since": T}))
    assert {r[2] for r in rows} == {9}  # the tie is broken by the value: the larger


def test_sequence_gaps_at_one_instant_come_in_one_order(engine: QueryEngine) -> None:
    rows = _one_answer(lambda: _sql(engine, health.GAP_SQL))
    assert len(rows) == 200 and rows[0][1] == "ws-000"  # 3 then 9: five never arrived


def _user() -> User:
    return User("u-1", "alice", "admin")


def test_overview_detections_at_one_instant_come_in_one_order() -> None:
    at = T.isoformat()
    runs = [
        SimpleNamespace(match_count=1, status="ok", started_at=at, title=f"Rule {i}",
                        level="high", run_id=f"run-{i:02d}")
        for i in range(30)
    ]  # fmt: skip

    def detections(given: list[SimpleNamespace]) -> list[str]:
        svc: Any = overview.OverviewService.__new__(overview.OverviewService)
        svc._rules = SimpleNamespace(runs=lambda user, limit: given)
        svc._schedules = SimpleNamespace(all=lambda: [])
        return [d.run_id for d in svc._detections(_user(), None, T - timedelta(hours=1))]

    first = detections(runs)
    assert first == detections(runs[::-1])
    assert first[0] == "run-29" and len(first) == overview.MAX_DETECTIONS


def test_saved_dashboards_made_at_one_instant_come_in_one_order(tmp_path: Path) -> None:
    def visible(ids: list[str], folder: str) -> list[str]:
        meta = MetaDB(tmp_path / folder / "meta.sqlite")
        with meta.connect() as con:
            for did in ids:
                con.execute(
                    "INSERT INTO dashboards (dashboard_id, name, owner_id, shared, created_at,"
                    " updated_at) VALUES (?, 'Mine', 'u-1', 0, ?, ?)",
                    (did, T.isoformat(), T.isoformat()),
                )
        store = DashboardStore(meta, lambda: datetime(2026, 10, 9, tzinfo=UTC))
        return [d.dashboard_id for d in store.visible(_user())]

    ids = [f"d-{i}" for i in range(5)]
    assert visible(ids, "a") == visible(ids[::-1], "b") == ids
