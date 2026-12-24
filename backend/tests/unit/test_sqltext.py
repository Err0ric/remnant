"""SQL text is rewritten only where it is code, never inside a literal (T104)."""

import re

import pytest

from app.ai.identity import IdentityMap, person_match
from app.core.errors import QueryRejectedError
from app.engine.duckdb import _fast_lists
from app.engine.sqltext import in_code, inline, sub_code
from app.search.params import compile_sql, identity_values, placeholders, refuse_bound

DOLLAR = re.compile(r"\$id_org")


@pytest.mark.parametrize(
    ("sql", "found"),
    [
        ("SELECT $id_org", 1),
        ("SELECT '$id_org'", 0),
        ("SELECT 'it''s $id_org'", 0),
        ('SELECT "$id_org" FROM t', 0),
        ("SELECT E'a\\' $id_org'", 0),  # an escaped quote does not end the literal
        ("SELECT E'a\\\\', $id_org", 1),  # an escaped backslash does
        ("SELECT $q$ $id_org $q$", 0),  # dollar-quoted
        ("SELECT 'x', $id_org, 'y'", 1),
    ],
)
def test_code_is_what_duckdb_reads_as_code(sql: str, found: int) -> None:
    assert len(in_code(DOLLAR, sql)) == found


def test_sub_code_leaves_literals_as_written() -> None:
    sql = "SELECT $id_org, '$id_org', \"$id_org\""
    assert sub_code(DOLLAR, lambda m: "X", sql) == "SELECT X, '$id_org', \"$id_org\""


def test_a_placeholder_inside_a_literal_is_its_text() -> None:
    sql = (
        "SELECT * FROM events WHERE actor_user_name = '{{person:actor_user_name}}{{start}}'"
        " AND time >= {{start}}"
    )
    assert placeholders(sql) == {"start"}
    out = compile_sql(sql)
    assert "'{{person:actor_user_name}}{{start}}'" in out and "time >= $start" in out
    assert identity_values(sql, None) == {}


def test_a_bound_name_inside_a_literal_is_not_refused() -> None:
    refuse_bound("SELECT * FROM events WHERE actor_user_name = '$id_org'")
    with pytest.raises(QueryRejectedError):
        refuse_bound("SELECT * FROM events WHERE list_contains($id_org, 'x')")
    with pytest.raises(QueryRejectedError):
        refuse_bound("SELECT * FROM events WHERE x = 'a' || $ /* */ id_org")


def test_a_long_list_rewrite_never_reaches_a_literal() -> None:
    names = [f"n{i}" for i in range(100)]
    sql, params = _fast_lists("SELECT list_contains($names, x), '$names' FROM t", {"names": names})
    assert sql == "SELECT list_contains(string_split($names, chr(31)), x), '$names' FROM t"
    assert params is not None and isinstance(params["names"], str)


def test_the_person_condition_writes_no_name_into_its_domains() -> None:
    """The root cause: the domains were written into the whole condition after the names,
    so a name holding `$id_org` was rewritten with them. The server binds the names; the
    Logs link writes the same condition's values in, in one pass."""
    cond, bound = person_match(IdentityMap(domains=["example.com"]), ["u$id_org"])
    assert "u$id_org" not in cond and bound["keys"] == ["u$id_org"]
    link = inline(cond, bound)
    assert link.count("'u$id_org'") == 2 and link.count("$id_org") == 2
    assert "['example.com']" in link


def test_inline_writes_each_value_in_once() -> None:
    sql = "SELECT $a, $ab, '$a', $missing"
    assert inline(sql, {"a": "$ab", "ab": ["x'y"]}) == "SELECT '$ab', ['x''y'], '$a', $missing"
