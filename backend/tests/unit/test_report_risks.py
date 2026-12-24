"""Top risks (ADR-0058 decision row 8, numbers rows 16 and 17): seven checks in a fixed
order, each a condition on a figure the report prints, the first five that hold; and the
one flag of a removed source. The module counts nothing and calls no model."""

import ast
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.meta.audit import AuditReader
from app.meta.db import MetaDB
from app.search import report
from app.search.report import (
    CHECKS,
    RiskFigures,
    Silence,
    SourceMonth,
    month,
    source_removed,
    top_risks,
)

OCT = month("UTC", 2026, 10)


def _source(source_id: str, **kw: object) -> SourceMonth:
    fields: dict[str, object] = {"events": 700, "silences": []} | kw
    return SourceMonth(source_id=source_id, **fields)


CALM = RiskFigures(
    overdue=0,
    overdue_by_severity={"high": 0, "medium": 0, "other": 0},
    opened_by_severity={"high": 0, "medium": 2, "other": 7},
    sources=[_source("fw"), _source("server_events", events=0, quiet_is_normal=True)],
    quiet_now=[],
    approval={
        "approved": {"services": 3, "people": 40},
        "unreviewed": {"services": 0, "people": 0},
        "not_approved": {"services": 0, "people": 0},
    },
    by_top_level={"critical": 1, "high": 4, "medium": 30, "none": 2},
    by_top_level_before={"critical": 2, "high": 3, "medium": 10},
    sensitive=0,
)
SILENT = Silence(
    datetime(2026, 10, 10, tzinfo=UTC), datetime(2026, 10, 11, 2, tzinfo=UTC), 26, True
)
APPROVAL = CALM.approval

ALONE = {
    "overdue": replace(CALM, overdue=3, overdue_by_severity={"high": 1, "medium": 0, "other": 2}),
    "unwatched": replace(CALM, sources=[_source("fw", events=718, silences=[SILENT])]),
    "not_approved": replace(
        CALM, approval=APPROVAL | {"not_approved": {"services": 2, "people": 5}}
    ),
    "high_alerts": replace(CALM, opened_by_severity={"high": 1, "medium": 0, "other": 0}),
    "more_high_matches": replace(CALM, by_top_level={"critical": 3, "high": 3}),
    "unreviewed": replace(CALM, approval=APPROVAL | {"unreviewed": {"services": 4, "people": 9}}),
    "sensitive": replace(CALM, sensitive=2),
}

CITES = {
    "overdue": {"overdue": 3, "by_severity": {"high": 1, "medium": 0, "other": 2}},
    "unwatched": {"silent": ("fw",), "sent_nothing": (), "quiet_now": ()},
    "not_approved": {"services": 2, "people": 5},
    "high_alerts": {"raised": 1},
    "more_high_matches": {"matched": 6, "before": 5},
    "unreviewed": {"services": 4, "people": 9},
    "sensitive": {"signals": 2},
}


def test_the_checks_are_seven_in_the_adrs_order() -> None:
    assert CHECKS == tuple(ALONE) == tuple(CITES)


@pytest.mark.parametrize("key", list(ALONE))
def test_each_check_alone(key: str) -> None:
    (risk,) = top_risks(ALONE[key])
    assert (risk.key, risk.cites) == (key, CITES[key])


def test_when_more_than_five_hold_the_first_five_in_order_are_kept() -> None:
    every = replace(
        CALM,
        overdue=3,
        overdue_by_severity=ALONE["overdue"].overdue_by_severity,
        sources=ALONE["unwatched"].sources,
        approval=APPROVAL
        | {
            "not_approved": {"services": 2, "people": 5},
            "unreviewed": {"services": 4, "people": 9},
        },
        opened_by_severity={"high": 1, "medium": 0, "other": 0},
        by_top_level={"critical": 3, "high": 3},
        sensitive=2,
    )
    assert [r.key for r in top_risks(every)] == list(CHECKS[:5])
    assert [r.key for r in top_risks(replace(every, overdue=0))] == list(CHECKS[1:6])


def test_none_holds() -> None:
    assert top_risks(CALM) == []


def test_alerts_with_no_severity_are_never_in_check_4() -> None:
    """The store gives a rule's or a scheduled search's alert no severity (question 15):
    never called High; it is in check 1 once it is overdue."""
    none = replace(CALM, opened_by_severity={"high": 0, "medium": 0, "other": 12})
    assert top_risks(none) == []
    overdue = replace(none, overdue=4, overdue_by_severity={"high": 0, "medium": 0, "other": 4})
    assert [r.key for r in top_risks(overdue)] == ["overdue"]


def test_check_5_needs_a_month_before_and_more_than_it() -> None:
    """High and Critical together; with no comparison, nothing is said."""
    more = ALONE["more_high_matches"]
    assert top_risks(replace(more, by_top_level_before=None)) == []
    assert top_risks(replace(more, by_top_level_before={"critical": 6})) == []
    assert [r.key for r in top_risks(replace(more, by_top_level_before={}))] == [
        "more_high_matches"
    ]


def test_check_2_names_each_way_a_source_was_not_watched() -> None:
    nothing = Silence(OCT.start, OCT.next, 744, True)
    figures = replace(
        CALM,
        sources=[
            _source("dc", events=0, silences=[nothing], sent_nothing=True),
            _source("fw", events=718, silences=[SILENT]),
            _source("lin", events=3, silences=[replace(SILENT, judged=False)], hours_with_events=3),
            _source("server_events", events=0, quiet_is_normal=True),
        ],
        quiet_now=["vpn"],
    )
    (risk,) = top_risks(figures)
    assert risk.cites == {"silent": ("fw", "lin"), "sent_nothing": ("dc",), "quiet_now": ("vpn",)}


def test_a_removed_source_is_check_2_only_for_an_admins_figures() -> None:
    """Row 3: nothing says whether a removed source was in an Analyst's view."""
    assert top_risks(replace(CALM, removed=True)) == []
    (risk,) = top_risks(replace(CALM, removed=True, admin=True))
    assert (risk.key, risk.cites["removed"]) == ("unwatched", True)
    assert "removed" not in top_risks(replace(ALONE["unwatched"], admin=True))[0].cites


def _deleted(
    meta: MetaDB, at: datetime, action: str = "source.delete", outcome: str = "success"
) -> None:
    with meta.connect() as con:
        con.execute(
            "INSERT INTO audit_log (ts, user_id, action, outcome, detail)"
            " VALUES (?, 'u-admin', ?, ?, ?)",
            (at.isoformat(), action, outcome, json.dumps({"source_id": "old_fw"})),
        )


def test_source_removed_returns_only_true_or_false(tmp_path: Path) -> None:
    meta = MetaDB(tmp_path / "meta.sqlite")
    audit = AuditReader(meta)
    september, november = month("UTC", 2026, 9), month("UTC", 2026, 11)
    _deleted(meta, datetime(2026, 9, 5, tzinfo=UTC))
    _deleted(meta, datetime(2026, 10, 12, tzinfo=UTC), "source.retention_change")
    # A refused delete removed nothing, and an action that only starts the same is another.
    _deleted(meta, datetime(2026, 10, 13, tzinfo=UTC), outcome="failure")
    _deleted(meta, datetime(2026, 10, 14, tzinfo=UTC), outcome="denied")
    _deleted(meta, datetime(2026, 10, 15, tzinfo=UTC), "source.delete_preview")
    assert source_removed(audit, OCT.start, OCT.next) is False
    _deleted(meta, datetime(2026, 10, 20, 9, 15, tzinfo=UTC))
    assert source_removed(audit, OCT.start, OCT.next) is True
    assert source_removed(audit, september.start, september.next) is True
    assert source_removed(audit, november.start, november.next) is False
    (tmp_path / "edge").mkdir()
    edge = MetaDB(tmp_path / "edge" / "meta.sqlite")
    _deleted(edge, november.start)  # 00:00:00 on November 1 is November's, not October's
    assert source_removed(AuditReader(edge), OCT.start, OCT.next) is False
    assert source_removed(AuditReader(edge), november.start, november.next) is True
    _deleted(edge, OCT.end)  # the last microsecond of October is October's
    assert source_removed(AuditReader(edge), OCT.start, OCT.next) is True


def test_the_module_holds_no_sql_and_calls_no_model() -> None:
    """Every figure comes from a page's own rule (decision row 6): no query text and no
    model here (row 18)."""
    tree = ast.parse(Path(report.__file__).read_text())
    imports = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    imports += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [m for m in imports if m.startswith("app.llm")]
    words = ("SELECT ", "INSERT INTO", "DELETE FROM", "UPDATE ", " WHERE ", " JOIN ")
    texts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)]
    assert not [t for t in texts if isinstance(t, str) and any(w in t for w in words)]
