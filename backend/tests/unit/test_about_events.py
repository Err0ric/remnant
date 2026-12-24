"""The one query behind who and which devices an alert item is about (ADR-0038 row 28):
scheduled runs and the rules re-run after a reparse both ask it."""

from types import SimpleNamespace
from typing import Any

from app.core.errors import AppError, QueryTimeoutError
from app.detect.runner import ABOUT_IDS, about_events
from app.engine.duckdb import QueryScope


class Engine:
    def __init__(self, rows: list[list[Any]], error: AppError | None = None) -> None:
        self.rows, self.error = rows, error
        self.asked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def run(self, *args: Any, **kw: Any) -> Any:
        self.asked.append((args, kw))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(rows=self.rows)


def test_people_and_devices_come_apart_blanks_dropped_and_the_ids_are_capped() -> None:
    engine: Any = Engine([["dana", "ws-0042"], [None, "ws-0043"], ["erin", None], ["", ""]])
    scope = QueryScope(["lin_auth"])
    ids = [f"e{n}" for n in range(ABOUT_IDS + 5)]
    assert about_events(engine, scope, ids, "test.about") == (
        ["dana", "erin"],
        ["ws-0042", "ws-0043"],
    )
    ((args, options),) = engine.asked
    assert "list_contains($ids, event_id)" in args[0] and "LIMIT 100" in args[0]
    assert args[1] is scope and args[2] == {"ids": ids[:ABOUT_IDS]}
    assert options == {"timeout_s": 20, "intel": False, "name": "test.about"}


def test_a_query_that_fails_leaves_the_item_without_them() -> None:
    engine: Any = Engine([], QueryTimeoutError("Query took too long"))
    assert about_events(engine, QueryScope(["lin_auth"]), ["e1"], "test.about") == ([], [])
