"""First seen is judged against a record that outlives the lake day (ADR-0058 numbers row
10, decision row 3; ADR-0035 row 7 as amended; T103): `ai_first_seen` keeps when each
service and MCP server was first seen per source, past retention, with no person, device,
or address, and goes with its source."""

import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.ai import flags
from app.ai.catalog import Catalog, ServiceDef
from app.ai.first_seen import FirstSeenRecord, _touched
from app.ai.rollup import AiRollup
from app.ai.usage import Usage
from app.engine.duckdb import QueryEngine
from app.ingest.normalizer import Normalizer, SourceSpec
from app.ingest.records import DecodedLine
from app.ingest.sources import SourceConfig, SourceStore
from app.ingest.writer import LakeWriter
from app.meta import db as metadb
from app.meta.db import MIGRATIONS, MetaDB
from app.templates.loader import parse_template
from app.templates.runtime import TemplateNormalizer

ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)
JUNE = datetime(2026, 6, 10, 9, tzinfo=UTC)
OCT_9 = datetime(2026, 10, 9, 9, tzinfo=UTC)
OCTOBER = datetime(2026, 10, 1, tzinfo=UTC)
ADDRESS = "10.0.0.5"


def _store(tmp_path: Path, *sources: str) -> SourceStore:
    logs = tmp_path / "logs"
    logs.mkdir()
    store = SourceStore(MetaDB(tmp_path / "meta.sqlite"), [logs])
    for sid in sources:
        (logs / f"{sid}.log").touch()
        store.add(SourceConfig(source_id=sid, format="json", path=str(logs / f"{sid}.log")))
    return store


def _rollup(tmp_path: Path, store: SourceStore, record: bool = True) -> AiRollup:
    meta = store._meta
    return AiRollup(
        QueryEngine(tmp_path / "lake"), Catalog(meta), tmp_path / "lake", tmp_path / "rollup",
        lambda: NOW, first_record=FirstSeenRecord(meta) if record else None,
    )  # fmt: skip


def _dns(tmp_path: Path, source: str, at: datetime, host: str = "chatgpt.com") -> None:
    norm = Normalizer(SourceSpec(source_id=source, format="json"), clock=lambda: at)
    rows = []
    for i in range(3):
        line = f'{{"time": "{(at + timedelta(minutes=i)).isoformat()}", "message": "x"}}'
        row = norm.normalize(DecodedLine(line, False, False))
        assert row is not None
        rows.append(
            {**row, "template_id": "dns_bind", "dst_endpoint_hostname": host,
             "src_endpoint_ip": ADDRESS}
        )  # fmt: skip
    LakeWriter(tmp_path / "lake").write(rows)


def _hooks(tmp_path: Path, source: str, at: datetime) -> None:
    """A Claude Code session that calls an MCP server: an agent and an MCP server key."""
    spec = parse_template((ROOT / "templates" / "starter" / "claude_hooks.yaml").read_text())
    norm = TemplateNormalizer(spec, "claude_hooks", clock=lambda: at)
    line = json.dumps({
        "signal": "log", "time": at.isoformat(), "service": "claude-hooks",
        "event": "claude_hooks.pre_tool_use",
        "attr": {"event_name": "claude_hooks.pre_tool_use", "session_id": "s-1",
                 "claude_account_email": "alice@example.com", "tool_name": "mcp__wiki__search",
                 "mcp_server_name": "wiki", "mcp_tool_name": "search"},
        "body": "pre_tool_use", "resource": {"service_name": "claude-hooks", "host_name": "ws-0042"},
    })  # fmt: skip
    row = norm.normalize(DecodedLine(text=line, bytes_invalid=False, truncated=False))
    row["source_id"] = source
    LakeWriter(tmp_path / "lake").write([row])


def _rows(store: SourceStore) -> list[tuple[Any, ...]]:
    with store._meta.connect() as con:
        return [tuple(r) for r in con.execute("SELECT * FROM ai_first_seen ORDER BY 1, 2")]


def _forget(tmp_path: Path, source: str, at: datetime) -> None:
    """Retention removes the lake day; the rollup's next run removes its own."""
    shutil.rmtree(tmp_path / "lake" / f"source={source}" / f"day={at.date()}")


def test_a_service_seen_in_june_is_not_first_seen_after_its_days_are_removed(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "dns")
    _dns(tmp_path, "dns", JUNE)
    _dns(tmp_path, "dns", OCT_9)
    before = _rollup(tmp_path, store, record=False)  # the rollup as it was before the update
    before.run()
    rollup = _rollup(tmp_path, store)
    rollup.run()  # its first run fills the record from the days indexed then
    usage = Usage(rollup._engine, rollup._catalog, rollup)
    assert usage.record_began() == JUNE.date()
    _forget(tmp_path, "dns", JUNE)
    assert rollup.run().removed == 1
    index = usage.first_seen(None)
    assert index["service:chatgpt"] == JUNE
    assert not flags.is_new(flags.first_ever(index, "service:chatgpt", OCT_9), OCTOBER)
    # The kept days alone call it first seen in October: what every page read before.
    kept = before.first_seen(None)
    assert kept["service:chatgpt"] == OCT_9
    assert flags.is_new(flags.first_ever(kept, "service:chatgpt", OCT_9), OCTOBER)
    assert usage.record_began() == JUNE.date()  # the record keeps when it began


def test_the_record_keeps_the_earliest_time(tmp_path: Path) -> None:
    store = _store(tmp_path, "dns")
    _dns(tmp_path, "dns", OCT_9)
    rollup = _rollup(tmp_path, store)
    rollup.run()
    assert rollup.record_began() == OCT_9.date()  # the day its first run indexed
    assert _rows(store) == [("dns", "service:chatgpt", "2026-10-09T09:00:00.000000+00:00")]
    _dns(tmp_path, "dns", OCT_9 - timedelta(days=2))  # an older day, arrived late
    _dns(tmp_path, "dns", OCT_9 + timedelta(hours=5))  # later use, the day rebuilt
    assert rollup.run().built == 2
    assert rollup.record_began() == (OCT_9 - timedelta(days=2)).date()
    _forget(tmp_path, "dns", OCT_9 - timedelta(days=2))
    rollup.run()
    assert rollup.first_seen(None)["service:chatgpt"] == OCT_9 - timedelta(days=2)
    assert rollup.record_began() == (OCT_9 - timedelta(days=2)).date()
    # Times are compared as text: one width, so a fraction of a second never misorders.
    record = FirstSeenRecord(store._meta)
    record.add(
        "dns", OCT_9.date(), {"service:x": datetime(2026, 10, 9, 10, 0, 0, 500000, tzinfo=UTC)}
    )
    record.add("dns", OCT_9.date(), {"service:x": datetime(2026, 10, 9, 10, tzinfo=UTC)})
    record.add("dns", OCT_9.date(), {"service:x": datetime(2026, 10, 9, 10, 0, 1, tzinfo=UTC)})
    assert record.read(["dns"])["service:x"] == datetime(2026, 10, 9, 10, tzinfo=UTC)


def test_older_days_loaded_after_the_first_fill_move_its_start_back(tmp_path: Path) -> None:
    """A fresh install fills the record before any closed day exists, so it begins today;
    days loaded later from the files' older lines are days it holds, so it began with them,
    and the report never names a start after the month whose first times it holds."""
    store = _store(tmp_path, "dns", "quiet")
    _dns(tmp_path, "dns", NOW)  # today so far: not a closed day yet
    rollup = _rollup(tmp_path, store)
    rollup.run()
    assert rollup.record_began() == NOW.date()
    _dns(tmp_path, "dns", OCT_9)
    _dns(tmp_path, "dns", JUNE)  # backfilled, oldest last
    rollup.run()
    assert rollup.record_began() == JUNE.date()
    assert rollup.first_seen(None)["service:chatgpt"] == JUNE
    # A day it indexes with no AI use is held too; a later day never moves it forward.
    _dns(tmp_path, "quiet", JUNE - timedelta(days=3), host="intranet.example")
    _dns(tmp_path, "dns", OCT_9 + timedelta(hours=5))
    rollup.run()
    assert rollup.record_began() == (JUNE - timedelta(days=3)).date()
    # A day of a source no longer configured is not held, so it moves nothing.
    _dns(tmp_path, "gone", JUNE - timedelta(days=9))
    rollup.run()
    assert rollup.record_began() == (JUNE - timedelta(days=3)).date()


def test_an_install_whose_record_began_after_its_rows_is_moved_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Migration 91: a start set by the first fill before older days were loaded."""
    monkeypatch.setattr(metadb, "MIGRATIONS", MIGRATIONS[:90])
    for sid, began in (("dns", "2026-12-07"), ("old", "2026-05-01"), ("none", None)):
        (tmp_path / sid).mkdir()
        meta = MetaDB(tmp_path / sid / "meta.sqlite")
        with meta.connect() as con:
            con.execute(
                "INSERT INTO install_settings (id, ai_first_seen_from) VALUES (1, ?)", (began,)
            )
            con.executemany(
                "INSERT INTO ai_first_seen VALUES ('dns', ?, ?)",
                [("service:chatgpt", "2026-11-03T09:00:00.000000+00:00"),
                 ("mcp:wiki", "2026-11-20T09:00:00.000000+00:00")],
            )  # fmt: skip
    monkeypatch.setattr(metadb, "MIGRATIONS", MIGRATIONS)
    got = {
        sid: FirstSeenRecord(MetaDB(tmp_path / sid / "meta.sqlite")).began()
        for sid in ("dns", "old", "none")
    }
    assert got == {"dns": date(2026, 11, 3), "old": date(2026, 5, 1), "none": None}


def test_agent_keys_are_not_kept(tmp_path: Path) -> None:
    store = _store(tmp_path, "hooks")
    _hooks(tmp_path, "hooks", OCT_9)
    rollup = _rollup(tmp_path, store)
    rollup.run()
    indexed = rollup.first_seen(["hooks"])
    assert "mcp:wiki" in indexed and any(k.startswith("agent:") for k in indexed)
    assert [k for _, k, _ in _rows(store)] == ["mcp:wiki"]
    _forget(tmp_path, "hooks", OCT_9)
    rollup.run()
    assert rollup.first_seen(None) == {"mcp:wiki": OCT_9}


def test_the_record_holds_no_person_device_or_address(tmp_path: Path) -> None:
    store = _store(tmp_path, "dns", "hooks")
    _dns(tmp_path, "dns", OCT_9)
    _hooks(tmp_path, "hooks", OCT_9)
    _rollup(tmp_path, store).run()
    with store._meta.connect() as con:
        columns = [r["name"] for r in con.execute("PRAGMA table_info(ai_first_seen)")]
    assert columns == ["source_id", "key", "first_at"]
    rows = _rows(store)
    assert {k for _, k, _ in rows} == {"service:chatgpt", "mcp:wiki"}
    held = json.dumps(rows)
    for value in (ADDRESS, "alice", "ws-0042", "s-1"):
        assert value not in held


def test_a_viewer_reads_only_their_sources_first_times(tmp_path: Path) -> None:
    store = _store(tmp_path, "dns", "dns2")
    _dns(tmp_path, "dns", JUNE)
    _dns(tmp_path, "dns2", OCT_9)
    _dns(tmp_path, "dns2", OCT_9, host="claude.ai")
    rollup = _rollup(tmp_path, store)
    rollup.run()
    _forget(tmp_path, "dns", JUNE)
    rollup.run()
    assert rollup.first_seen(None) == {"service:chatgpt": JUNE, "service:claude": OCT_9}
    assert rollup.first_seen(["dns2"]) == {"service:chatgpt": OCT_9, "service:claude": OCT_9}
    assert rollup.first_seen(["dns"]) == {"service:chatgpt": JUNE}
    assert rollup.first_seen([]) == {}


def test_removed_with_its_source(tmp_path: Path) -> None:
    store = _store(tmp_path, "dns", "dns2")
    _dns(tmp_path, "dns", OCT_9)
    _dns(tmp_path, "dns2", OCT_9)
    rollup = _rollup(tmp_path, store)
    rollup.run()
    assert store.delete("dns")
    assert [s for s, _, _ in _rows(store)] == ["dns2"]
    # Its folder ages out later; a day of it built again meanwhile writes nothing back.
    _dns(tmp_path, "dns", OCT_9 + timedelta(hours=5))
    assert rollup.run().built == 1
    assert [s for s, _, _ in _rows(store)] == ["dns2"]


HELPER = ServiceDef(id="helper", name="Helper", kind="chat", domains=("helper.example",))


def test_a_domain_mapped_by_mistake_then_removed_is_judged_from_the_kept_days(
    tmp_path: Path,
) -> None:
    """ADR-0035 row 5: a catalog change changes which events count, so the record forgets
    the service keys it touches and the days built again fill them from the days kept."""
    store = _store(tmp_path, "dns")
    rollup = _rollup(tmp_path, store)
    catalog = rollup._catalog
    catalog.add_custom(
        HELPER.model_copy(update={"domains": ("helper.example", "intranet.example")}), "admin"
    )
    _dns(tmp_path, "dns", JUNE, host="intranet.example")  # the mistaken domain's traffic
    _dns(tmp_path, "dns", JUNE)  # ChatGPT, untouched by the change
    _dns(tmp_path, "dns", OCT_9, host="helper.example")  # the service's real first use
    rollup.run()
    _forget(tmp_path, "dns", JUNE)
    rollup.run()
    assert rollup.first_seen(None)["service:helper"] == JUNE  # the mistake, kept past June
    table = catalog.domain_table()
    catalog.domain_table = lambda: [p for p in table if p[1] != "intranet.example"]
    assert rollup.run().built == 1  # the kept day, built with the corrected domains
    index = rollup.first_seen(None)
    assert index["service:helper"] == OCT_9
    assert flags.is_new(flags.first_ever(index, "service:helper", OCT_9), OCTOBER)
    assert index["service:chatgpt"] == JUNE  # a key the change does not touch keeps its time
    # Longest domain wins a host, so a domain under or over a changed one is touched too.
    before = {("chatgpt", "chatgpt.com"), ("x", "x.example")}
    assert _touched(before, before | {("y", "eu.chatgpt.com")}) == {"chatgpt", "y"}


def test_a_custom_service_deleted_and_added_again_is_judged_from_the_kept_days(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "dns")
    rollup = _rollup(tmp_path, store)
    catalog = rollup._catalog
    mistaken = HELPER.model_copy(update={"domains": ("helper.example", "intranet.example")})
    catalog.add_custom(mistaken, "admin")
    _dns(tmp_path, "dns", JUNE, host="intranet.example")
    _dns(tmp_path, "dns", OCT_9, host="helper.example")
    rollup.run()
    _forget(tmp_path, "dns", JUNE)
    rollup.run()
    # Removed and added again as it was: the same domains count the same events.
    catalog.delete_custom("helper")
    catalog.add_custom(mistaken, "admin")
    rollup.run()
    assert rollup.first_seen(None)["service:helper"] == JUNE
    # Removed, run, and added again without the mistaken domain: judged from the kept days.
    catalog.delete_custom("helper")
    rollup.run()
    assert "service:helper" not in rollup.first_seen(None)
    assert [k for _, k, _ in _rows(store)] == []
    catalog.add_custom(HELPER, "admin")
    rollup.run()
    assert rollup.first_seen(None)["service:helper"] == OCT_9
