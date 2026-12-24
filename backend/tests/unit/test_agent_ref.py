"""An agent item's ref id `<subject>:<what>` has one reader (`agent_rule`): AI Watch raises
by it, grouping at start and the rule-change check read it back. They were two readers, and
on a ref with nothing after the last colon one said "a change" and the other "not one"."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.alerts.item_records import agent_rule
from app.alerts.items import AlertItems, backfill_group
from app.alerts.supersede import Rules, why_superseded
from app.meta.audit import AuditLog
from app.meta.db import MetaDB

NOW = datetime(2026, 11, 6, 18, 0, tzinfo=UTC)
AGENT = "agent:cc|dana@example.com"
RULES = Rules(sources=frozenset(), watched=frozenset())
FORMS = [
    (f"{AGENT}:agent", None),  # the standing review item
    (f"{AGENT}:busy:2026-11-06T17", "agent_busy"),
    (f"{AGENT}:Tool:Write", "agent_change"),
    (f"{AGENT}:", "agent_change"),  # the form the two readers disagreed on
    (AGENT, None),  # no `what` at all
    ("agent:cc|erin@example.com:Tool:Write", None),  # another agent's ref
    (None, None),
]


@pytest.mark.parametrize(("ref_id", "rule"), FORMS)
def test_grouping_and_the_rule_change_check_read_a_ref_the_same(
    tmp_path: Path, ref_id: str | None, rule: str | None
) -> None:
    assert agent_rule(AGENT, ref_id) == rule
    assert backfill_group("ai_watch", AGENT, ref_id) == ((AGENT, rule) if rule else None)
    # An item from before grouping (no rule stored), its one change a built-in tool: the
    # rule-change check retires it exactly when its ref reads as an agent change.
    meta = MetaDB(tmp_path / "meta.sqlite")
    item = AlertItems(meta, AuditLog(meta), clock=lambda: NOW).raise_item(
        "ai_watch", AGENT, "AI agent changed: ws-alpha", ref_id=ref_id, why="new Tool Write"
    )
    assert item.rule is None
    assert (why_superseded(item, RULES) is not None) == (rule == "agent_change")


def test_a_ref_of_another_kind_of_subject_is_no_agent_ref() -> None:
    assert agent_rule("sensitive:dana", "sensitive:dana:x") is None
    assert backfill_group("ai_watch", "sensitive:dana", "sensitive:dana:x") == (
        "sensitive:dana",
        "sensitive",
    )
