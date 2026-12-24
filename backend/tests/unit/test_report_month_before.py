"""The month before (ADR-0058 decision row 4, numbers row 15): each figure is compared with
the newest stored report of the calendar month before, in the same time zone, that read
the same sources for that figure and that the author may read. No query and no recount:
the value is the stored figure, and the row keeps the id of the report it came from."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.auth.users import User
from app.meta.db import MetaDB
from app.search.report import Figures, month
from app.search.report_store import (
    COMPARE,
    ReportStore,
    canonical,
    comparison,
    figure_sources,
    month_before,
)
from app.search.report_text import COMPARED, AddedInMonth, NotCompared, render
from tests.unit.test_report_text import BASE, IDS

ADMIN = User("u-admin", "admin", "admin")
SEP = month("UTC", 2026, 9)


@pytest.fixture
def store(tmp_path: Path) -> ReportStore:
    return ReportStore(MetaDB(tmp_path / "meta.sqlite"))


def september(events: int = 9_000_000, at: int = 2, **kw: Any) -> Figures:
    """September's figures, generated on October `at`, reading `IDS` unless told otherwise."""
    f = replace(BASE, start=SEP.start, next=SEP.next,
                generated_at=datetime(2026, 10, at, 16, 5, tzinfo=UTC),
                health=replace(BASE.health, events=events))  # fmt: skip
    return replace(f, **kw)


def reading(f: Figures, sources: list[str], **kw: Any) -> Figures:
    """`f` as read from `sources` only."""
    return replace(f, sources=sources, health=replace(f.health, sources=sources),
                   detections=replace(f.detections, sources=sources),
                   alerts=replace(f.alerts, sources=sources), **kw)  # fmt: skip


def keep(store: ReportStore, f: Figures, author: str = ADMIN.user_id, **sources: list[str]) -> str:
    """Store `f` as `author`'s report; `sources` overrides what a figure read."""
    row = store.put(f, author, {}, {})
    if sources:
        read = row.figure_sources | sources
        with store.meta.connect() as con:  # a stored row read other sources for one figure
            con.execute(
                "UPDATE reports SET figure_sources = ? WHERE report_id = ?",
                (json.dumps(read), row.report_id),
            )
    return row.report_id


def said(store: ReportStore, f: Figures = BASE, author: User = ADMIN) -> dict[str, Any]:
    return month_before(store, author, f)


def test_the_compared_figures_are_the_funnels_four_and_check_fives_levels() -> None:
    assert set(COMPARE) == {*COMPARED, "by_top_level"}
    assert set(figure_sources(BASE)) == set(COMPARE)


def test_the_first_report_compares_nothing(store: ReportStore) -> None:
    out = said(store)
    assert comparison(out) == {k: NotCompared("no_report") for k in COMPARED}
    assert out["by_top_level"] == {"why": "no_report"}


def test_no_report_of_the_month_before_gives_no_comparison_yet(store: ReportStore) -> None:
    august = month("UTC", 2026, 8)
    keep(store, replace(september(), start=august.start, next=august.next))
    assert comparison(said(store)) == {k: NotCompared("no_report") for k in COMPARED}
    # A September report made in another time zone is passed over too.
    keep(store, replace(september(), timezone="Europe/Berlin"))
    assert comparison(said(store)) == {k: NotCompared("no_report") for k in COMPARED}


def test_each_figure_is_the_stored_one_and_names_its_report(store: ReportStore) -> None:
    sep = september()
    rid = keep(store, sep)
    out = said(store)
    assert comparison(out) == {
        "events": 9_000_000, "matched": sep.detections.events, "alerts": sep.alerts.opened,
        "still_open": sep.alerts.opened_open,
    }  # fmt: skip
    assert out["by_top_level"] == {"report_id": rid, "value": sep.detections.by_top_level}
    assert {k: c["report_id"] for k, c in out.items()} == dict.fromkeys(COMPARE, rid)


def test_a_figure_whose_sources_differ_is_not_compared_while_the_others_are(
    store: ReportStore,
) -> None:
    keep(store, september(), alerts=["dns"], still_open=["dns"])
    c = comparison(said(store))
    assert (c["events"], c["matched"]) == (9_000_000, BASE.detections.events)
    assert c["alerts"] == c["still_open"] == NotCompared("other_sources")


def test_matches_on_other_sources_than_septembers_are_still_compared(
    store: ReportStore,
) -> None:
    """The matched rules read only their sources (the Detections note's list): the figures
    are still counted over the report's sources, so October compares with September."""
    keep(store, september(detections=replace(BASE.detections, sources=["firewall"])))
    oct_ = replace(BASE, detections=replace(BASE.detections, sources=["dns", "proxy"]))
    assert figure_sources(oct_) == {key: IDS for key in COMPARE}
    c = comparison(said(store, oct_))
    assert c["matched"] == BASE.detections.events
    assert said(store, oct_)["by_top_level"]["value"] == BASE.detections.by_top_level


def test_a_regenerated_september_is_the_one_october_reads(store: ReportStore) -> None:
    keep(store, september(events=8_000_000, at=2))
    again = keep(store, september(events=8_500_000, at=4))
    out = said(store)
    assert comparison(out)["events"] == 8_500_000
    assert out["events"]["report_id"] == again


def test_the_admins_october_reads_the_admins_september_not_a_newer_analysts(
    store: ReportStore,
) -> None:
    admins = keep(store, september(events=9_000_000, at=2))
    analysts = reading(september(events=40_000, at=5), ["dns", "proxy"], restricted=True)
    keep(store, analysts, "u-ana")
    out = said(store)
    assert comparison(out)["events"] == 9_000_000
    assert {c["report_id"] for c in out.values()} == {admins}


def test_a_figure_reading_a_source_added_in_the_month_says_which(store: ReportStore) -> None:
    keep(store, reading(september(), [s for s in IDS if s != "mail"]))
    oct_ = replace(BASE, health=replace(BASE.health, added={"mail": "2026-10-14"}))
    out = said(store, oct_)
    assert comparison(out) == {k: AddedInMonth("mail") for k in COMPARED}
    assert out["by_top_level"] == {"added": "mail"}


def test_a_report_the_author_may_not_read_is_passed_over(store: ReportStore) -> None:
    """An Analyst whose groups read no source: the Admin's September is not theirs to read,
    so their October has none to compare with, whatever it read."""
    keep(store, september())
    dana = User("u-dana", "dana", "analyst")
    assert comparison(said(store, author=dana)) == {k: NotCompared("no_report") for k in COMPARED}


def test_a_stored_report_reads_back_as_generated(store: ReportStore) -> None:
    """The stored text keeps the figures' own order (a session's flags, the levels), so a
    report opened later says word for word what it said when it was made."""
    sep = september()
    row = store.put(sep, ADMIN.user_id, {}, {})
    assert canonical(row.parsed()) == row.figures == canonical(sep)
    assert render(row.parsed(), None) == render(sep, None)
    assert [list(s.flags) for s in row.parsed().ai.sessions] == [
        list(s.flags) for s in sep.ai.sessions
    ]
    assert IDS == row.sources_in_scope
