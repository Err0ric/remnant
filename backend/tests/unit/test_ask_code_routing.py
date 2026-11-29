"""ADR-0057 (owner, 2026-11-21): code picks the library query, with no model call, only
when exactly one query clearly matches and code read every value it needs; anything else
goes to the model as before."""

import pytest

from app.search.ask_route import (
    Candidate,
    Entity,
    Plan,
    confident,
    find_entities,
    plan,
    rank,
    read_params,
    taken,
)
from app.search.library import LIBRARY_DIR, Library, load_dir

LIB = Library(load_dir(LIBRARY_DIR))
SEEN = {t for p in LIB.packs for q in p.queries for t in q.requires}


def _pick(question: str, people: set[str] | None = None) -> tuple[Candidate, dict[str, str]] | None:
    entities = find_entities(question, people)
    return confident(question, rank(question, LIB, SEEN), entities)


def _query(ref: str) -> Candidate:
    pack, qid = ref.split("/")
    p = next(p for p in LIB.packs if p.id == pack)
    return Candidate(p, LIB.resolve(next(q for q in p.queries if q.id == qid)), 1.0)


def test_an_address_the_question_names_fills_the_query_and_skips_the_model() -> None:
    got = _pick("Who had this IP address 10.20.1.7?")
    assert got is not None
    c, params = got
    assert c.ref == "paloalto/who_had_ip" and params == {"ip": "10.20.1.7"}


def test_a_person_the_question_names_fills_the_query() -> None:
    got = _pick("What tools did the agent use for dana@example.com?")
    assert got is not None and got[1] == {"person": "dana@example.com"}


@pytest.mark.parametrize(
    "question",
    [
        "Who had this IP address?",  # no address: the default is a sample, never run
        "Who had this IP address 10.20.1.7 or 10.20.1.8?",  # two: the model decides
        "What tools did the agent use?",  # no person: never runs for everyone by guess
        "Which Claude Code tools does alice use?",  # "alice" not read as a person
    ],
)
def test_a_value_code_cannot_read_goes_to_the_model(question: str) -> None:
    assert _pick(question) is None


def test_a_known_person_by_name_is_read() -> None:
    got = _pick("What tools did the agent use for frank?", {"frank"})
    assert got is not None and got[1] == {"person": "frank"}


def test_an_optional_parameter_may_stay_empty_and_a_sampled_default_may_not() -> None:
    files = _query("ai_agents/agents_files_by_person")  # person and path_contains
    found = find_entities("files for dana@example.com")
    assert read_params(files.query, found) == {"person": "dana@example.com"}
    domain = _query("ai_agents/agents_accounts_by_machine")  # company_domain: example.com
    assert read_params(domain.query, []) is None


def test_queries_without_parameters_still_route_as_before() -> None:
    got = _pick("Who uses Claude Code?")
    assert got is not None and got[1] == {}


def test_no_example_question_routes_to_another_query() -> None:
    """Every reviewed example of every query either routes to that query or goes to the
    model: code never picks a different one."""
    for pack in LIB.packs:
        for q in pack.queries:
            for ask in q.ask:
                got = _pick(ask)
                assert got is None or got[0].ref == f"{pack.id}/{q.id}", (ask, got[0].ref)


def test_a_named_address_the_output_cannot_filter_is_taken_by_its_parameter() -> None:
    """who_had_ip has no address column: the address its parameter took narrows it, so
    naming the address no longer stops it from running (ADR-0057 row 3)."""
    q = _query("paloalto/who_had_ip").query
    ip = Entity("ip", "10.20.1.7")
    p = plan(q, ["time", "kind", "device", "mac", "interface", "person"], [ip], {"ip": "10.20.1.7"})
    assert p.unused == [ip] and taken(ip, q, {"ip": "10.20.1.7"})


def test_a_person_is_still_an_exact_filter_when_a_parameter_took_it() -> None:
    """The library's person match is a substring (ana inside dana): the exact identity
    filter stays on top wherever the output has a person column."""
    q = _query("ai_agents/agents_tools_by_person").query
    ana = Entity("user", "ana@example.com")
    p = plan(q, ["person", "tool", "calls", "sessions"], [ana], {"person": "ana@example.com"})
    assert p.unused == [] and p.filters and p.filters[0].startswith("person = ana@example.com")


def test_only_a_parameter_of_the_entitys_kind_takes_it() -> None:
    """A value the model put in another parameter (a path holding a name) never stands in
    for the person filter code binds."""
    q = _query("ai_agents/agents_files_by_person").query
    dana = Entity("user", "dana")
    assert not taken(dana, q, {"path_contains": "dana"})
    assert taken(dana, q, {"person": "dana"})


class _NoEngine:
    """`_plan` only describes the query's columns; the test supplies them."""


def _planned(monkeypatch: pytest.MonkeyPatch, ref: str, columns: list[str], question: str) -> Plan:
    from datetime import UTC, datetime

    from app.engine.duckdb import QueryScope
    from app.search import ask_flow

    monkeypatch.setattr(ask_flow, "output_columns", lambda *a, **k: columns)
    got = _pick(question)
    assert got is not None and got[0].ref == ref
    now = datetime(2026, 11, 4, 15, 30, tzinfo=UTC)
    return ask_flow._plan(
        _NoEngine(),
        got[0],
        dict(got[1]),
        find_entities(question),
        None,
        QueryScope(None),
        now,
        None,
    )


def test_an_address_query_with_no_address_column_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    p = _planned(monkeypatch, "paloalto/who_had_ip", ["time", "kind", "device", "person"],
                 "Who had this IP address 10.20.1.7?")  # fmt: skip
    assert p.unused == [] and p.params["ip"] == "10.20.1.7" and p.filters == []


def test_a_person_with_a_column_is_narrowed_only_by_the_exact_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = _planned(monkeypatch, "ai_agents/agents_tools_by_person",
                 ["person", "tool", "calls", "sessions"],
                 "What tools did the agent use for dana@example.com?")  # fmt: skip
    assert p.params["person"] == "" and p.filters[0].startswith("person = dana@example.com")


def test_a_person_code_did_not_read_keeps_narrowing_the_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model's "bob" (no entity: bob is not a known person) still narrows the query:
    with no exact filter to take its place, the parameter is never left empty."""
    from datetime import UTC, datetime

    from app.engine.duckdb import QueryScope
    from app.search import ask_flow

    monkeypatch.setattr(ask_flow, "output_columns", lambda *a, **k: ["person", "tool", "calls"])
    c = _query("ai_agents/agents_tools_by_person")
    now = datetime(2026, 11, 4, 15, 30, tzinfo=UTC)
    p = ask_flow._plan(
        _NoEngine(),  # type: ignore[arg-type]  # never queried: output_columns is patched
        c, {"person": "bob"}, [], None, QueryScope(None), now, None,
    )  # fmt: skip
    assert p.params["person"] == "bob" and p.filters == []
