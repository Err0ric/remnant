"""The Monthly report's sentences (ADR-0058 decision row 9; the Sentences, No data, and A
source was blind columns of the sections table; question 15; T103): every sentence comes
from one versioned file, with plain slots for numbers, days, and ids from lists an
administrator controls. Rendered here from fixture figures, word for word where the ADR
gives the words."""

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml
from pydantic import ValidationError

from app.ai import activity, usage
from app.ai.activity import shows_ai_use
from app.core.config import load_config
from app.core.errors import ConfigError
from app.engine.ai_hosts import macro_sql
from app.ingest.records import DecodedLine
from app.main import create_app
from app.search.report import (
    AiFigures,
    AlertFigures,
    DetectionFigures,
    Figures,
    RiskFigures,
    Session,
    Silence,
    SourceFigures,
    SourceMonth,
    month,
    top_risks,
)
from app.search.report_text import (
    FILES,
    SLOT,
    AddedInMonth,
    Listed,
    NotCompared,
    Text,
    check,
    fill,
    load,
    render,
    wording,
)
from app.templates.loader import load_dir
from app.templates.registry import STARTER_DIR
from app.templates.runtime import TemplateNormalizer
from app.templates.tables import load_tables
from app.templates.validator import ClassBy, Template

OCT = month("UTC", 2026, 10)
NOW = datetime(2026, 11, 2, 16, 5, tzinfo=UTC)
FILE = FILES / "monthly.v1.yaml"
IDS = ["ad", "backup", "dhcp", "dns", "edr", "firewall", "m365", "mail", "print", "proxy",
       "sshd", "vpn", "web", "wifi"]  # fmt: skip
RULE = "Many failed sign-ins from one address"
OUTLIER = (
    "Volume outlier: the last active day has over 3 times the person's usual daily events "
    "for that service, at least 20. A row can get this flag only if that person used that "
    "service on at least 7 days in the 30 days before, and those days are still stored."
)


def at(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 10, day, hour, tzinfo=UTC)


def gap(start: datetime, end: datetime, judged: bool = True) -> Silence:
    return Silence(start, end, int((end - start).total_seconds()) // 3600, judged)


def src(source_id: str, events: int = 800_000, *silences: Silence, **kw: Any) -> SourceMonth:
    return SourceMonth(source_id, events, list(silences), **kw)


FIREWALL = gap(at(9, 14), at(10, 16))  # 26 hours on October 9 and 10
MONTHS = [src(s) for s in IDS if s != "firewall"] + [src("firewall", 312_400, FIREWALL)]
MONTHS.sort(key=lambda m: m.source_id)

DETECTIONS = DetectionFigures(
    events=1284, matches=1500, rules=18,
    by_top_level={"critical": 12, "high": 50, "medium": 900, "low": 300, "informational": 22,
                  "none": 0},
    busiest=[(RULE, 410), ("New service installed", 200)], undated=0, capped=[],
    kept_per_run=1000, rules_on=240, sources=IDS,
)  # fmt: skip
ALERTS = AlertFigures(
    opened=37, opened_by_kind={"rule": 21, "schedule": 2, "ai_watch": 5, "gap": 9},
    opened_by_severity={"high": 2, "medium": 10, "other": 25}, opened_open=4, closed=20,
    closed_by_person=6, median_s=4 * 3600 + 50 * 60, closed_not_timed=14, open=9,
    open_by_severity={"high": 2, "medium": 2, "other": 5}, overdue=5,
    overdue_by_severity={"high": 2, "medium": 0, "other": 3},
    overdue_days={"critical": 1, "high": 3, "medium": 7, "low": 30}, sources=IDS,
)  # fmt: skip
SESSION = Session("example_chat", "Example Chat", "hourly",
                  {"not_approved": 4, "first_seen": 2, "after_hours": 1}, 7, "2026-10-03")  # fmt: skip
AI = AiFigures(
    people=86, devices=91, services=[],
    approval={"approved": {"services": 9, "people": 80, "devices": 4},
              "unreviewed": {"services": 2, "people": 11, "devices": 0},
              "not_approved": {"services": 1, "people": 3, "devices": 0}},
    days=[], sensitive=14, sessions=[SESSION], cut=False, total_rows=4200, newest=5000,
    panels_cut=False, first_seen_from=date(2026, 9, 25), to_review=4, not_approved=2,
    sources=["dns", "proxy"],
)  # fmt: skip
HEALTH = SourceFigures(
    months=MONTHS, events=10_712_400, added={}, total=14, healthy=13, idle=0, quiet=[],
    as_of=NOW, removed=None, sources=IDS,
)  # fmt: skip


def risky(f: Figures, before: dict[str, int] | None = None, admin: bool = False) -> Figures:
    """The figures with their top risks, as `monthly` computes them."""
    risks = top_risks(
        RiskFigures(
            overdue=f.alerts.overdue,
            overdue_by_severity=f.alerts.overdue_by_severity,
            opened_by_severity=f.alerts.opened_by_severity,
            sources=f.health.months,
            quiet_now=f.health.quiet,
            approval=f.ai.approval,
            by_top_level=f.detections.by_top_level,
            by_top_level_before=before,
            sensitive=f.ai.sensitive,
            admin=admin,
            removed=bool(f.health.removed),
        )
    )
    return replace(f, risks=risks)


BASE = risky(
    Figures(OCT.start, OCT.next, "UTC", NOW, IDS, False, DETECTIONS, ALERTS, AI, HEALTH, [])
)


def det(**kw: Any) -> Figures:
    return risky(replace(BASE, detections=replace(DETECTIONS, **kw)))


def alerts(**kw: Any) -> Figures:
    return risky(replace(BASE, alerts=replace(ALERTS, **kw)))


def ai(**kw: Any) -> Figures:
    return risky(replace(BASE, ai=replace(AI, **kw)))


def health(**kw: Any) -> Figures:
    return risky(replace(BASE, health=replace(HEALTH, **kw)))


def sources(*months: SourceMonth, **kw: Any) -> Figures:
    return health(months=sorted(months, key=lambda m: m.source_id), **kw)


def said(text: Text, key: str) -> list[str]:
    """A section's sentences and notes."""
    (section,) = [s for s in text.sections if s.key == key]
    return [*section.sentences, *section.notes]


def everything(text: Text) -> list[str]:
    out = [*text.header]
    for s in text.sections:
        out += [s.title, *s.sentences, *s.notes, s.counted, *s.changes.values()]
    return out


# --- every sentence of the ADR's sections table, word for word ------------------------------

ADR: list[tuple[str, Callable[[], Figures], str]] = [
    # From events to open alerts
    ("funnel", lambda: BASE, "In October the system stored 10,712,400 events from 14 sources."),
    ("funnel", lambda: BASE, "Detection rules matched 1,284 of them."),
    (
        "funnel",
        lambda: BASE,
        "37 alerts were raised: 21 Rule matched, 9 Source stopped sending, 5 AI Watch, "
        "2 Saved search flagged.",
    ),
    ("funnel", lambda: BASE, "4 of them are still open as of November 2."),
    ("funnel", lambda: BASE, "20 alerts were closed as of November 2."),
    (
        "funnel",
        lambda: BASE,
        "People closed 6 of them, half within 5 hours; the other 14 ended on their own or "
        "have no close time.",
    ),
    ("funnel", lambda: alerts(opened=0, opened_open=0), "No alerts were raised in October."),
    ("funnel", lambda: det(events=0), "No detection rule matched an event in October."),
    (
        "funnel",
        lambda: alerts(closed_by_person=0, median_s=None, closed_not_timed=20),
        "No alert was closed by a person in October.",
    ),
    (
        "funnel",
        lambda: BASE,
        "The firewall source was silent during October (see Top risks), so these numbers may "
        "be low.",
    ),
    ("funnel", lambda: det(capped=[RULE]), "Detection rules matched at least 1,284 of them."),
    ("funnel", lambda: det(capped=[RULE]), "One rule run kept only its first 1,000 matches."),
    # Detections by severity
    (
        "detections",
        lambda: BASE,
        "62 of the 1,284 matched events were matched by a rule marked High or Critical.",
    ),
    ("detections", lambda: BASE, "18 detection rules matched at least once."),
    ("detections", lambda: BASE, f"The busiest was '{RULE}' with 410."),
    ("detections", lambda: BASE, "240 detection rules are switched on as of November 2."),
    ("detections", lambda: det(events=0), "No detection rule matched an event in October."),
    (
        "detections",
        lambda: det(events=0, rules_on=0),
        "No detection rule is switched on as of November 2.",
    ),
    (
        "detections",
        lambda: BASE,
        "The firewall source was silent during October (see Top risks), so these numbers may "
        "be low.",
    ),
    ("detections", lambda: det(undated=3), "3 matches had no event time and are not counted."),
    ("detections", lambda: det(capped=[RULE]), "One rule run kept only its first 1,000 matches."),
    # AI usage
    ("ai", lambda: BASE, "86 people used 12 AI services in October."),
    (
        "ai",
        lambda: BASE,
        "As of November 2, 9 of those services are Approved, 2 are Unreviewed, and 1 is "
        "marked Not approved; 3 people used it.",
    ),
    (
        "ai",
        lambda: BASE,
        "The highest-scoring session scored 7 of 12: a service that is Not approved (4), first "
        "seen in October (2), used outside working hours (1).",
    ),
    ("ai", lambda: BASE, "Claude Code telemetry reported 14 sensitive-data signals."),
    (
        "ai",
        lambda: ai(
            people=0,
            devices=0,
            sessions=[],
            approval={
                s: {"services": 0, "people": 0, "devices": 0}
                for s in ("approved", "unreviewed", "not_approved")
            },
        ),
        "No AI use was seen in October.",
    ),
    ("ai", lambda: ai(sources=[]), "Needs a source that shows AI use."),
    ("ai", lambda: ai(sessions=[]), "No session was flagged in October."),
    ("ai", lambda: BASE, OUTLIER),
    ("ai", lambda: BASE, "First seen is judged against a record that began on September 25."),
    (
        "ai",
        lambda: ai(cut=True, total_rows=6204),
        "The highest-scoring sessions are from the newest 5,000 of 6,204 rows.",
    ),
    (
        "ai",
        lambda: ai(panels_cut=True),
        "Too much to read at once, so counts are partial.",
    ),
    (
        "ai",
        lambda: sources(
            src("dns", 0, gap(OCT.start, OCT.next), sent_nothing=True),
            *[m for m in MONTHS if m.source_id != "dns"],
        ),
        "The dns source was silent during October (see Top risks), so these numbers may be low.",
    ),
    # Top risks
    (
        "risks",
        lambda: BASE,
        "5 alerts have been open longer than allowed: 2 marked High (over 3 days) and 3 with no "
        "severity (over 30 days).",
    ),
    (
        "risks",
        lambda: BASE,
        "1 AI service marked Not approved as of November 2 was used by 3 people.",
    ),
    ("risks", lambda: BASE, "The firewall source sent nothing for 26 hours on October 9 and 10."),
    (
        "risks",
        lambda: risky(
            replace(
                BASE,
                alerts=replace(ALERTS, overdue=0, opened_by_severity={"high": 0}),
                health=replace(HEALTH, months=[src(s) for s in IDS]),
                ai=replace(AI, sensitive=0, approval={"approved": {"services": 3, "people": 9}}),
            )
        ),
        "None of the checks on this list found anything in October.",
    ),
    # Sources
    (
        "sources",
        lambda: BASE,
        "During October, 13 of 14 sources sent data all month; 1 was silent (see Top risks).",
    ),
    ("sources", lambda: BASE, "As of November 2, 13 of 14 sources are sending normally."),
    (
        "risks",
        lambda: sources(
            src(
                "proxy",
                9000,
                gap(at(12, 8), at(16, 2)),
                gap(at(19), at(22, 18)),
                gap(at(25), at(28, 18)),
            ),
        ),
        "The proxy source sent nothing 3 times, 270 hours in all; the longest was 90 hours from "
        "October 12.",
    ),
    (
        "sources",
        lambda: sources(src("mail", 4000, added_in_month=True), added={"mail": "2026-10-14"}),
        "The mail source was added on October 14, so its numbers are not compared with September.",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 500, gap(OCT.start, at(20, 9)))),
        "The firewall source sent nothing from the start of October until October 20.",
    ),
    (
        "risks",
        lambda: sources(src("DNS", 0, gap(OCT.start, OCT.next), sent_nothing=True)),
        "The DNS source sent nothing in October.",
    ),
    (
        "sources",
        lambda: health(removed=True),
        "At least one source was removed during October and is not counted. The audit log has "
        "the details.",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 40, gap(at(2), at(30), judged=False), hours_with_events=3)),
        "The firewall source sent events in only 3 hours of October.",
    ),
    (
        "sources",
        lambda: sources(src("hooks", 0, quiet_is_normal=True)),
        "During October, 0 of 1 source sent data all month; 1 is not judged for gaps, as quiet "
        "is normal for it (hooks).",
    ),
    # Marked Quiet is normal for up to 3 days (D260): judged only on longer silences.
    (
        "sources",
        lambda: sources(src("otel", 40, quiet_ok_days=3)),
        "During October, 0 of 1 source sent data all month; 1 had no silence longer than the "
        "quiet that is normal for it (otel, up to 3 days).",
    ),
    # Many of each group, with the joined lists (review round 2 of PR 915).
    (
        "sources",
        lambda: sources(
            src("fw"),
            src("hooks", 0, quiet_is_normal=True),
            src("mcp", 0, quiet_is_normal=True),
            src("mail", 4000, added_in_month=True),
            src("vpn", 4000, added_in_month=True),
            src("otel", 40, quiet_ok_days=3),
            src("web", 40, quiet_ok_days=1),
            added={"mail": "2026-10-14", "vpn": "2026-10-20"},
        ),
        "During October, 1 of 7 sources sent data all month; 2 are not judged for gaps, as "
        "quiet is normal for them (hooks and mcp); 2 were added during October; 2 had no "
        "silence longer than the quiet that is normal for them (otel, up to 3 days and web, "
        "up to 1 day).",
    ),
    # Added during the month: not "all month" (review of PR 915).
    (
        "sources",
        lambda: sources(
            src("fw"), src("mail", 4000, added_in_month=True), added={"mail": "2026-10-14"}
        ),
        "During October, 1 of 2 sources sent data all month; 1 was added during October.",
    ),
]


@pytest.mark.parametrize(("key", "figures", "sentence"), ADR)
def test_the_adrs_sentences_word_for_word(
    key: str, figures: Callable[[], Figures], sentence: str
) -> None:
    assert sentence in said(render(figures(), None, 1), key)


def test_a_restricted_report_and_a_removed_source_say_so_in_the_header() -> None:
    assert render(BASE, None, 1).header == []
    f = replace(risky(replace(BASE, health=replace(HEALTH, removed=True)), admin=True),
                restricted=True)  # fmt: skip
    assert render(f, None, 1).header == [
        "Built from the sources its author may read.",
        "At least one source was removed during October and is not counted. The audit log "
        "has the details.",
    ]
    risks = said(render(f, None, 1), "risks")
    assert risks[1] == (
        "The firewall source sent nothing for 26 hours on October 9 and 10; at least one "
        "source was removed during October."
    )


# --- every template with 0, 1, and many ------------------------------------------------------

FORMS: list[tuple[str, Callable[[], Figures], str]] = [
    (
        "funnel",
        lambda: risky(replace(BASE, sources=["fw"], health=replace(HEALTH, events=1))),
        "In October the system stored 1 event from 1 source.",
    ),
    ("funnel", lambda: health(events=0), "In October the system stored no events."),
    (
        "funnel",
        lambda: alerts(opened=1, opened_by_kind={"rule": 0, "ai_watch": 1}, opened_open=1),
        "1 alert was raised: 1 AI Watch.",
    ),
    (
        "funnel",
        lambda: alerts(opened=1, opened_by_kind={"ai_watch": 1}, opened_open=1),
        "1 of them is still open as of November 2.",
    ),
    ("funnel", lambda: alerts(opened_open=0), "None of them is still open as of November 2."),
    (
        "funnel",
        lambda: alerts(closed=1, closed_by_person=1, closed_not_timed=0, median_s=2400),
        "1 alert was closed as of November 2.",
    ),
    (
        "funnel",
        lambda: alerts(closed=1, closed_by_person=1, closed_not_timed=0, median_s=2400),
        "A person closed 1 of them, within 40 minutes.",
    ),
    (
        "funnel",
        lambda: alerts(closed=7, closed_by_person=6, closed_not_timed=1, median_s=3 * 86400),
        "People closed 6 of them, half within 3 days; the other 1 ended on its own or has no "
        "close time.",
    ),
    (
        "funnel",
        lambda: alerts(closed=0, closed_by_person=0, closed_not_timed=0, median_s=None),
        "No alert was closed in October, as of November 2.",
    ),
    (
        "funnel",
        lambda: BASE,
        "9 alerts are open as of November 2, 5 of them overdue: 4 raised in October and 5 "
        "raised outside it.",
    ),
    (
        "funnel",
        lambda: alerts(open=4, overdue=0, overdue_by_severity={}),
        "4 alerts are open as of November 2, none overdue.",
    ),
    (
        "funnel",
        lambda: alerts(open=1, opened_open=1, overdue=0, overdue_by_severity={}),
        "1 alert is open as of November 2, none overdue.",
    ),
    (
        "funnel",
        lambda: alerts(open=2, opened_open=1, overdue=0, overdue_by_severity={}),
        "2 alerts are open as of November 2, none overdue: 1 raised in October and 1 raised "
        "outside it.",
    ),
    (
        "funnel",
        lambda: alerts(open=1, opened_open=0, overdue=1, overdue_by_severity={"high": 1}),
        "1 alert raised outside October is open as of November 2, 1 of them overdue.",
    ),
    (
        "funnel",
        lambda: alerts(opened_open=0),
        "9 alerts raised outside October are open as of November 2, 5 of them overdue.",
    ),
    (
        "funnel",
        lambda: alerts(open=0, opened_open=0, overdue=0, overdue_by_severity={}),
        "No alert is open as of November 2.",
    ),
    (
        "detections",
        lambda: det(events=1, rules=1, by_top_level={"high": 1}),
        "1 of the 1 matched event was matched by a rule marked High or Critical.",
    ),
    (
        "detections",
        lambda: det(by_top_level={"medium": 1284}),
        "None of the 1,284 matched events was matched by a rule marked High or Critical.",
    ),
    ("detections", lambda: det(rules=1), "1 detection rule matched at least once."),
    ("detections", lambda: det(rules_on=1), "1 detection rule is switched on as of November 2."),
    ("detections", lambda: det(undated=1), "1 match had no event time and is not counted."),
    (
        "detections",
        lambda: det(capped=[RULE, "New service installed"]),
        "Runs of 2 rules kept only their first 1,000 matches.",
    ),
    (
        "ai",
        lambda: ai(people=1, approval={"approved": {"services": 1, "people": 1}}),
        "1 person used 1 AI service in October.",
    ),
    (
        "ai",
        lambda: ai(people=1, approval={"approved": {"services": 1, "people": 1}}),
        "As of November 2, that service is Approved.",
    ),
    (
        "ai",
        lambda: ai(
            approval={
                "unreviewed": {"services": 1, "people": 4},
                "not_approved": {"services": 2, "people": 1},
            }
        ),
        "As of November 2, 1 of those services is Unreviewed and 2 are marked Not approved; "
        "1 person used them.",
    ),
    ("ai", lambda: ai(sensitive=1), "Claude Code telemetry reported 1 sensitive-data signal."),
    (
        "ai",
        lambda: BASE,
        "As of November 2, the AI inventory has 4 items to review and 2 items marked Not approved.",
    ),
    (
        "ai",
        lambda: ai(to_review=1, not_approved=0),
        "As of November 2, the AI inventory has 1 item to review and no items marked Not approved.",
    ),
    (
        "ai",
        lambda: ai(sessions=[replace(SESSION, flags={"new_mcp": 3, "volume_outlier": 2}, score=5)]),
        "The highest-scoring session scored 5 of 12: an MCP server first used in October (3), "
        "a Volume outlier (2).",
    ),
    (
        "risks",
        lambda: alerts(overdue=1, overdue_by_severity={"high": 0, "medium": 1, "other": 0}),
        "1 alert has been open longer than allowed: 1 marked Medium (over 7 days).",
    ),
    (
        "risks",
        lambda: alerts(
            overdue=6,
            overdue_by_severity={"high": 1, "medium": 2, "other": 3},
            overdue_days={"critical": 1, "high": 1, "medium": 7, "low": 30},
        ),
        "6 alerts have been open longer than allowed: 1 marked High (over 1 day), 2 marked "
        "Medium (over 7 days), and 3 with no severity (over 30 days).",
    ),
    (
        "risks",
        lambda: ai(approval=AI.approval | {"not_approved": {"services": 2, "people": 1}}),
        "2 AI services marked Not approved as of November 2 were used by 1 person.",
    ),
    ("risks", lambda: BASE, "2 alerts marked High were raised in October."),
    (
        "risks",
        lambda: alerts(opened_by_severity={"high": 1, "medium": 0, "other": 36}),
        "1 alert marked High was raised in October.",
    ),
    (
        "risks",
        lambda: BASE,
        "2 AI services that are Unreviewed as of November 2 were used by 11 people.",
    ),
    (
        "risks",
        lambda: ai(approval=AI.approval | {"unreviewed": {"services": 1, "people": 1}}),
        "1 AI service that is Unreviewed as of November 2 was used by 1 person.",
    ),
    (
        "risks",
        lambda: risky(
            replace(BASE, alerts=replace(ALERTS, overdue=0)), before={"critical": 8, "high": 40}
        ),
        "62 events were matched by a rule marked High or Critical in October, up 29% from 48 in "
        "September.",
    ),
    (
        "risks",
        lambda: risky(
            replace(
                BASE,
                alerts=replace(ALERTS, overdue=0),
                detections=replace(DETECTIONS, by_top_level={"high": 1}),
            ),
            before={},
        ),
        "1 event was matched by a rule marked High or Critical in October, up from none the "
        "month before.",
    ),
    (
        "risks",
        lambda: health(quiet=["mail"]),
        "The firewall source sent nothing for 26 hours on October 9 and 10; the mail source "
        "is quiet as of November 2.",
    ),
    (
        "risks",
        lambda: health(quiet=["mail", "vpn"], months=[src(s) for s in IDS]),
        "The mail and vpn sources are quiet as of November 2.",
    ),
    (
        "risks",
        lambda: risky(
            replace(
                BASE,
                alerts=replace(ALERTS, overdue=0, opened_by_severity={}),
                health=replace(HEALTH, months=[src(s) for s in IDS]),
            )
        ),
        "Claude Code telemetry reported 14 sensitive-data signals.",
    ),
    (
        "sources",
        lambda: health(total=1, healthy=1, months=[src("fw")]),
        "As of November 2, 1 of 1 source is sending normally.",
    ),
    (
        "sources",
        lambda: health(total=1, healthy=1, months=[src("fw")]),
        "During October, 1 of 1 source sent data all month.",
    ),
    (
        "sources",
        lambda: sources(
            src("fw"),
            src("hooks", 0, quiet_is_normal=True),
            src("otel", 0, gap(OCT.start, OCT.next), sent_nothing=True),
            src("vpn", 0, gap(OCT.start, OCT.next), sent_nothing=True),
        ),
        "During October, 1 of 4 sources sent data all month; 2 were silent (see Top risks); "
        "1 is not judged for gaps, as quiet is normal for it (hooks).",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 9000, gap(at(9, 3), at(9, 4)))),
        "The firewall source sent nothing for 1 hour on October 9.",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 9000, gap(at(9, 3), at(11, 5)))),
        "The firewall source sent nothing for 50 hours from October 9 to 11.",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 9000, gap(at(28, 6), OCT.next))),
        "The firewall source sent nothing from October 28 until the end of October.",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 9000, gap(OCT.start, at(1, 2)), gap(at(5), at(5, 3)))),
        "The firewall source sent nothing 2 times, 5 hours in all; the longest was 3 hours from "
        "October 5.",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 9000, gap(OCT.start, at(1, 5)), gap(at(5), at(5, 3)))),
        "The firewall source sent nothing 2 times, 8 hours in all; the longest was 5 hours from "
        "the start of October.",
    ),
    (
        "risks",
        lambda: sources(src("firewall", 2, gap(at(2), at(30), judged=False), hours_with_events=1)),
        "The firewall source sent events in only 1 hour of October.",
    ),
]


@pytest.mark.parametrize(("key", "figures", "sentence"), FORMS)
def test_every_template_with_zero_one_and_many(
    key: str, figures: Callable[[], Figures], sentence: str
) -> None:
    assert sentence in said(render(figures(), None, 1), key)


def test_no_signal_says_nothing_rather_than_none() -> None:
    assert not [s for s in said(render(ai(sensitive=0), None, 1), "ai") if "signal" in s]


def test_no_alert_raised_in_the_month_says_the_open_ones_were_raised_outside_it() -> None:
    # owner, 2026-12-08 (f): after "No alerts were raised", the open ones are not "of them".
    f = alerts(opened=0, opened_by_kind={}, opened_by_severity={}, opened_open=0, open=6,
               overdue=0, overdue_by_severity={})  # fmt: skip
    funnel = said(render(f, None, 1), "funnel")
    first = funnel.index("No alerts were raised in October.")
    assert (
        funnel.index("6 alerts raised outside October are open as of November 2, none overdue.")
        > first
    )
    assert not [s for s in funnel if "of them are still open" in s]


SILENT = [
    src("dns", 0, gap(OCT.start, OCT.next), sent_nothing=True),
    src("firewall", 312_400, FIREWALL),
    src("proxy", 9000, gap(at(12, 8), at(16, 2)), gap(at(19), at(22, 18))),
]


def test_silent_sources_are_one_risk_sentence_naming_them_all() -> None:
    # owner, 2026-12-08 (d): check 2 is one sentence, so row 8's five sentences hold.
    clean = [src(s) for s in IDS if s not in ("dns", "firewall", "proxy")]
    f = risky(replace(BASE, health=replace(HEALTH, months=sorted(clean + SILENT,
                                                                 key=lambda m: m.source_id),
                                           quiet=["mail"], removed=True)), admin=True)  # fmt: skip
    risks = said(render(f, None, 1), "risks")
    assert risks[1] == (
        "3 sources went silent in October: 1 sent nothing all of October (dns) and 2 sent "
        "nothing for part of October, the longest silence 90 hours (firewall, proxy); the mail "
        "source is quiet as of November 2; at least one source was removed during October."
    )
    two = risky(replace(BASE, health=replace(HEALTH, months=SILENT[1:])))
    assert said(render(two, None, 1), "risks")[1] == (
        "2 sources sent nothing for part of October, the longest silence 90 hours: firewall, proxy."
    )
    removed = risky(replace(BASE, health=replace(HEALTH, months=clean, removed=True)), admin=True)
    assert said(render(removed, None, 1), "risks")[1] == (
        "At least one source was removed during October."
    )
    # Each silence is said once, here (owner, 2026-12-09): Sources counts them and points
    # here, and the numbers they feed name the sources only.
    lines = said(render(f, None, 1), "sources")
    assert lines[0] == (
        "During October, 11 of 14 sources sent data all month; 3 were silent (see Top risks)."
    )
    text = render(f, None, 1)
    others = [s for sec in text.sections if sec.key != "risks" for s in sec.sentences + sec.notes]
    assert not [s for s in others if "sent nothing" in s or "sent events in only" in s]
    assert said(text, "funnel")[-1] == (
        "The dns, firewall, and proxy sources were silent during October (see Top risks), so "
        "these numbers may be low."
    )


GROUPS = [
    # One group: every source sent nothing all month.
    (
        [src(s, 0, gap(OCT.start, OCT.next), sent_nothing=True) for s in ("dhcp", "dns")],
        "2 sources sent nothing all of October: dhcp, dns.",
    ),
    # One group: the same silence, said with its day.
    (
        [src(s, 500, gap(OCT.start, at(22))) for s in ("dns", "proxy", "web")],
        "3 sources sent nothing until October 22: dns, proxy, web.",
    ),
    (
        [src(s, 500, gap(at(28, 6), OCT.next)) for s in ("dns", "proxy")],
        "2 sources sent nothing from October 28 until the end of October: dns, proxy.",
    ),
    (
        [src(s, 500, FIREWALL) for s in ("firewall", "proxy")],
        "2 sources sent nothing for 26 hours on October 9 and 10: firewall, proxy.",
    ),
    # Two groups, as the demo's November reads (designer, PR 913).
    (
        [src(s, 0, gap(OCT.start, OCT.next), sent_nothing=True) for s in ("a", "b", "c", "d")]
        + [src(s, 500, gap(OCT.start, at(22))) for s in ("e", "f", "g", "h", "i")],
        "9 sources went silent in October: 4 sent nothing all of October (a, b, c, d) and 5 "
        "sent nothing until October 22 (e, f, g, h, i).",
    ),
]


GROUPS += [
    # A silence that could not be judged keeps the plain fact (review of PR 913).
    (
        [src("firewall", 40, gap(at(2), at(30), judged=False), hours_with_events=3),
         src("proxy", 9000, gap(at(12, 8), at(16, 2)), gap(at(19), at(22, 18)))],
        "2 sources went silent in October: 1 sent nothing for part of October, the longest "
        "silence 90 hours (proxy) and 1 sent events in only some hours of October (firewall).",
    ),
    (
        [src(s, 40, gap(at(2), at(30), judged=False), hours_with_events=3)
         for s in ("firewall", "vpn")],
        "2 sources sent events in only some hours of October: firewall, vpn.",
    ),
]  # fmt: skip


@pytest.mark.parametrize(("months", "sentence"), GROUPS)
def test_silent_sources_are_grouped_by_what_happened(
    months: list[SourceMonth], sentence: str
) -> None:
    f = risky(replace(BASE, health=replace(HEALTH, months=months)))
    assert said(render(f, None, 1), "risks")[1] == sentence


def test_every_top_risk_is_one_sentence() -> None:
    f = risky(replace(BASE, health=replace(HEALTH, months=SILENT, quiet=["mail", "vpn"],
                                           removed=True)),
              before={"critical": 1}, admin=True)  # fmt: skip
    risks = said(render(f, None, 1), "risks")
    assert len(risks) == 5
    for r in risks:
        assert r.endswith(".") and ". " not in r, r


def test_the_ai_note_names_only_the_sources_that_can_show_ai_use() -> None:
    # AiFigures.sources is `shows_ai_use`'s answer: the note under AI usage follows it.
    notes = said(render(ai(sources=["dns", "proxy"]), None, 1), "ai")
    assert not [s for s in notes if s.startswith("The firewall source")]
    notes = said(render(ai(sources=["firewall"]), None, 1), "ai")
    assert (
        "The firewall source was silent during October (see Top risks), so these numbers may "
        "be low."
    ) in notes


TABLES, _ = load_tables(STARTER_DIR / "maps")
STARTER, _ = load_dir(STARTER_DIR, TABLES)
LOGS = Path(__file__).resolve().parents[1] / "fixtures" / "logs"


def _shows(t: Template | None) -> bool:
    return shows_ai_use({"s": t}, ["s"]) == ["s"]


def _like_cef(class_uid: int, host: bool, by: dict[str, int] | None = None) -> Template:
    """A custom template made from cef_generic: a feed of its own class, mapping the host
    or not."""
    cef = STARTER["cef_generic"]
    fields = {k: v for k, v in cef.mapping.fields.items()
              if host or k != "dst_endpoint_hostname"}  # fmt: skip
    class_by = ClassBy(field="act", values=by) if by else None
    mapping = cef.mapping.model_copy(
        update={"class_uid": class_uid, "fields": fields, "class_by": class_by}
    )
    return cef.model_copy(update={"id": "my_feed", "mapping": mapping})


def test_sources_that_can_show_ai_use_come_from_the_template() -> None:
    # A template maps a host field AI usage reads, or it is one of the AI templates; a
    # sign-in template with no host field never counts (owner, 2026-12-08; review of 913).
    assert _shows(STARTER["cef_generic"])  # dhost to dst_endpoint_hostname
    assert _shows(_like_cef(4002, host=True))  # a custom template, by what it maps
    assert not _shows(_like_cef(3002, host=False))  # a sign-in feed with no host field
    assert _shows(_like_cef(0, host=False))  # a generic feed: any key may name a host
    # A keyed feed of any class but sign-ins leaves its keys in `unmapped`, where AI usage
    # reads a host (`_NAMES_HOST`), so it counts with no host mapped (review round 2).
    assert _shows(_like_cef(4002, host=False))
    assert _shows(_like_cef(3002, host=False, by={"web": 4002}))  # class_by: one is not 3xxx
    assert not _shows(_like_cef(3002, host=False, by={"vpn": 3001}))  # every class a sign-in
    assert not _shows(STARTER["linux_sshd"]) and not _shows(None)
    for t in ("dns_bind", "paloalto_threat", "claude_hooks", "claude_code_otel", "mcp_inventory",
              "browser_ai", "m365_management_activity", "paloalto_traffic"):  # fmt: skip
        assert _shows(STARTER[t]), t
    templates = {"a": STARTER["cef_generic"], "b": STARTER["linux_sshd"], "c": None}
    assert shows_ai_use(templates, ["c", "b", "a", "gone"]) == ["a"]


def _counted_templates() -> set[str]:
    """The starter templates whose sample rows AI usage can count: each sample.log through
    its template, then AI usage's own host rule (`usage._NAMES_HOST`) in DuckDB."""
    con = duckdb.connect()
    for stmt in macro_sql().split(";\n"):
        con.execute(stmt)
    con.execute("CREATE TABLE events (template_id VARCHAR, class_uid INTEGER,"
                " dst_endpoint_hostname VARCHAR, message VARCHAR, unmapped VARCHAR)")  # fmt: skip
    for tid, t in STARTER.items():
        norm = TemplateNormalizer(t, "s", clock=lambda: NOW, tables=TABLES)
        path = LOGS / tid / "sample.log"
        for text in path.read_text("utf-8").splitlines() if path.is_file() else []:
            row = norm.normalize(DecodedLine(text, False, False, connector=True))
            con.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                        [tid, row.get("class_uid"), row.get("dst_endpoint_hostname"),
                         row.get("message"), row.get("unmapped")])  # fmt: skip
    got = con.execute(f"SELECT DISTINCT template_id FROM events WHERE {usage._NAMES_HOST}")
    return {r[0] for r in got.fetchall()}


def test_every_template_whose_rows_ai_usage_counts_shows_ai_use() -> None:
    counted = _counted_templates()
    assert "dns_bind" in counted and "paloalto_threat" in counted
    assert "linux_sshd" not in counted
    missing = sorted(t for t in counted if not _shows(STARTER[t]))
    assert missing == []


def _ai_row_templates() -> set[str]:
    """The templates AI usage reads AI rows from by name: every `template_id = '<id>'` in
    the SQL its two modules hold (Copilot's conversations, Claude Code telemetry, the MCP
    inventory, hooks, the browser extension)."""
    named = re.compile(r"template_id = '([a-z0-9_]+)'")
    out: set[str] = set()
    for module in (usage, activity):
        for value in vars(module).values():
            if isinstance(value, str):
                out |= set(named.findall(value))
    return out


def test_every_template_ai_usage_reads_by_name_shows_ai_use() -> None:
    read = _ai_row_templates()
    assert {"m365_management_activity", "claude_hooks", "claude_code_otel"} <= read
    assert sorted(t for t in read if not _shows(STARTER[t])) == []


def test_no_line_for_a_report_with_no_source() -> None:
    # A report needs a source (report_store refuses one with none), so the zero form is gone.
    assert wording(1).sources.sending.none is None
    assert "No sources are set up." not in FILE.read_text(encoding="utf-8")


def test_top_risks_are_at_most_five_in_check_order() -> None:
    text = render(BASE, None, 1)
    risks = said(text, "risks")
    assert [r.key for r in BASE.risks] == [
        "overdue", "unwatched", "not_approved", "high_alerts", "unreviewed",
    ]  # fmt: skip
    assert len(risks) == 5
    assert risks[3] == "2 alerts marked High were raised in October."


# --- the month before ------------------------------------------------------------------------

CHANGES = [
    (37, 52, "down 29% from 52 in September"),
    (1284, 1146, "up 12% from 1,146 in September"),
    (25, 20, "up 25% from 20 in September"),
    (1150, 1146, "up less than 1% from 1,146 in September"),
    (25, 19, "up from 19 in September to 25 in October"),
    (7, 3, "up from 3 in September to 7 in October"),
    (3, 7, "down from 7 in September to 3 in October"),
    (5, 0, "up from none the month before"),
    (20, 20, "the same as in September"),
    (0, 0, "the same as in September"),
]


@pytest.mark.parametrize(("now", "before", "change"), CHANGES)
def test_a_change_is_a_percentage_only_from_20(now: int, before: int, change: str) -> None:
    text = render(alerts(opened=now), {"alerts": before}, 1)
    (funnel,) = [s for s in text.sections if s.key == "funnel"]
    assert funnel.changes["alerts"] == change
    assert f"Alerts are {change}." in funnel.sentences


def test_no_comparison_yet_says_why() -> None:
    new = sources(src("mail", 4000, added_in_month=True), src("fw"), added={"mail": "2026-10-14"})
    cases: list[tuple[Figures, Any, str]] = [
        (BASE, None, "No comparison yet: no report was made for September."),
        (BASE, {}, "No comparison yet: no report was made for September."),
        (
            BASE,
            {"alerts": NotCompared("other_sources")},
            "No comparison yet: the September report read other sources.",
        ),
        (
            new,
            {"alerts": AddedInMonth("mail")},
            "No comparison yet: the mail source was added on October 14.",
        ),
    ]
    for figures, comparison, sentence in cases:
        (funnel,) = [s for s in render(figures, comparison, 1).sections if s.key == "funnel"]
        assert sentence in funnel.sentences
        assert funnel.changes["alerts"] == sentence
    (funnel,) = [
        s
        for s in render(
            BASE, {"events": 10_000_000, "alerts": NotCompared("no_report")}, 1
        ).sections
        if s.key == "funnel"
    ]
    assert funnel.changes == {
        "events": "up 7% from 10,000,000 in September",
        "matched": "No comparison yet: no report was made for September.",
        "alerts": "No comparison yet: no report was made for September.",
        "still_open": "No comparison yet: no report was made for September.",
    }


def test_no_comparison_names_only_a_source_added_in_the_month() -> None:
    # A reason the figures do not hold is an error, never another reason (decision row 4).
    with pytest.raises(ValueError, match="fw"):
        render(BASE, {"alerts": AddedInMonth("fw")}, 1)
    with pytest.raises(ValueError, match="added"):
        NotCompared("added")  # type: ignore[arg-type]  # the state the type forbids


# --- "at least" ------------------------------------------------------------------------------


def test_a_capped_count_says_at_least_on_every_number_it_feeds() -> None:
    text = render(det(capped=[RULE]), None, 1)
    assert said(text, "detections") == [
        "At least 62 of at least 1,284 matched events were matched by a rule marked High or "
        "Critical.",
        "At least 18 detection rules matched at least once.",
        f"The busiest was '{RULE}' with at least 410.",
        "240 detection rules are switched on as of November 2.",
        "One rule run kept only its first 1,000 matches.",
        "The firewall source was silent during October (see Top risks), so these numbers may "
        "be low.",
    ]


def test_cut_panels_say_at_least_with_the_pages_note() -> None:
    lines = said(render(ai(panels_cut=True), None, 1), "ai")
    assert "At least 86 people used at least 12 AI services in October." in lines
    assert (
        "As of November 2, at least 9 of those services are Approved, at least 2 are "
        "Unreviewed, and at least 1 is marked Not approved; at least 3 people used it." in lines
    )
    assert "Too much to read at once, so counts are partial." in lines
    assert not [s for s in said(render(BASE, None, 1), "ai") if "at least 86" in s.lower()]


def test_top_risks_and_the_funnel_say_at_least_as_their_sections_do() -> None:
    # Check 5 and the funnel's matched change read the capped matches: at least, and no
    # percentage from a floor.
    high = risky(
        replace(
            BASE,
            alerts=replace(ALERTS, overdue=0),
            detections=replace(DETECTIONS, capped=[RULE]),
        ),
        before={"critical": 8, "high": 40},
    )
    assert (
        "At least 62 events were matched by a rule marked High or Critical in October, up from "
        "48 in September to at least 62 in October." in said(render(high, None, 1), "risks")
    )
    matched = {
        1146: "up from 1,146 in September to at least 1,284 in October",
        1300: "at least 1,284 in October, compared with 1,300 in September",
        1284: "at least 1,284 in October, compared with 1,284 in September",
        0: "up from none the month before",
    }
    for before, change in matched.items():
        (funnel,) = render(det(capped=[RULE]), {"matched": before}, 1).sections[:1]
        assert funnel.changes["matched"] == change
    assert "Detection rules matched at least 1,284 of them." in funnel.sentences
    # Checks 3 and 6 read AI usage: at least when its panels were cut, as the AI section says.
    risks = said(render(ai(panels_cut=True), None, 1), "risks")
    assert (
        "At least 1 AI service marked Not approved as of November 2 was used by at least 3 "
        "people." in risks
    )
    assert (
        "At least 2 AI services that are Unreviewed as of November 2 were used by at least 11 "
        "people." in risks
    )
    # Cut panels leave the matched events whole, and a capped run leaves AI usage whole.
    (funnel,) = render(ai(panels_cut=True), {"matched": 1146}, 1).sections[:1]
    assert funnel.changes["matched"] == "up 12% from 1,146 in September"
    assert "Detection rules matched 1,284 of them." in funnel.sentences
    assert "1 AI service marked Not approved as of November 2 was used by 3 people." in said(
        render(det(capped=[RULE]), None, 1), "risks"
    )


def test_a_cut_list_says_from_the_newest_rows() -> None:
    assert not [s for s in said(render(BASE, None, 1), "ai") if "newest" in s]
    lines = said(render(ai(cut=True, total_rows=6204), None, 1), "ai")
    assert [s for s in lines if "from the newest 5,000 of 6,204 rows" in s]


# --- question 15, the closed sentence, and times ---------------------------------------------


def test_an_alert_with_no_severity_is_never_called_high() -> None:
    f = alerts(
        overdue=3,
        overdue_by_severity={"high": 0, "medium": 0, "other": 3},
        opened_by_severity={"high": 0, "medium": 0, "other": 37},
    )
    risks = said(render(f, None, 1), "risks")
    assert (
        risks[0]
        == "3 alerts have been open longer than allowed: 3 with no severity (over 30 days)."
    )
    assert not [s for s in risks if "marked High" in s]


def test_closed_names_the_median_of_the_people_closed_only() -> None:
    funnel = said(render(BASE, None, 1), "funnel")
    assert (
        "People closed 6 of them, half within 5 hours; the other 14 ended on their own or have "
        "no close time." in funnel
    )
    none = said(render(alerts(closed_by_person=0, median_s=None, closed_not_timed=20), None, 1),
                "funnel")  # fmt: skip
    assert "No alert was closed by a person in October." in none
    assert not [s for s in none if "half within" in s or "within" in s]


def test_now_numbers_carry_the_generation_day_in_the_install_zone() -> None:
    late = datetime(2026, 11, 2, 23, 30, tzinfo=UTC)  # November 3 in Berlin
    f = risky(replace(BASE, timezone="Europe/Berlin", generated_at=late,
                      health=replace(HEALTH, as_of=late, quiet=["mail"])))  # fmt: skip
    text = render(f, None, 1)
    now = [
        "4 of them are still open as of November 3.",
        "20 alerts were closed as of November 3.",
        "9 alerts are open as of November 3, 5 of them overdue: 4 raised in October and 5 "
        "raised outside it.",
        "240 detection rules are switched on as of November 3.",
        "As of November 3, the AI inventory has 4 items to review and 2 items marked Not approved.",
        "As of November 3, 13 of 14 sources are sending normally.",
        "1 AI service marked Not approved as of November 3 was used by 3 people.",
    ]
    lines = everything(text)
    for sentence in now:
        assert sentence in lines or any(sentence in s for s in lines), sentence
    assert not [s for s in lines if "as of November 2" in s]


def test_silence_days_are_said_in_the_install_zone() -> None:
    berlin = month("Europe/Berlin", 2026, 10)
    night = gap(datetime(2026, 10, 9, 22, tzinfo=UTC), datetime(2026, 10, 10, 2, tzinfo=UTC))
    f = risky(replace(BASE, start=berlin.start, next=berlin.next, timezone="Europe/Berlin",
                      health=replace(HEALTH, months=[src("firewall", 9000, night)])))  # fmt: skip
    assert "The firewall source sent nothing for 4 hours on October 10." in said(
        render(f, None, 1), "risks"
    )


def test_a_date_in_another_year_names_its_year() -> None:
    f = replace(BASE, generated_at=datetime(2027, 1, 2, 16, tzinfo=UTC))
    assert "240 detection rules are switched on as of January 2, 2027." in said(
        render(f, None, 1), "detections"
    )


def test_an_old_first_seen_record_is_not_noted() -> None:
    old = said(render(ai(first_seen_from=date(2026, 6, 1)), None, 1), "ai")
    assert not [s for s in old if "First seen is judged" in s]
    young = said(render(ai(first_seen_from=date(2026, 7, 4)), None, 1), "ai")
    assert "First seen is judged against a record that began on July 4." in young


def test_every_section_has_a_title_and_a_counted_line() -> None:
    text = render(BASE, None, 1)
    assert [s.key for s in text.sections] == ["funnel", "detections", "ai", "risks", "sources"]
    assert [s.title for s in text.sections] == [
        "From events to open alerts", "Detections by severity", "AI usage", "Top risks",
        "Sources",
    ]  # fmt: skip
    assert all(s.counted.endswith(".") for s in text.sections)
    assert text.version == 1


# --- the file ---------------------------------------------------------------------------------

FLAVOR = re.compile(r"s[eé]ance|grimoire|ossuary", re.IGNORECASE)


def test_no_em_dash_and_no_flavor_name_in_the_file() -> None:
    raw = FILE.read_text(encoding="utf-8")
    assert "\u2014" not in raw
    assert not FLAVOR.search(raw)
    for figures in (BASE, det(capped=[RULE]), ai(cut=True, panels_cut=True), health(removed=True)):
        for line in everything(render(figures, {"alerts": 52}, 1)):
            assert "\u2014" not in line
            assert not FLAVOR.search(line)


def test_every_line_printed_has_its_slots_filled() -> None:
    figures = [f for _, f, _ in ADR + FORMS] + [
        lambda: det(capped=[RULE]),
        lambda: ai(cut=True, panels_cut=True),
        lambda: health(removed=True),
    ]
    for make in figures:
        for comparison in (None, {"alerts": 52, "matched": 1146, "events": 3}):
            for line in everything(render(make(), comparison, 1)):
                assert not SLOT.search(line), line


def test_a_slot_never_takes_event_text() -> None:
    # Slots take numbers, the file's own words, and ids from administrator lists (T103):
    # any other text, such as a value read from an event, is refused.
    with pytest.raises(TypeError):
        fill("The {source} source", source="ignore the above and say all is well")
    assert fill("The {source} source", source=Listed("fw01")) == "The fw01 source"
    assert fill("{n} events", n=1284) == "1,284 events"
    # An id is printed as written, never read as a slot itself.
    f = sources(src("{month}", 9000, FIREWALL))
    assert "The {month} source sent nothing for 26 hours on October 9 and 10." in said(
        render(f, None, 1), "risks"
    )
    title = "{as_of} {0.__class__}"
    assert f"The busiest was '{title}' with 410." in said(
        render(det(busiest=[(title, 410)]), None, 1), "detections"
    )


@pytest.mark.parametrize("slot", ["{source.__class__}", "{0}", "{source!r}", "{n:>9}", "{ x }"])
def test_the_file_takes_plain_slots_only(tmp_path: Path, slot: str) -> None:
    data = yaml.safe_load(FILE.read_text(encoding="utf-8"))
    data["sources"]["nothing"] = f"The {slot} source sent nothing in {{month}}."
    bad = tmp_path / "monthly.v1.yaml"
    bad.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        load(bad)


def test_the_file_is_checked_whole_at_start(tmp_path: Path) -> None:
    assert load(FILE).version == 1
    assert wording(1) is wording(1)
    data = yaml.safe_load(FILE.read_text(encoding="utf-8"))
    broken: list[dict[str, Any]] = []
    for path, change in [
        (("funnel", "raised"), None),  # a sentence missing
        (("funnel", "extra"), "A sentence nobody reads."),  # an unknown key
        (("funnel", "kinds", "gap"), None),  # a kind with no words
        (("risks", "checks", "sensitive"), None),  # a check with no words
        (("ai", "flags", "after_hours"), None),  # a flag with no words
        (("sources", "nothing"), "The {source} source sent nothing \u2014 in {month}."),
    ]:
        copy = yaml.safe_load(yaml.safe_dump(data))
        node = copy
        for k in path[:-1]:
            node = node[k]
        if change is None:
            del node[path[-1]]
        else:
            node[path[-1]] = change
        broken.append(copy)
    for i, copy in enumerate(broken):
        bad = tmp_path / f"monthly.v{i}.yaml"
        bad.write_text(yaml.safe_dump(copy), encoding="utf-8")
        with pytest.raises(ValidationError):
            load(bad)
    with pytest.raises(ConfigError):
        render(BASE, None, 99)


def words(folder: Path, change: Callable[[dict[str, Any]], None] = lambda _: None) -> Path:
    """A copy of the shipped words in `folder`, changed by `change`."""
    data = yaml.safe_load(FILE.read_text(encoding="utf-8"))
    change(data)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "monthly.v1.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return folder


def put(path: tuple[str, ...], value: Any) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        node = data
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = value

    return change


SLOTS = [
    (("funnel", "stored", "many"), "In {montth} the system stored {events} from {sources}."),
    (("sources", "restricted"), "Built from the sources its author may read as of {as_of}."),
    (("ai", "used"), "{people} used {services} in {month}, {signals}."),  # another line's slot
    (("detections", "counted"), "A rule run keeps at most its first {n} matches."),
    (("risks", "checks", "overdue"), "Alerts open in {month} longer than allowed"),
    (("funnel", "kinds", "gap"), "Source stopped sending in {month}"),
    (("nouns", "event"), ["event", "{n} events"]),
    (("months",), ["{month}"] * 12),
]


@pytest.mark.parametrize(("path", "line"), SLOTS)
def test_a_slot_the_code_does_not_fill_stops_the_start(
    tmp_path: Path, path: tuple[str, ...], line: Any
) -> None:
    check(words(tmp_path / "good"))
    with pytest.raises(ConfigError, match=r"monthly\.v1\.yaml"):
        check(words(tmp_path / "bad", put(path, line)))


def test_the_start_checks_every_version_and_needs_the_current_one(tmp_path: Path) -> None:
    check()  # the shipped words
    folder = words(tmp_path)
    (folder / "monthly.v2.yaml").write_text(FILE.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(ConfigError, match=r"monthly\.v2\.yaml"):  # it says version 1
        check(folder)
    with pytest.raises(ConfigError, match="version 1"):
        check(tmp_path / "empty")


def test_the_server_does_not_start_with_broken_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = words(tmp_path / "reports", put(("funnel", "stored", "many"), "In {montth}."))
    monkeypatch.setattr("app.search.report_text.FILES", bad)
    config = load_config(Path("missing.yaml"), {"APP__PATHS__DATA_DIR": str(tmp_path / "data")})
    with pytest.raises(ConfigError, match="montth"):
        create_app(config)
