"""The helpers the entity modules share after the split of `search/entities.py`: one
address test (`core.net.is_ip`), one SQL literal (`ai.drill.lit`), and one text for
the AI flow's Claude Code and MCP inventory rows (`ai_graph._tool_ctes`)."""

import pytest

from app.ai import drill
from app.ai.identity import IdentityMap, person_match
from app.ai.usage import use_from
from app.core.net import is_ip
from app.engine.sqltext import inline
from app.search import ai_graph
from app.search.entities import WHERE


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("192.0.2.7", True),
        ("2001:db8::7", True),
        ("fe80::1%en0", True),  # a scope id is part of an address
        ("dc01", False),
        ("192.0.2.7.example.internal", False),
        ("192.0.2.0/24", False),
        (" 192.0.2.7", False),  # exactly as written: nothing is trimmed
        ("192.0.2.7 ", False),
        ("", False),
    ],
)
def test_an_address_is_told_from_a_machine_name_as_written(text: str, expected: bool) -> None:
    assert is_ip(text) is expected


def test_a_value_in_handoff_sql_stays_one_literal() -> None:
    """A quote in a name, a domain, or a machine is doubled wherever the entity modules
    write a value into Search SQL."""
    assert drill.lit("o'brien") == "'o''brien'"
    assert drill.lits(["a'b", "c"]) == "['a''b', 'c']"
    person = inline(*person_match(IdentityMap(domains=["o'brien.example"]), ["o'brien"]))
    assert "['o''brien.example']" in person and "list_contains(['o''brien'], " in person
    assert "contains(lower(actor_user_name), 'o''brien')" in person
    assert "$id_org" not in person
    machines = ai_graph._machines_sql(["o'pc", "192.0.2.7"])
    assert machines.count("'192.0.2.7', 'o''pc'") == 3
    assert WHERE["ip"].replace("$v", drill.lit("x' OR '1'='1")).count("'x'' OR ''1''=''1'") == 2


CC = "FROM events WHERE template_id = 'claude_code_otel'"
INV = "FROM events WHERE template_id = 'mcp_inventory'"


def test_the_ai_flow_reads_claude_code_and_mcp_inventory_rows_one_way() -> None:
    """The flow from events filters both by the person's rows, each with its own machine
    column, from the range's start (its scope reads before it for who had an address); the
    rollup's flow reads them whole. The rest of the two texts is the same."""
    pre = "list_contains($names, lower(coalesce(who_expr, {m})))"
    only = " AND list_contains($names, lower(coalesce(who_expr, device_hostname)))"
    only += use_from("$start")
    one = ai_graph.ai_sql("('chatgpt', 'chatgpt.com')", "true", pre)
    assert f"{CC}{only}\n),\ninv AS (" in one and f"{INV}{only}\n),\nnet AS (" in one
    everyone = ai_graph.ai_sql("('chatgpt', 'chatgpt.com')", "true")
    bound = use_from("$start")
    assert f"{CC} AND true{bound}\n)," in everyone
    assert f"{INV} AND true{bound}\n),\nnet AS (" in everyone
    rolled = ai_graph.ai_tools_sql("true")
    assert rolled.startswith("\nWITH cc AS (\n")
    assert f"{CC}\n),\ninv AS (" in rolled and f"{INV}\n),\nflow AS (" in rolled
    for text in (one, everyone, rolled):
        assert text.count("cc AS (") == text.count("inv AS (") == 1
    start, end = one.index("cc AS ("), one.index("net AS (")
    assert one[start:end].replace(only, "") == rolled[len("\nWITH ") : rolled.index("flow AS (")]
