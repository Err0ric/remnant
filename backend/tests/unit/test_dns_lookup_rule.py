"""One rule for DNS lookups (D294): `dns_line` names each record's kind, and every library
query that reads DNS records counts them through `LOOKUP_ROW`, written in full."""

import re

import duckdb
import pytest

from app.engine import ai_hosts
from app.engine.ai_hosts import DNS_CLIENT, LOOKUP_ROW
from app.search.library import LIBRARY_DIR, load_dir


def _flat(sql: str) -> str:
    """Whitespace as one space, none inside parentheses, so a line break changes nothing."""
    return re.sub(r"\(\s+", "(", re.sub(r"\s+\)", ")", " ".join(sql.split())))


def test_every_library_query_of_dns_records_reads_them_through_the_one_rule() -> None:
    """A query that names DNS records another way (`class_uid IN (4003)`, `4003=class_uid`,
    or `dns_line` on its own) fails here instead of counting every record."""
    dns = [
        (f"{p.id}/{q.id}", _flat(q.sql))
        for p in load_dir(LIBRARY_DIR)
        for q in p.queries
        # A builtin is built by AI usage itself (`answer_sql`), from the same macros.
        if q.builtin is None and re.search(r"4003|dns_line", q.sql)
    ]
    assert {name for name, _ in dns} == {
        "addresses/dns_names_from_ip",
        "dns_ai/ai_services_dns",
        "dns_ai/ai_services_by_device",
        "dns_ai/dns_top_domains",
        "dns_ai/dns_random_looking_names",
    }
    for name, sql in dns:
        assert _flat(LOOKUP_ROW) in sql, name
        # One client key (one address queries name theirs in the WHERE instead).
        if name != "addresses/dns_names_from_ip":
            assert _flat(DNS_CLIENT) in sql, name
            assert "src_endpoint_ip AS client" not in sql, name
        rest = sql.replace(_flat(LOOKUP_ROW), "")
        assert not re.search(r"4003|dns_line", rest), name


@pytest.mark.parametrize(
    ("activity_id", "src", "host", "dst", "kind"),
    [
        (1, "10.20.1.5", None, "10.20.0.53", "query"),  # BIND: the query received
        (1, "10.20.1.5", None, None, "query"),  # PowerDNS, Unbound, Windows Rcv Q
        (None, "10.20.1.5", None, None, "query"),  # no activity: a record per lookup
        (6, "10.20.1.5", None, "", "query"),  # traffic
        (1, None, None, None, "query"),  # Sysmon 22: the client's own record
        (1, None, "ws-0042.corp.example", "10.20.0.53", "query"),  # who asked, by host name
        (2, "10.20.1.5", None, None, "answer"),  # Unbound: the reply sent
        (2, None, None, "10.20.1.5", "answer"),  # Windows Snd R: the answer to the client
        (2, None, None, "203.0.113.53", "answer"),  # Windows Rcv R: the forwarder's answer
        (1, None, None, "203.0.113.53", "onward"),  # Windows Snd Q: the server's own query
        (1, "", "", "203.0.113.53", "onward"),
    ],
)
def test_dns_line(
    activity_id: int | None, src: str | None, host: str | None, dst: str | None, kind: str
) -> None:
    con = duckdb.connect()
    con.execute(ai_hosts.macro_sql())
    sql = "SELECT dns_line(?::INTEGER, ?::VARCHAR, ?::VARCHAR, ?::VARCHAR)"
    assert con.execute(sql, [activity_id, src, host, dst]).fetchone() == (kind,)
