"""Health's "N events never arrived" for the hooks plugin counts every gap in the plugin's
sequence over its 8 days, however many there are; only the gaps listed are cut, and each
machine lists its own newest ones (a machine with many gaps hides no other machine's)."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from app.core.schema import arrow_schema
from app.engine.duckdb import QueryEngine
from app.search.health import MAX_GAPS_SHOWN, AgentStatus, HealthService
from tests.integration.test_stable_order import _row

T = datetime(2026, 10, 9, 20, 30, tzinfo=UTC)
GAPS = 600


def _hook(event_id: str, machine: str, seq: int, at: datetime) -> dict[str, Any]:
    attr = {"install_id": "x", "seq": str(seq)}
    return _row(
        event_id, "hooks", "claude_hooks", device_hostname=machine, time=at, time_observed=at,
        message="claude_hooks.pre_tool_use", unmapped=json.dumps({"attr": attr}),
    )  # fmt: skip


def test_every_gap_counts_and_each_machine_lists_its_own(tmp_path: Path) -> None:
    rows = [
        _hook(f"b-{i:04d}", "ws-busy", 2 * i + 1, T + timedelta(seconds=i)) for i in range(GAPS + 1)
    ]
    rows += [
        _hook("q-1", "ws-quiet", 1, T - timedelta(hours=2)),
        _hook("q-4", "ws-quiet", 4, T - timedelta(hours=1)),
    ]
    out = tmp_path / "lake" / "source=hooks" / "day=2026-10-09"
    out.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=arrow_schema()), out / "part-0.parquet")
    svc: Any = HealthService.__new__(HealthService)
    svc._engine = QueryEngine(tmp_path / "lake", threads=4)
    svc._stuck_days = 3
    agents = [
        AgentStatus("Claude hooks plugin", "hooks", m, T.isoformat(), 1, "healthy", None)
        for m in ("ws-busy", "ws-quiet")
    ]
    svc._hook_detail(agents, None, T + timedelta(hours=1))
    busy, quiet = agents
    assert busy.missing == GAPS  # one number between each pair of records
    assert len(busy.gaps) == MAX_GAPS_SHOWN and busy.gaps[0].startswith("1 missing")
    assert quiet.missing == 2 and quiet.gaps and quiet.gaps[0].startswith("2 missing")
