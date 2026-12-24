"""`lookup_row` reads the source's day as one key, not a correlated `NOT EXISTS`, and
counts the same rows: queries and answers, several days and sources, rows with no time or
no source, every kind of bounds."""

import random
from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from app.engine import ai_hosts


def _before(lo: str | None = None, hi: str | None = None) -> str:
    """The rule as it was (D294, #766), kept here as the reference."""
    bounds = f" AND k.time BETWEEN {lo} AND {hi}" if lo and hi else ""
    bounds = f" AND k.time >= {lo}" if lo and not hi else bounds
    line = ai_hosts.DNS_LINE
    return (
        f"class_uid = 4003 AND {line} <> 'onward' AND ({line} = 'query' OR NOT EXISTS ("
        "SELECT 1 FROM events k WHERE k.class_uid = 4003 AND k.source_id = events.source_id"
        " AND dns_line(k.activity_id, k.src_endpoint_ip, k.src_endpoint_hostname,"
        " k.dst_endpoint_ip) = 'query' AND CAST(k.time AS DATE) = CAST(events.time AS DATE)"
        f"{bounds}))"
    )


DAY0 = datetime(2026, 10, 5, tzinfo=UTC)
SOURCES = ("dns_qa", "dns_answers", "dns_mixed", "proxy01", None)
# (activity_id, src, host, dst): a client query, a host-named query, an answer to a client,
# a forwarder's answer, the server's onward query, and a record with no activity.
LINES = (
    (1, "10.20.1.5", None, None),
    (1, None, "ws-0042.corp.example", "10.20.0.53"),
    (2, None, None, "10.20.1.5"),
    (2, None, None, "203.0.113.53"),
    (1, None, None, "203.0.113.53"),
    (None, "10.20.1.6", None, None),
)


@pytest.fixture(scope="module")
def con() -> duckdb.DuckDBPyConnection:
    rnd = random.Random(7)
    rows = []
    for i in range(3000):
        source = rnd.choice(SOURCES)
        day = rnd.randrange(4)
        activity, src, host, dst = rnd.choice(LINES)
        # dns_answers logs answers only; dns_qa logs queries only on day 1.
        if source == "dns_answers" and activity != 2:
            activity, src, host, dst = LINES[2]
        if source == "dns_qa" and day != 1 and (activity != 2):
            activity, src, host, dst = LINES[3]
        at = DAY0 + timedelta(days=day, seconds=rnd.randrange(86400))
        time = None if rnd.random() < 0.03 else at
        klass = 4001 if source == "proxy01" and rnd.random() < 0.5 else 4003
        rows.append((i, klass, activity, src, host, dst, source, time))
    c = duckdb.connect()
    c.execute("SET TimeZone = 'UTC'")
    c.execute(ai_hosts.macro_sql())
    c.execute(
        "CREATE TABLE events (id INTEGER, class_uid INTEGER, activity_id INTEGER,"
        " src_endpoint_ip VARCHAR, src_endpoint_hostname VARCHAR, dst_endpoint_ip VARCHAR,"
        " source_id VARCHAR, time TIMESTAMPTZ)"
    )
    c.executemany("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    return c


def _ids(con: duckdb.DuckDBPyConnection, where: str) -> list[int]:
    sql = f"SELECT id FROM events WHERE {where} ORDER BY id"
    return [r[0] for r in con.execute(sql).fetchall()]


LO, HI = "TIMESTAMPTZ '2026-10-06 12:00:00+00'", "TIMESTAMPTZ '2026-10-08 06:00:00+00'"


@pytest.mark.parametrize(("lo", "hi"), [(None, None), (LO, None), (LO, HI)])
def test_the_rule_counts_the_same_rows_as_before(
    con: duckdb.DuckDBPyConnection, lo: str | None, hi: str | None
) -> None:
    new = _ids(con, ai_hosts.lookup_row(lo, hi))
    assert new == _ids(con, _before(lo, hi))
    # Every case is in the data: answers counted and dropped, no time, no source.
    assert 0 < len(new) < len(_ids(con, "class_uid = 4003"))
    assert _ids(con, f"time IS NULL AND ({ai_hosts.lookup_row(lo, hi)})")
    assert _ids(con, f"source_id IS NULL AND ({ai_hosts.lookup_row(lo, hi)})")
    counted = f"(class_uid IS DISTINCT FROM 4003 OR ({_before(lo, hi)}))"
    assert _ids(con, ai_hosts.counted_row(lo, hi)) == _ids(con, counted)


def test_an_answer_counts_only_on_a_day_its_source_logged_no_query(
    con: duckdb.DuckDBPyConnection,
) -> None:
    answers = f"activity_id = 2 AND time IS NOT NULL AND ({ai_hosts.lookup_row()})"
    days = {r[0] for r in con.execute(
        f"SELECT DISTINCT CAST(time AS DATE) FROM events WHERE source_id = 'dns_qa' AND {answers}"
    ).fetchall()}  # fmt: skip
    assert days == {(DAY0 + timedelta(days=d)).date() for d in (0, 2, 3)}
