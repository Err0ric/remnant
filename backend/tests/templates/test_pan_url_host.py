"""Palo Alto URL Filtering rows give the URL's host as the destination host (owner list
2026-11-26, item 2). AI usage then reads the host from the column instead of parsing
`unmapped`, and counts exactly what it counted before: the same host for every row, each
row once. Other THREAT subtypes put a file name or a path in the same field, which names
no host, so they leave the column empty."""

import json
from datetime import UTC, datetime
from typing import Any

import duckdb
import pytest

from app.ai.usage import _ANY_HOST, HOST_EXPR, rollup_build_sql
from app.core.schema import COLUMN_NAMES, duckdb_create_table_sql
from app.engine import ai_hosts
from app.ingest.records import DecodedLine
from app.templates.loader import load_dir
from app.templates.registry import STARTER_DIR
from app.templates.runtime import TemplateNormalizer
from app.templates.tables import load_tables

pytestmark = pytest.mark.templates
TABLES, _ = load_tables(STARTER_DIR / "maps")
TEMPLATES, _ = load_dir(STARTER_DIR, TABLES)
THREAT = TEMPLATES["paloalto_threat"]
NOW = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
STAMP = "2026/10/09 20:41:11"
CATALOG = [("chatgpt", "chatgpt.com"), ("claude", "claude.ai")]

# The URL as the firewall writes it (host and path, no scheme) and the host it names.
URLS = [
    ("chatgpt.com/", "chatgpt.com"),
    ("chatgpt.com", "chatgpt.com"),
    ("chatgpt.com/c/1?q=a,b", "chatgpt.com"),
    ('chatgpt.com/a "b" c', "chatgpt.com"),
    ("chatgpt.com:8443/api/v1/x", "chatgpt.com"),
    ("chatgpt.com?q=1", "chatgpt.com"),
    ("chatgpt.com#top", "chatgpt.com"),
    ("https://chatgpt.com/s", "chatgpt.com"),
    ("claude.ai./chat", "claude.ai"),
    ("Claude.AI/Chat", "Claude.AI"),
    ("api.claude.ai/v1", "api.claude.ai"),
    ("www.example.com/a.b/c.d", "www.example.com"),
    ("203.0.113.77/x", "203.0.113.77"),
]
# Values of a url row that name no host: the column stays empty and the row is still ok.
NO_HOST = ["", "/cgi-bin/x", "[2001:db8::10]:8443/x", "...", ":8443/x", "?q=1"]
# What other subtypes write there: a file name, a path, or a URL the threat was seen in.
OTHER = [
    ("virus", "invoice.zip"),
    ("file", "report, final.pdf"),
    ("wildfire", "setup.exe"),
    ("vulnerability", "/cgi-bin/x"),
    ("spyware", "chatgpt.com/beacon"),
    ("data", "claude.ai"),
    ("scan", ""),
]


def line(subtype: str, url: str, n: int = 0) -> str:
    assert THREAT.payload.csv is not None
    values = {
        "receive_time": STAMP, "type": "THREAT", "subtype": subtype, "generated_time": STAMP,
        "source_address": f"10.20.1.{5 + n % 3}", "destination_address": "203.0.113.77",
        "source_user": "example\\alice", "source_port": "51300", "destination_port": "443",
        "action": "alert", "url_filename": url, "threat_id": "(9999)", "category": "any",
        "severity": "informational", "device_name": "pa-fw01",
    }  # fmt: skip
    cells = ["1", *(values.get(c, "") for c in THREAT.payload.csv.columns[1:])]
    quoted = ['"' + c.replace('"', '""') + '"' if ("," in c or '"' in c) else c for c in cells]
    return "<14>Oct  9 20:41:12 pa-fw01 " + ",".join(quoted)


def parse(text: str) -> dict[str, Any]:
    norm = TemplateNormalizer(THREAT, "fw", clock=lambda: NOW, tables=TABLES)
    row = norm.normalize(DecodedLine(text=text, bytes_invalid=False, truncated=False))
    assert row["raw"] == text
    return row


@pytest.mark.parametrize(("url", "host"), URLS)
def test_a_url_row_gives_the_host_of_its_url(url: str, host: str) -> None:
    row = parse(line("url", url))
    assert (row["parse_status"], row["parse_errors"]) == ("ok", None)
    assert row["dst_endpoint_hostname"] == host
    # The whole URL stays where it was, as written.
    assert json.loads(row["unmapped"])["url_filename"] == url
    assert "url_host" not in json.loads(row["unmapped"])


@pytest.mark.parametrize("url", NO_HOST)
def test_a_url_row_that_names_no_host_leaves_the_column_empty(url: str) -> None:
    row = parse(line("url", url))
    assert (row["parse_status"], row["parse_errors"]) == ("ok", None)
    assert row["dst_endpoint_hostname"] is None
    assert json.loads(row["unmapped"]).get("url_filename") == (url or None)


@pytest.mark.parametrize(("subtype", "value"), OTHER)
def test_other_subtypes_never_fill_the_host(subtype: str, value: str) -> None:
    row = parse(line(subtype, value))
    assert (row["parse_status"], row["parse_errors"]) == ("ok", None)
    assert row["dst_endpoint_hostname"] is None
    assert json.loads(row["unmapped"]).get("url_filename") == (value or None)
    assert "url_host" not in json.loads(row["unmapped"])


@pytest.mark.parametrize(
    "url", ["." * 10_240, "a." * 5_120, "x" * 10_240, "a" + ".." * 5_120 + "/"]
)
def test_ten_kilobytes_of_garbage_in_the_url_never_fails_the_row(url: str) -> None:
    row = parse(line("url", url))
    assert "internal:" not in (row["parse_errors"] or "")
    assert "transform_" not in (row["parse_errors"] or "")
    assert (row["dst_endpoint_hostname"] or "").strip(".") == (row["dst_endpoint_hostname"] or "")


def _events(rows: list[dict[str, Any]]) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(duckdb_create_table_sql())
    con.execute(ai_hosts.macro_sql())  # as every engine connection defines them (D294)
    marks = ", ".join("?" * len(COLUMN_NAMES))
    con.executemany(
        f"INSERT INTO events VALUES ({marks})",  # test table
        [[row[c] for c in COLUMN_NAMES] for row in rows],
    )
    return con


def _counted(rows: list[dict[str, Any]]) -> tuple[list[Any], list[Any]]:
    """What AI usage makes of the rows: the host it reads from each event, and the rows
    its daily rollup keeps (service, person, machine, address, hour, and events)."""
    con = _events(rows)
    hosts = con.execute(
        f"SELECT event_id, {HOST_EXPR} FROM events WHERE {_ANY_HOST} ORDER BY 1"
    ).fetchall()
    kept = con.execute(rollup_build_sql(CATALOG)).fetchall()
    return hosts, sorted(kept, key=repr)


def test_ai_usage_counts_a_filled_row_as_it_counted_the_url_in_unmapped() -> None:
    made = [("url", url) for url, _ in URLS] + [("url", url) for url in NO_HOST] + OTHER
    now = [parse(line(subtype, url, n)) for n, (subtype, url) in enumerate(made)]
    assert sum(r["dst_endpoint_hostname"] is not None for r in now) == len(URLS)
    # The same events as version 1.1.0 stored them: the URL in unmapped, no host column.
    before = [{**r, "dst_endpoint_hostname": None} for r in now]
    hosts_now, kept_now = _counted(now)
    hosts_before, kept_before = _counted(before)
    assert hosts_now == hosts_before  # the same host for every event, each event once
    assert kept_now == kept_before
    by_service: dict[str, int] = {}
    for kept in kept_now:
        by_service[kept[2]] = by_service.get(kept[2], 0) + kept[8]
    # URL rows on ChatGPT (8) and Claude (3), and the two other-subtype rows whose value
    # is a URL on them, which AI usage read from unmapped before and still does.
    assert by_service == {"chatgpt": 9, "claude": 4}
