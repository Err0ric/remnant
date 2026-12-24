"""Built-in queries give one answer: a query whose result is cut by LIMIT, or read first row
first, has a total order, so tied rows come back the same on every run. Each is run several
times with four DuckDB threads on a lake of eight files per source where nearly everything
ties (one instant, one count); before the fix each test here saw more than one answer."""

import json
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.ai.identity import HOST_SQL, IdentityMap
from app.core.schema import COLUMN_NAMES, arrow_schema
from app.detect.runner import about_events
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.lookups import Lookups
from app.meta.db import MetaDB
from app.search import auth_facts, m365
from app.search.around import around
from app.search.entities import RISK_SQL
from app.search.entity_graph import entity_graph
from app.search.entity_signals import NEW_MCP_SQL
from app.search.entity_summary import entity_summary
from app.search.refusals import COUNT_SQL
from app.search.timeline import timeline

T = datetime(2026, 10, 9, 20, 30, tzinfo=UTC)
EARLIER = T - timedelta(minutes=1)
FILES, RUNS = 8, 8
SCOPE = QueryScope(None, T - timedelta(days=1), T + timedelta(days=1))
IDENT = IdentityMap(domains=["example.com"])


def _word(i: int) -> str:
    """Letters only: an activity's digits are masked, so a number would not tell two apart."""
    return "".join(chr(97 + (i // 26**k) % 26) for k in range(3))


def _row(event_id: str, source: str, template: str, **values: Any) -> dict[str, Any]:
    row: dict[str, Any] = dict.fromkeys(COLUMN_NAMES)
    row.update(
        event_id=event_id, source_id=source, template_id=template, template_version="1",
        time=T, time_observed=T, raw=event_id, raw_bytes_invalid=False, parse_status="ok",
        classification="local_only", owner_id="system",
    )  # fmt: skip
    row.update(values)
    return row


def _rows() -> list[dict[str, Any]]:
    rows = []
    for i in range(2400):  # alice: every activity once, each to its own host
        rows.append(_row(
            f"a-{i:04d}", "fw", "generic_syslog", actor_user_name="alice",
            message=f"act {_word(i)}", dst_endpoint_hostname=f"{_word(i)}.example.internal",
            device_hostname=f"ws-{i % 300:03d}", src_endpoint_ip=f"198.51.100.{i % 250}",
        ))  # fmt: skip
    for i, class_uid in enumerate((1001, 1006, 3001, 3005, 6003, 6003)):  # no target at all
        rows.append(_row(f"c-{i}", "fw", "generic_syslog", actor_user_name="alice",
                         class_uid=class_uid, message=f"class line {_word(i)}"))  # fmt: skip
    for i in range(700):  # names that read as alice's, on her devices
        rows.append(_row(f"o-{i:03d}", "fw", "generic_syslog", device_hostname=f"ws-{i % 50:03d}",
                         actor_user_name=f"alice.{_word(i)}", message="session opened"))  # fmt: skip
    for i in range(400):
        ip = f"203.0.113.{i % 250}"
        rows.append(_row(f"s-{i:03d}", "m365", "m365_signin", actor_user_name="alice@example.com",
                         status_id=1, resource_name=f"App {_word(i)}", src_endpoint_ip=ip))  # fmt: skip
        rows.append(_row(f"d-{i:03d}", "m365", "m365_directory_audit", message=f"Update {_word(i)}",
                         actor_user_name="alice@example.com"))  # fmt: skip
        rows.append(_row(f"f-{i:03d}", "lin", "linux_sshd", class_uid=3002, status_id=2,
                         actor_user_name="mallory", src_endpoint_ip=ip))  # fmt: skip
    for i in range(320):  # carol: fewer rows than a timeline shows, all at one instant
        rows.append(_row(f"e-{i:03d}", "fw", "generic_syslog", actor_user_name="carol",
                         message=f"line {_word(i)}"))  # fmt: skip
    for i in range(120):
        rows.append(_row(f"u-{i:03d}", "m365", "m365_directory_audit", message=f"Set {_word(i)}",
                         actor_user_name="carol@example.com"))  # fmt: skip
    for i in range(40):
        rows.append(_row(
            f"k-{i:02d}", "m365", "m365_directory_audit", actor_user_name="carol@example.com",
            message="Consent to application", resource_name=f"App {_word(i)}", status_id=1,
            metadata_correlation_uid=f"k-{i:02d}",
        ))  # fmt: skip
    for i in range(300):
        attr = {"session_id": f"s-{i:03d}", "tool_name": "Bash", "mcp_server_name": _word(i)}
        rows.append(_row(
            f"h-{i:03d}", "hooks", "claude_hooks", actor_user_name="alice",
            message="claude_hooks.pre_tool_use", device_hostname=f"ws-{i % 7:03d}",
            unmapped=json.dumps({"attr": attr}),
        ))  # fmt: skip
        rows.append(_row(f"h2-{i:03d}", "hooks", "claude_hooks", actor_user_name="alice",
                         message="claude_hooks.pre_tool_use", device_hostname=f"ws-{i % 5:03d}",
                         unmapped=json.dumps({"attr": attr})))  # fmt: skip
    for i in range(180):  # sixty addresses, three refusals each
        rows.append(_row(f"r-{i:03d}", "server_events", "server_events",
                         message="server.refused.auth", src_endpoint_ip=f"192.0.2.{i % 60}"))  # fmt: skip
    # Around an event: dana's failures a minute before hers, all at one instant; judy's
    # earlier rows each reach a host she had not reached before.
    rows.append(_row("dana-0", "fw", "generic_syslog", actor_user_name="dana"))
    rows.append(_row("judy-0", "fw", "generic_syslog", actor_user_name="judy"))
    for i in range(30):
        rows.append(_row(f"dana-f{i:02d}", "vpn", "generic_syslog", actor_user_name="dana",
                         status_id=2, time=EARLIER, time_observed=EARLIER))  # fmt: skip
    for i in range(80):
        rows.append(_row(
            f"judy-n{i:02d}", "vpn", "generic_syslog", actor_user_name="judy", time=EARLIER,
            time_observed=EARLIER, dst_endpoint_hostname=f"{_word(i)}.example.net",
        ))  # fmt: skip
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


def _one_answer(ask: Callable[[], Any]) -> Any:
    answers = {json.dumps(ask(), default=str) for _ in range(RUNS)}
    assert len(answers) == 1, f"{len(answers)} answers in {RUNS} runs"
    return json.loads(answers.pop())


def _sql(engine: QueryEngine, sql: str, params: dict[str, Any] | None = None) -> Any:
    """A query's rows in the order they came. A list inside a row is a set to its reader
    (each sorts it or makes a set of it), so its order is set aside."""
    rows = engine.run(sql, SCOPE, params, timeout_s=30).rows
    return [[sorted(v) if isinstance(v, list) else v for v in r] for r in rows]


def test_the_entity_graph_is_the_same_on_every_run(engine: QueryEngine, tmp_path: Path) -> None:
    meta = MetaDB(tmp_path / "meta.sqlite")
    got = _one_answer(
        lambda: asdict(entity_graph(engine, meta, None, SCOPE, "user", "alice", IDENT))
    )
    # 2,400 tied activities and the query keeps 2,000: the same ones, the first by name.
    acts = [c["label"] for c in got["cards"] if c["lane"] == 2]
    assert len(acts) == 15 and "act aaa" in acts


def test_an_alert_item_is_about_the_same_people_and_devices_on_every_run(
    engine: QueryEngine,
) -> None:
    ids = [f"o-{i:03d}" for i in range(500)]  # 500 events, each its own person
    people, devices = _one_answer(lambda: about_events(engine, SCOPE, ids, "test.about"))
    assert len(people) == 100 and people == sorted(people)
    assert devices[0] == "ws-000"


def test_a_persons_timeline_is_the_same_on_every_run(engine: QueryEngine) -> None:
    got = _one_answer(
        lambda: asdict(
            timeline(engine, None, IDENT, [], "alice", *_window(), aliases=IDENT.alias_values())
        )
    )
    assert {r["kind"] for r in got["rows"]} == {"signin", "session"}  # 300 and 200, both cut
    assert len(got["devices"]) == 200 and len(got["maybe"]) == 500  # both cut, both stable
    # A session seen on two devices names the same one each time: the first by name.
    assert any(r["title"] == "Claude session on ws-000" for r in got["rows"])
    got = _one_answer(
        lambda: asdict(
            timeline(engine, None, IDENT, [], "carol", *_window(), aliases=IDENT.alias_values())
        )
    )
    assert {r["kind"] for r in got["rows"]} == {"consent", "audit", "events"}


def _window() -> tuple[datetime, datetime]:
    assert SCOPE.start is not None and SCOPE.end is not None
    return SCOPE.start, SCOPE.end


def test_the_rows_around_an_event_point_at_the_same_cause_on_every_run(
    engine: QueryEngine,
) -> None:
    failed = _one_answer(lambda: around(engine, None, "dana-0", T).likely_cause)
    assert failed == "dana-f00"  # thirty failures at one instant: the first by id
    first = _one_answer(lambda: around(engine, None, "judy-0", T).likely_cause)
    assert first == "judy-n00"  # eighty new hosts at one instant, fifty read


def test_an_entity_summary_is_the_same_on_every_run(engine: QueryEngine) -> None:
    got = _one_answer(lambda: asdict(entity_summary(engine, SCOPE, "user", "alice", IDENT)))
    assert got["activities"]
    _one_answer(lambda: asdict(entity_summary(engine, SCOPE, "host", "ws-000", IDENT)))


@pytest.mark.parametrize(
    ("name", "sql", "params"),
    [
        ("m365 sign-ins by address", m365.query("ok_by_ip", False), {"start": T}),
        ("failed sign-ins by address", auth_facts.query("fail_by_ip", False), {"start": T}),
        ("refusals by address", COUNT_SQL, {"threshold": 3}),
        ("mcp servers used", NEW_MCP_SQL, None),
        ("names per device", HOST_SQL, None),
        (
            "rule matches per entity",
            RISK_SQL,
            {
                "ids": [f"a-{i:04d}" for i in range(400)],
                "levels": ["high"] * 400,
                "rules": ["r1"] * 400,
            },
        ),
    ],
)
def test_a_built_in_query_gives_its_rows_in_one_order(
    engine: QueryEngine, name: str, sql: str, params: dict[str, Any] | None
) -> None:
    assert _one_answer(lambda: _sql(engine, sql, params)), name
