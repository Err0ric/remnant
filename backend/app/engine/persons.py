"""Who is a person, one rule (owner, 2026-11-27; D292).

A logged account name is tested in lower case, trimmed, without its `DOMAIN\\` prefix and
without its `@domain` or `@REALM` (`CORP\\WS01$`, `WS01$@CORP.EXAMPLE`, and
`admin@example.com` are tested as `ws01$`, `ws01$`, and `admin`). It is not a person's
when what is left ends in `$` (a machine account), starts with `svc` (a service account),
or is one of the role and built-in names below. The SQL macro `person_name(name)` is
defined on every query connection, beside `access_outcome`: it gives the name back when
it is a person's and NULL otherwise. `search.identity` holds the same rule in Python
(`named_person`, over `is_person`) and a test holds the two equal. The address-to-person
rule, the People & devices Users list, and the AI counts of network use (firewall, proxy,
DNS: the use rows and AI Watch's check) read it. The page of one host or address, the
names of Copilot conversations, and the owners of agents and MCP servers do not (D292).
"""

from __future__ import annotations

from typing import Final

NOT_PEOPLE: Final[frozenset[str]] = frozenset(
    {
        "root", "admin", "administrator", "system", "guest", "nobody", "daemon", "local service",
        "network service", "anonymous", "anonymous logon", "user", "test", "ubuntu", "oracle",
        "postgres", "www-data", "-",
    }
)  # fmt: skip

# The characters trimmed from a name's ends, in SQL and in `identity.named_person`.
TRIMMED: Final[str] = " \t\n\x0b\x0c\r"
_TRIM: Final[str] = "trim(name, ' ' || chr(9) || chr(10) || chr(11) || chr(12) || chr(13))"
_KEY: Final[str] = f"split_part(regexp_replace(lower({_TRIM}), '^[^\\\\@]*\\\\', ''), '@', 1)"


def person_sql(col: str) -> str:
    """`col` when it names a person, else NULL (the macro; the name is tested trimmed and
    comes back as it was)."""
    return f"person_name({col})"


def macro_sql() -> str:
    """The macro, written as a scalar subquery so the key is worked out once and the tests
    read it by name. DuckDB then tests each distinct name once (it joins the result back to
    the rows), which is what keeps a scan of every sign-in as fast as before: with the key
    repeated in each test, three million names took 4.7 s where this takes 0.06 s."""
    names = ", ".join(f"'{n}'" for n in sorted(NOT_PEOPLE))
    test = f"k = '' OR ends_with(k, '$') OR starts_with(k, 'svc') OR k IN ({names})"
    body = f"SELECT CASE WHEN {test} THEN NULL ELSE name END FROM (SELECT {_KEY} AS k)"  # noqa: S608  # fixed text
    return f"CREATE OR REPLACE TEMP MACRO person_name(name) AS ({body})"
