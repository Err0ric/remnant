"""The Monthly report's rules (ADR-0058): the month, whether it is still whole, the hours
each source sent nothing, a removed source, the top risks, and the month's figures.

Pure rules and thin readers: no route, no store, no SQL text, and no count of its own.
Events per hour come from `volume.hourly`, silences from `find_gaps`, what retention
removed from `retention.kept_from`, a removed source from the audit log, and every other
figure from the function its page calls (`monthly`). No model is called anywhere
(decision row 18).

A month is `start <= t < next` in the install's zone (decision row 2); the rules that
include their end are passed `end`, `next` less one microsecond. Every time here is aware.
Elapsed hours are counted in UTC: Python subtracts two times of one zone by the wall clock.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal

from app.ai import flags
from app.ai.activity import MAX_ROWS, activity, shows_ai_use
from app.ai.catalog import Catalog
from app.ai.identity import IdentityStore
from app.ai.inventory import COUNT_DAYS, Exclusions, inventory, not_approved, to_review
from app.ai.usage import Usage
from app.ai.watch import AiWatch
from app.alerts.items import AlertItems
from app.alerts.metrics import Thresholds, handling
from app.alerts.quiet import QuietWatch
from app.auth.users import User
from app.core import clock
from app.core.errors import ParamInvalidError, ReportZoneError
from app.core.times import on_the_hour, utc
from app.detect.matches import MAX_STORED_MATCHES, match_totals
from app.detect.runner import RuleRunner
from app.engine.duckdb import QueryEngine
from app.ingest.retention import kept_from
from app.ingest.sources import SourceStore, inside_quiet_days, quiet_expected
from app.meta.audit import MAX_PAGE, AuditFilter, AuditReader, AuditRow
from app.meta.db import MetaDB
from app.search.dashboard import rules_state
from app.search.gaps import find_gaps
from app.search.overview import OverviewService
from app.search.source_state import summarize
from app.search.volume import hourly
from app.templates.registry import TemplateRegistry

MIN_DAYS = 38  # days every source must keep for its months to be made (decision row 3)
OPENS_AFTER = timedelta(hours=40)  # last month waits for late data: the 2nd at 16:00 (row 19)
AROUND = timedelta(hours=24)  # read before and after the month, for the gap rule (row 13)
HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class Month:
    """One calendar month in the install's zone: `start <= t < next`. `end` is its last
    instant, for the rules that include their end (`handling()`, `activity()`)."""

    start: datetime
    next: datetime
    end: datetime

    def holds(self, t: datetime) -> bool:
        return utc(self.start) <= utc(t) < utc(self.next)


def month(tz: str, year: int, number: int) -> Month:
    """Month `number` of `year` in the install's zone `tz` (`schedules.timezone`). Refused
    with ReportZoneError when either midnight is off a UTC hour (+05:30, question 18): the
    rollups and hourly counts would put the edge half hours in two months. ParamInvalidError
    outside years 2 to 9998: the month and the day read on each side of it must be dates."""
    if not 1 < year < 9999:
        raise ParamInvalidError(f"{year:04d}-{number:02d} is not a month a report can cover")
    zone = clock.zone(tz)
    first = datetime(year, number, 1, tzinfo=zone)
    after = datetime(year + number // 12, number % 12 + 1, 1, tzinfo=zone)
    start, next_ = (utc(t).astimezone(zone) for t in (first, after))
    if not (on_the_hour(start) and on_the_hour(next_)):
        raise ReportZoneError("Monthly reports need a time zone on the hour")
    return Month(start, next_, (utc(next_) - timedelta(microseconds=1)).astimezone(zone))


def opens_at(m: Month) -> datetime:
    """When the month's report can first be made, by hand or by the monthly run: 40 hours
    after it ends by the install's clock (the 2nd at 16:00), so late data is in (row 19)."""
    return utc(m.next + OPENS_AFTER).astimezone(m.next.tzinfo)


# --- whether the month is whole (decision row 3, numbers row 14) ---------------------------

Reason = Literal["no_mark", "keeps_fewer", "raised_late", "not_kept"]


@dataclass(frozen=True, slots=True)
class NotWhole:
    """A source whose month is not whole, and why, for the notice. no_mark: retention has
    not run since the upgrade, checked after the next cleanup run (O6); keeps_fewer: it
    keeps fewer than MIN_DAYS days; raised_late: the audited settings say a shorter one was
    in force when the month's first day aged out, and `raised_on` is the raise after that;
    not_kept: the month's first days are not kept, with no raise to name (they aged out at
    what it keeps now, or the mark is later than the truth after quiet days, D298)."""

    source_id: str
    reason: Reason
    days: int  # what it keeps now
    kept_from: date | None = None  # the first day retention kept (`retention.kept_from`)
    raised_on: datetime | None = None


def keeps_too_few(retention_days: dict[str, int]) -> list[str]:
    """The sources that keep fewer than MIN_DAYS days, for the notice before the month ends
    (the plan's `keeps_enough`): the month can be made only once each keeps enough."""
    return sorted(source_id for source_id, days in retention_days.items() if days < MIN_DAYS)


def whole(meta: MetaDB, allowed: list[str], sources: SourceStore, m: Month) -> list[NotWhole]:
    """The sources of `allowed` whose month is not whole: the first day retention kept
    (`kept_from`, never the setting) is after the UTC day that holds 24 hours before the
    month, or after the day the source was added when that is later. A source with no
    mark yet is not whole (fail closed, T102). A source the store does not know keeps 0.
    One added after the month ended is not judged: it is in no figure of the month."""
    added = _added(sources)
    keeps = sources.retention_days()
    first = utc(m.start) - AROUND
    out = []
    for source_id in sorted(_by_end(allowed, added, m)):
        days = keeps.get(source_id, 0)
        mark = kept_from(meta, source_id)
        if mark is None:
            out.append(NotWhole(source_id, "no_mark", days))
            continue
        needed = max(first, added.get(source_id, first)).date()
        if mark <= needed:
            continue
        if days < MIN_DAYS:
            out.append(NotWhole(source_id, "keeps_fewer", days, mark))
        elif raised := _raised_after(AuditReader(meta), source_id, needed, days):
            out.append(NotWhole(source_id, "raised_late", days, mark, raised))
        else:
            out.append(NotWhole(source_id, "not_kept", days, mark))
    return out


def _raised_after(audit: AuditReader, source_id: str, day: date, days: int) -> datetime | None:
    """The audited raise that explains why `day` is gone. Up to each of the source's
    retention changes, oldest first, the daily job ran with the change's `from`, and a day
    ages out on the first run that many days and one after it. When the first setting that
    removed `day` was shorter than `days` (what it keeps now), the first raise from that
    change on; else None (no audited setting explains it)."""
    changes: list[tuple[datetime, int, int]] = []
    for row in _audited(audit, "source.retention_change"):
        before, after = row.detail.get("from"), row.detail.get("to")
        if row.detail.get("source_id") == source_id and isinstance(before, int):
            if isinstance(after, int):
                changes.append((utc(datetime.fromisoformat(row.ts)), before, after))
    changes.sort()
    for i, (at, before, _) in enumerate(changes):
        if day + timedelta(days=before + 1) <= at.date():  # removed while `before` held
            if before >= days:
                return None
            return next((t for t, old, new in changes[i:] if new > old), None)
    return None


def report_sources(allowed: list[str] | None, sources: SourceStore, m: Month) -> list[str]:
    """The sources a month's report reads, of `allowed` (None: every one): those configured
    now (a removed source is not read, decision row 3) and added before the month ended."""
    mine = None if allowed is None else set(allowed)
    configured = [s.source_id for s in sources.list() if mine is None or s.source_id in mine]
    return sorted(_by_end(configured, _added(sources), m))


def _by_end(allowed: list[str], added: dict[str, datetime], m: Month) -> list[str]:
    """Of `allowed`, the sources added before the month ended: one added after it is in no
    figure of that month, even with events dated in it (owner, 2026-12-06)."""
    return [s for s in allowed if s not in added or added[s] < utc(m.next)]


def _added(sources: SourceStore) -> dict[str, datetime]:
    """When each source was added (`SourceStore.created()`), where the store knows."""
    out = {}
    for source_id, text in sources.created().items():
        try:
            out[source_id] = utc(datetime.fromisoformat(text))
        except ValueError:
            continue  # no time kept: as if it was there from the start
    return out


# --- removed sources (numbers row 17) -------------------------------------------------------


def source_removed(audit: AuditReader, start: datetime, next: datetime) -> bool:
    """Whether a source was removed in `start <= t < next`: true or false, never a name, a
    count, or a day. Asked for an Admin's report only (decision row 3)."""
    return any(True for _ in _audited(audit, "source.delete", start, next))


def _audited(
    audit: AuditReader,
    action: str,
    since: datetime | None = None,
    until: datetime | None = None,
) -> Iterator[AuditRow]:
    """Every successful audit row of exactly `action` in `since <= ts < until`, newest
    first (the filter matches a prefix, so the action is checked again)."""
    wanted = AuditFilter(action=action, outcome="success", since=since, until=until)
    before = None
    while True:
        page = audit.events(wanted, before, MAX_PAGE)
        yield from (row for row in page if row.action == action)
        if len(page) < MAX_PAGE:
            return
        before = page[-1].audit_id


# --- blind sources (numbers row 13) ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Silence:
    """Hours a source sent nothing, as `find_gaps` lists them, clipped to the month (UTC)."""

    start: datetime  # the month's start when the silence began before it
    end: datetime  # the month's next when it went on past it
    hours: int  # its hours in the month
    judged: bool  # False: too few hours around it to say whether sending was usual


@dataclass(frozen=True, slots=True)
class SourceMonth:
    """One source over the month."""

    source_id: str
    events: int  # in the month, as Health counts them (`volume.hourly`)
    silences: list[Silence]
    sent_nothing: bool = False  # no event in the month, and a silence in it
    # When a silence could not be judged: the plain fact, the month's hours with events.
    hours_with_events: int | None = None
    added_in_month: bool = False
    quiet_is_normal: bool = False  # quiet is expected (`quiet_expected`): never judged
    # Marked "Quiet is normal for up to N days" (D260): silences shorter are not judged.
    quiet_ok_days: int | None = None


def blind_spans(
    engine: QueryEngine, allowed: list[str], sources: SourceStore, m: Month
) -> list[SourceMonth]:
    """Each source of `allowed` over the month, by id: its events and the hours it sent
    nothing. One read of `volume.hourly` from 24 hours before the month to 24 hours after
    it. Silences are looked for from the hour the source was added when that is later;
    every hour is complete (`closed`) and each silence is judged on the hours around it
    (`around`). Never judged: a source
    where quiet is expected. For one marked "Quiet is normal for up to N days" (D260), a
    silence shorter than N days is no gap (`inside_quiet_days`; one that began before the
    read, or before the source ever sent, has no known start and stays)."""
    start, next_ = utc(m.start), utc(m.next)
    first, last = start - AROUND, next_ + AROUND
    added = _added(sources)
    allowed = _by_end(allowed, added, m)  # one added after the month is in no figure
    rows, _ = hourly(engine, allowed, first, last) if allowed else ([], [])
    counts = {(source_id, at): n for source_id, at, n in rows}
    configs = {s.source_id: s for s in sources.list()}
    in_month = [start + i * HOUR for i in range((next_ - start) // HOUR)]
    out = []
    for source_id in sorted(allowed):
        config, when = configs.get(source_id), added.get(source_id)
        # Every event of the month counts, as Health counts it, those dated before the
        # source was added too (a backfill, a log file); silences only from its added hour.
        month_counts = [counts.get((source_id, at), 0) for at in in_month]
        events = sum(month_counts)
        begin = first if when is None else min(max(first, _hour(when)), last)
        hours = [begin + i * HOUR for i in range((last - begin) // HOUR)]
        series = [counts.get((source_id, at), 0) for at in hours]
        new = when is not None and start <= when < next_
        if config is not None and quiet_expected(config):
            out.append(SourceMonth(source_id, events, [], added_in_month=new, quiet_is_normal=True))
            continue
        quiet_days = config.quiet_ok_days if config is not None else None
        silences = []
        for gap in find_gaps(series, hours, closed=True, around=True):
            began = datetime.fromisoformat(gap.start)
            ended = datetime.fromisoformat(gap.end) if gap.end else last
            if inside_quiet_days(quiet_days, began if began > begin else None, ended):
                continue
            s, e = max(began, start), min(ended, next_)
            if s < e:
                silences.append(Silence(s, e, (e - s) // HOUR, gap.judged))
        out.append(
            SourceMonth(
                source_id,
                events,
                silences,
                sent_nothing=events == 0 and bool(silences),
                hours_with_events=(
                    sum(1 for n in month_counts if n)
                    if any(not s.judged for s in silences)
                    else None
                ),
                added_in_month=new,
                quiet_ok_days=quiet_days,
            )
        )
    return out


def _hour(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


# --- top risks (decision row 8, numbers row 16) ---------------------------------------------

CHECKS = (
    "overdue",  # 1: alerts open past their overdue days, of any severity
    "unwatched",  # 2: a source silent for part of the month or all of it, quiet now, removed
    "not_approved",  # 3: AI services used in the month marked Not approved (now)
    "high_alerts",  # 4: alerts marked High raised in the month
    "more_high_matches",  # 5: more events matched under High or Critical than the month before
    "unreviewed",  # 6: AI services used in the month that are Unreviewed (now)
    "sensitive",  # 7: sensitive-data signals in Claude Code telemetry
)
MAX_RISKS = 5
HIGH_LEVELS = ("critical", "high")  # the rule levels of check 5 (`by_top_level` keys)

Cite = int | tuple[str, ...] | dict[str, int]


@dataclass(frozen=True, slots=True)
class RiskFigures:
    """What the seven checks read, each a figure the report prints (plan section 3)."""

    overdue: int  # Handling.overdue (figure 6)
    overdue_by_severity: dict[str, int]  # Handling.overdue_by_severity (6)
    opened_by_severity: dict[str, int]  # Handling.opened_by_severity (7)
    sources: list[SourceMonth]  # blind_spans (13)
    quiet_now: list[str]  # the sources quiet now, as Health's summary lists them (12)
    approval: dict[str, dict[str, int]]  # Activity.approval: status to services, people (8, 9)
    by_top_level: dict[str, int]  # MatchTotals.by_top_level (3)
    by_top_level_before: dict[str, int] | None  # the month before's; None: no comparison
    sensitive: int  # Activity.sensitive (8)
    admin: bool = False  # the author is an Admin: only then does `removed` count
    removed: bool = False  # source_removed (17)


@dataclass(frozen=True, slots=True)
class Risk:
    key: str  # one of CHECKS
    cites: dict[str, Cite]  # the figures its sentence cites, as the report prints them


def top_risks(figures: RiskFigures) -> list[Risk]:
    """The first MAX_RISKS of the seven checks that hold, in CHECKS order. Each is a
    condition on figures the report prints and cites them; nothing is counted, scored, or
    ranked here. An alert with no severity is never in check 4 (question 15)."""
    f = figures
    silent = tuple(s.source_id for s in f.sources if s.silences and not s.sent_nothing)
    nothing = tuple(s.source_id for s in f.sources if s.sent_nothing)
    removed = f.admin and f.removed
    unwatched: dict[str, Cite] = {
        "silent": silent,
        "sent_nothing": nothing,
        "quiet_now": tuple(f.quiet_now),
    }
    if removed:
        unwatched["removed"] = True
    bad, unknown = f.approval.get("not_approved", {}), f.approval.get("unreviewed", {})
    high = sum(f.by_top_level.get(level, 0) for level in HIGH_LEVELS)
    before = f.by_top_level_before
    was = None if before is None else sum(before.get(level, 0) for level in HIGH_LEVELS)
    raised = f.opened_by_severity.get("high", 0)
    checks: list[tuple[str, bool, dict[str, Cite]]] = [
        (
            "overdue",
            f.overdue > 0,
            {"overdue": f.overdue, "by_severity": dict(f.overdue_by_severity)},
        ),
        ("unwatched", bool(silent or nothing or f.quiet_now or removed), unwatched),
        ("not_approved", bad.get("services", 0) > 0, _services(bad)),
        ("high_alerts", raised > 0, {"raised": raised}),
        (
            "more_high_matches",
            was is not None and high > was,
            {"matched": high, "before": was or 0},
        ),
        ("unreviewed", unknown.get("services", 0) > 0, _services(unknown)),
        ("sensitive", f.sensitive > 0, {"signals": f.sensitive}),
    ]
    return [Risk(key, cites) for key, holds, cites in checks if holds][:MAX_RISKS]


def _services(status: dict[str, int]) -> dict[str, Cite]:
    return {"services": status.get("services", 0), "people": status.get("people", 0)}


# --- the monthly figures (decision rows 5, 6, 10, 12; numbers rows 1 to 13) ----------------

BUSIEST_RULES = 5  # the rules with the most matched events (sections table)
SESSIONS = 5  # the highest-scoring sessions (decision row 10)


@dataclass(frozen=True, slots=True)
class Deps:
    """What generation reads: the objects the pages read (`app.state`'s)."""

    meta: MetaDB
    engine: QueryEngine
    sources: SourceStore
    usage: Usage
    catalog: Catalog
    identities: IdentityStore
    watch: AiWatch
    alerts: AlertItems
    quiet: QuietWatch
    overview: OverviewService
    tz: str  # the install's zone (`schedules.timezone`)
    thresholds: Thresholds
    runner: RuleRunner
    templates: TemplateRegistry

    @classmethod
    def of(cls, state: Any) -> Deps:
        s, cfg = state, state.config
        return cls(
            s.meta, s.engine, s.sources, s.ai_usage, s.ai_catalog, s.identities, s.ai_watch,
            s.alert_items, s.quiet, s.overview, cfg.schedules.timezone, Thresholds.of(cfg.alerts),
            s.rule_runner, s.templates,
        )  # fmt: skip


@dataclass(frozen=True, slots=True)
class DetectionFigures:
    """Numbers rows 2 to 5: `match_totals` over the month, and the rules on at generation."""

    events: int  # matched events
    matches: int  # rule matches, one per rule and event
    rules: int  # rules that matched
    by_top_level: dict[str, int]
    busiest: list[tuple[str, int]]  # rule title and matched events, most first
    undated: int  # matches with no event time: in no count
    capped: list[str]  # rule titles a run of which kept only part: "at least"
    kept_per_run: int  # how many matches a run keeps (MAX_STORED_MATCHES)
    rules_on: int  # switched on at generation (`rules_state`)
    sources: list[str]  # the sources in scope the matched rules read (`sources_read`)


@dataclass(frozen=True, slots=True)
class AlertFigures:
    """Numbers rows 6 and 7: `handling(shared_only=True)`, raised and closed in the month,
    open and overdue at generation."""

    opened: int
    opened_by_kind: dict[str, int]
    opened_by_severity: dict[str, int]
    opened_open: int
    closed: int
    closed_by_person: int  # with a close time: what the median is of
    median_s: int | None
    closed_not_timed: int
    open: int
    open_by_severity: dict[str, int]
    overdue: int
    overdue_by_severity: dict[str, int]
    overdue_days: dict[str, int]  # `alerts.overdue_days_*`
    sources: list[str]


@dataclass(frozen=True, slots=True)
class ServiceUse:
    service_id: str | None  # None: Other
    name: str
    status: str | None
    events: int
    people: int
    devices: int


@dataclass(frozen=True, slots=True)
class UseDay:
    day: str
    events: int
    people: int
    flagged: int


@dataclass(frozen=True, slots=True)
class Session:
    """One of the highest-scoring sessions: no person, device, address, or row key
    (decision row 10, T92)."""

    service_id: str
    service: str
    kind: str
    flags: dict[str, int]  # each scored flag with its points
    score: int
    day: str  # its last active day in the install's zone


@dataclass(frozen=True, slots=True)
class AiFigures:
    """Numbers rows 8 to 11: `activity()` over the month, the Inventory's counts now."""

    people: int
    devices: int
    services: list[ServiceUse]  # the busiest, then Other
    approval: dict[str, dict[str, int]]  # status (at generation) to services, people
    days: list[UseDay]
    sensitive: int
    sessions: list[Session]
    cut: bool  # the sessions are from the newest `newest` of `total_rows` rows
    total_rows: int
    newest: int
    panels_cut: bool  # the counts may be low: "at least"
    first_seen_from: date | None  # when the first-seen record began
    to_review: int  # Inventory items, at generation
    not_approved: int
    sources: list[str]  # the sources that can show AI use (`shows_ai_use`), silent ones too


@dataclass(frozen=True, slots=True)
class SourceFigures:
    """Numbers rows 1 and 12 to 14, 17: each source over the month, and as Health has
    them at generation (`as_of`)."""

    months: list[SourceMonth]
    events: int  # in all, as Health's events in 24 hours adds its sources
    added: dict[str, str]  # added in the month: the day, in the install's zone
    total: int
    healthy: int
    idle: int
    quiet: list[str]  # quiet now, longest first
    as_of: datetime
    removed: bool | None  # a source was removed in the month; None: not asked (an Analyst's)
    sources: list[str]


@dataclass(frozen=True, slots=True)
class Figures:
    """A month's figures: numbers, days, flags, and ids from lists an administrator
    controls (source ids, catalog services, rule titles, the app's keys). Never a person,
    device, address, or row key, whoever generates it (decision row 10, T103)."""

    start: datetime
    next: datetime
    timezone: str
    generated_at: datetime
    sources: list[str]  # the sources it read
    restricted: bool  # its author may not read every source: "Built from the sources ..."
    detections: DetectionFigures
    alerts: AlertFigures
    ai: AiFigures
    health: SourceFigures
    risks: list[Risk]


def monthly(
    deps: Deps,
    author: User,
    allowed: list[str] | None,
    m: Month,
    now: datetime,
    by_top_level_before: dict[str, int] | None = None,
) -> Figures:
    """The month's figures for `author`, whose readable sources are `allowed` (None: every
    one; cut to `report_sources`), each read by the function its page calls, with no count
    of its own (decision row 5). `by_top_level_before`: the month before's matched events by
    level (None: no comparison). A read that fails or passes its time limit raises its
    typed error: nothing partial is returned."""
    allowed = report_sources(allowed, deps.sources, m)
    where = clock.zone(deps.tz)
    spans = blind_spans(deps.engine, allowed, deps.sources, m)
    totals = match_totals(deps.meta, allowed, m.start, m.next, [m.start])
    h = handling(deps.meta, author, allowed, m.start, m.end, now, deps.alerts.day_of,
                 deps.thresholds, shared_only=True)  # fmt: skip
    ident = deps.identities.load()
    templates = {s.source_id: s.template_id for s in deps.sources.list()}
    loaded = {s: deps.templates.get(t) if t else None for s, t in templates.items()}
    act = activity(
        deps.usage, deps.catalog, deps.engine, allowed, m.start, m.end, deps.tz,
        deps.watch.settings().hours(deps.tz), ident.domains, now, templates, [], ident,
        author.role,
    )  # fmt: skip
    items, _ = inventory(deps.engine, deps.usage, deps.catalog, allowed, ident,
                         Exclusions(deps.meta).all(), now, COUNT_DAYS, reviewed_only=True,
                         role=author.role)  # fmt: skip
    # Health's summary over these sources, as GET /api/overview assembles it.
    over = deps.overview.for_count(author)
    data = asdict(replace(over, sources=[s for s in over.sources if s.source_id in allowed]))
    summary = summarize(data, deps.quiet.all(), deps.alerts.open_gaps())
    admin = author.role == "admin"
    removed = source_removed(AuditReader(deps.meta), m.start, m.next) if admin else None
    added = _added(deps.sources)
    detections = DetectionFigures(
        totals.events, totals.matches, totals.rules, totals.by_top_level,
        [(title, sum(n)) for title, n in totals.busiest(BUSIEST_RULES)], totals.undated,
        totals.capped, MAX_STORED_MATCHES, rules_state(deps.meta, allowed)[0],
        [s for s in deps.runner.sources_read(totals.versions()) if s in allowed],
    )  # fmt: skip
    alerts = AlertFigures(
        h.opened, h.opened_by_kind, h.opened_by_severity, h.opened_open, h.closed,
        h.time_to_close.count, h.time_to_close.median_s, h.closed_not_timed, h.open,
        h.open_by_severity, h.overdue, h.overdue_by_severity,
        deps.thresholds.by_severity(), allowed,
    )  # fmt: skip
    top = [r for r in act.rows if r.score > 0][:SESSIONS]
    ai = AiFigures(
        act.people, act.devices,
        [ServiceUse(x.service_id, x.name, x.status, x.events, x.people, x.devices)
         for x in act.services],
        act.approval, [UseDay(d.day, d.events, d.people, d.flagged) for d in act.days],
        act.sensitive,
        [Session(r.service_id, r.service, r.kind, {f: flags.POINTS[f] for f in r.flags},
                 r.score, datetime.fromisoformat(r.last).astimezone(where).date().isoformat())
         for r in top],
        act.cut, act.total_rows, MAX_ROWS, act.panels_cut, deps.usage.record_began(),
        to_review(items), not_approved(items), shows_ai_use(loaded, allowed),
    )  # fmt: skip
    health = SourceFigures(
        spans, sum(s.events for s in spans),
        {s.source_id: added[s.source_id].astimezone(where).date().isoformat()
         for s in spans if s.added_in_month},
        summary.total, summary.healthy, summary.idle, [w.source_id for w in summary.quiet],
        datetime.fromisoformat(over.generated_at), removed, allowed,
    )  # fmt: skip
    every = report_sources(None, deps.sources, m)
    f = Figures(m.start, m.next, deps.tz, now, allowed, allowed != every, detections, alerts, ai,
                health, [])  # fmt: skip
    return replace(f, risks=top_risks(risk_figures(f, by_top_level_before)))


def risk_figures(f: Figures, by_top_level_before: dict[str, int] | None) -> RiskFigures:
    """What the seven checks read, each a figure of `f`; `by_top_level_before` is the month
    before's matched events by level (None: no comparison). Only an Admin's report asks
    whether a source was removed (`health.removed` is None in any other)."""
    return RiskFigures(
        overdue=f.alerts.overdue,
        overdue_by_severity=f.alerts.overdue_by_severity,
        opened_by_severity=f.alerts.opened_by_severity,
        sources=f.health.months,
        quiet_now=f.health.quiet,
        approval=f.ai.approval,
        by_top_level=f.detections.by_top_level,
        by_top_level_before=by_top_level_before,
        sensitive=f.ai.sensitive,
        admin=f.health.removed is not None,
        removed=bool(f.health.removed),
    )
