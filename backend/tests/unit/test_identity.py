"""Identity keys (ADR-0018): Python and SQL agree, and only certain rewrites merge."""

import duckdb
import pytest

from app.engine import persons
from app.search.identity import (
    IdentityMap,
    is_person,
    key_of,
    key_sql,
    named_person,
)

DOMAINS = ["example.com", "corp.example"]
CASES = [
    ("alice", "alice"),
    ("  Alice ", "alice"),
    ("CORP\\alice", "alice"),
    ("alice@example.com", "alice"),
    ("ALICE@EXAMPLE.COM", "alice"),
    ("CORP\\alice@corp.example", "alice"),
    ("alice@gmail.example", "alice@gmail.example"),  # not an organization domain
    ("alice@sub.example.com", "alice@sub.example.com"),  # subdomains are not assumed
    ("WS-0042$", "ws-0042$"),
    ("o'brien@example.com", "o'brien"),
    ("", ""),
]


@pytest.mark.parametrize(("name", "key"), CASES)
def test_python_and_sql_keys_agree(name: str, key: str) -> None:
    assert key_of(name, DOMAINS) == key
    got = duckdb.connect().execute(f"SELECT {key_sql('$n')}", {"n": name, "id_org": DOMAINS})
    assert got.fetchone() == (key,)


def test_without_domains_nothing_but_case_and_prefix_merges() -> None:
    assert key_of("alice@example.com", []) == "alice@example.com"
    assert key_of("CORP\\Alice", []) == "alice"


def test_aliases_and_display() -> None:
    m = IdentityMap(domains=["example.com"], aliases={"jdoe": "j.doe"})
    m.email_people.add("j.doe")
    assert m.key("JDoe") == "j.doe"
    assert m.keys_for("j.doe@example.com") == ["j.doe", "jdoe"]
    assert m.display("j.doe", False) == "j.doe@example.com"
    # A bare login never seen as an organization address keeps its own name.
    assert m.display("admin", False) == "admin"
    assert m.display("alice", True) == "alice@example.com"


def test_role_accounts_are_not_people() -> None:
    assert not any(is_person(k) for k in ("root", "admin", "svc_backup", "ws-01$", ""))
    assert is_person("alice")


NAMES = [
    "alice", "CORP\\alice", "alice@example.com", "erin", "bob$x", "DC01$\u00a0",
    "DC01$", "CORP\\DC01$", "WS01$@CORP.EXAMPLE", "DC01$\t", "NT AUTHORITY\\SYSTEM", "system",
    "ANONYMOUS LOGON", "NT AUTHORITY\\ANONYMOUS LOGON", "LOCAL SERVICE", "svc_backup",
    "CORP\\svc-sql", "Administrator", "Administrator@CORP.EXAMPLE", "admin@example.com",
    "root", "-", "",
]  # fmt: skip


def test_machine_service_and_builtin_accounts_are_not_people_in_python_and_sql() -> None:
    """One rule (D292): `named_person` and `person_sql` agree on every name, so a page
    that counts in SQL and one that counts in Python leave out the same accounts."""
    sql = persons.person_sql("n")
    con = duckdb.connect()
    con.execute(persons.macro_sql())
    for name in NAMES:
        kept = con.execute(f"SELECT {sql} FROM (SELECT ? AS n)", [name]).fetchone()
        assert kept is not None
        assert (kept[0] is not None) == named_person(name), name
        assert kept[0] in (None, name)
    assert [n for n in NAMES if named_person(n)] == NAMES[:6]
