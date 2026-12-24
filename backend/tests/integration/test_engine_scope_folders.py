"""Which source folders a scope may read is one rule (`reads._scoped`, CLAUDE.md rule
13): `events`, the AI rollup, its today-so-far folders, and the fact rollups all follow it,
and a result names the sources it read by the same list."""

from pathlib import Path

import duckdb

from app.engine.duckdb import QueryEngine, QueryScope
from tests.integration.test_engine_lock import _load, _rollup_file

COUNTS = (
    "SELECT (SELECT count(*) FROM events), (SELECT count(*) FROM ai_rollup),"
    " (SELECT count(*) FROM ai_today), (SELECT count(*) FROM m365_rollup)"
)


def _engine(tmp_path: Path) -> QueryEngine:
    ai = tmp_path / "rollup" / "ai"
    for source in ("hr_vpn", "linux_auth"):
        _load(
            tmp_path / "lake",
            source,
            b"<38>Oct  9 22:00:00 vpn.example.com vpnd[1]: user login bob\n",
        )
        _rollup_file(ai, source)
        _rollup_file(tmp_path / "rollup" / "m365", source)
        today = ai / "today" / f"source={source}" / "part-1.parquet"
        today.parent.mkdir(parents=True)
        duckdb.connect().execute(f"COPY (SELECT 1 AS n) TO '{today}'")
    return QueryEngine(
        tmp_path / "lake", rollup_dir=ai, m365_rollup_dir=tmp_path / "rollup" / "m365"
    )


def test_every_table_reads_only_the_scopes_source_folders(tmp_path: Path) -> None:
    eng = _engine(tmp_path)
    one = QueryScope(["hr_vpn"])
    for dirs in (
        eng._source_dirs(one),
        eng.rollup_dirs(one),
        eng.rollup_dirs(one, table="m365_rollup"),
        eng._today_dirs(one),
    ):
        assert [d.name for d in dirs] == ["source=hr_vpn"]
    mine = eng.run(COUNTS, one, rollup=True)
    assert (mine.rows, mine.sources) == ([[1, 1, 1, 1]], ["hr_vpn"])
    every = eng.run(COUNTS, QueryScope(None), rollup=True)
    assert (every.rows, every.sources) == ([[2, 2, 2, 2]], ["hr_vpn", "linux_auth"])
    assert eng.run(COUNTS, QueryScope([]), rollup=True).rows == [[0, 0, 0, 0]]
