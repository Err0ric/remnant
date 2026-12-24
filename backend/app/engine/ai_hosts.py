"""Two rules AI usage reads events with, as SQL macros defined on every query connection, so
server-built SQL and the library's DNS queries call one definition (as `access_outcome`).

`dns_line` (owner, 2026-11-27, D294) says what a DNS Activity record is when lookups are
counted: an `answer` (activity 2), a `query` from a client (it names who asked, by address
or host name, or no address at all: a client's own record such as Sysmon event 22), or the
server's `onward` query (it names where it was sent but not who asked), which never counts.
It is called on class 4003 rows only, with `class_uid` compared beside it, so `narrow` still
reads the class pin.

`json_host` is the destination host DNS, proxy, and firewall templates leave in `unmapped`.
The JSON is parsed only when `unmapped` holds one of the keys as text (a parsed key is
always written as "key"), so most rows never parse it."""

from typing import Final

DNS_LINE: Final[str] = (
    "dns_line(activity_id, src_endpoint_ip, src_endpoint_hostname, dst_endpoint_ip)"
)
_DNS_MACRO: Final[str] = (
    "CREATE OR REPLACE TEMP MACRO dns_line(a, s, h, d) AS CASE WHEN coalesce(a, 1) = 2 THEN"
    " 'answer' WHEN nullif(s, '') IS NOT NULL OR nullif(h, '') IS NOT NULL"
    " OR nullif(d, '') IS NULL THEN 'query' ELSE 'onward' END"
)
# A row's source and day as one text key, for `lookup_row`.
_DAY_KEY: Final[str] = "({t}.source_id || '|' || CAST(CAST({t}.time AS DATE) AS VARCHAR))"
# Any row but a DNS server's own onward query; and a DNS row's `ans` (NULL on others).
NOT_ONWARD: Final[str] = f"(class_uid IS DISTINCT FROM 4003 OR {DNS_LINE} <> 'onward')"
ANS: Final[str] = f"(CASE WHEN class_uid = 4003 THEN {DNS_LINE} = 'answer' END)"
# One lookup line kind per source and day, over rows that carry `ans` (`dns_line` is
# 'answer'), `t`, and `source_id`: a source that logged any query from a client that day
# counts its queries only; one that logged none counts its answers.
ONE_KIND: Final[str] = (
    "ans IS NOT TRUE"
    " OR bool_or(NOT ans) OVER (PARTITION BY source_id, strftime(t, '%Y-%m-%d')) IS NOT TRUE"
)


def lookup_row(lo: str | None = None, hi: str | None = None) -> str:
    """The same choice in a plain query, for queries that cannot hold a window or read
    only part of a day's rows (a library query with group keys, `ask_drill.base`; a Logs
    link; a check of new rows; one address's or one person's rows): a DNS record counts
    when it is a client's query, or an answer from a source that logged no client query
    that day, between `lo` and `hi` (SQL) when given (from `lo`, when only it is), else in
    the query's scope.

    The source and day are one key read once (`source_id|day`; the day is always the last
    ten characters, so two keys never meet). A correlated `NOT EXISTS` cost the answers
    times that day's queries, which timed AI Watch out on a busy DNS source. A row with no
    time or no source matches no key, as it matched no query before, so it is kept."""
    bounds = f" AND k.time BETWEEN {lo} AND {hi}" if lo and hi else ""
    bounds = f" AND k.time >= {lo}" if lo and not hi else bounds
    return (
        f"class_uid = 4003 AND {DNS_LINE} <> 'onward' AND ({DNS_LINE} = 'query'"  # noqa: S608
        " OR events.time IS NULL OR events.source_id IS NULL"
        f" OR {_DAY_KEY.format(t='events')} NOT IN (SELECT {_DAY_KEY.format(t='k')}"
        " FROM events k WHERE k.class_uid = 4003 AND dns_line(k.activity_id,"
        " k.src_endpoint_ip, k.src_endpoint_hostname, k.dst_endpoint_ip) = 'query'"
        f" AND k.time IS NOT NULL AND k.source_id IS NOT NULL{bounds}))"
    )  # fixed SQL text; the bounds are fixed text or placeholders


# Who asked, in the library's DNS queries: the address, else the host name, else the
# machine that logged it (a server's log of answers alone), as AI usage keys its hourly rows.
DNS_CLIENT: Final[str] = (
    "coalesce(nullif(src_endpoint_ip, ''), nullif(src_endpoint_hostname, ''), device_hostname)"
)
# The library's DNS queries embed this text, and a test holds them to it.
LOOKUP_ROW: Final[str] = lookup_row("{{start}}", "{{end}}")


def counted_row(lo: str | None = None, hi: str | None = None) -> str:
    """Any row of another class, or a DNS record `lookup_row` counts."""
    return f"(class_uid IS DISTINCT FROM 4003 OR ({lookup_row(lo, hi)}))"


JSON_HOST: Final[str] = "json_host(unmapped)"
JSON_KEYS: Final = ("query", "qname", "url", "url_filename", "hostname", "dstname")
_JSON_MACRO: Final[str] = (
    "CREATE OR REPLACE TEMP MACRO json_host(u) AS CASE WHEN "
    + " OR ".join(f"contains(u, '\"{k}\"')" for k in JSON_KEYS)
    + " THEN coalesce("
    + ", ".join(f"json_extract_string(u, '$.{k}')" for k in JSON_KEYS)
    + ") END"
)


def macro_sql() -> str:
    return f"{_DNS_MACRO};\n{_JSON_MACRO}"
