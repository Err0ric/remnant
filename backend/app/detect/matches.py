"""Rule matches as the pages count them: one per rule and event, on the sources the caller
may read (rule 13). The one reader of `rule_matches` for a count: the Dashboard's
Detections and People & devices both call it, so their numbers cannot disagree.
`match_totals` is Detections' numbers for one range, the Dashboard's and the Monthly
report's (ADR-0058 numbers rows 2 to 4)."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.core.times import utc
from app.meta.db import MetaDB

# A rule run stores its first this many matches; its own count may be more.
MAX_STORED_MATCHES = 1_000

# Rule levels, highest first. A rule with no level or another word ranks after them all
# (the runner runs it last); `match_totals` counts it under NO_LEVEL.
LEVELS = ("critical", "high", "medium", "low", "informational")
LEVEL_ORDER = {level: i for i, level in enumerate(LEVELS)}
NO_LEVEL = "none"


@dataclass(frozen=True, slots=True)
class Match:
    event_id: str
    level: str
    rule: str  # the title of the version that matched
    when: str | None = None  # the event's time, as the run stored it
    source: str = ""
    sha: str = ""


# SQLite gives the bare columns of the row that holds max(m.rowid): the newest run's.
_SELECT = (
    "SELECT m.event_id, v.level, v.title, m.event_time, m.source_id, v.sha256,"
    " max(m.rowid) AS newest FROM rule_matches m"
    " JOIN rule_runs r ON r.run_id = m.run_id"
    " JOIN rule_versions v ON v.sha256 = r.sha256"
)
_ONE_PER_RULE_AND_EVENT = "GROUP BY v.rule_id, m.event_id ORDER BY newest DESC"
# A run whose range reaches into the range asked for.
_OVER = "r.range_start < ? AND r.range_end > ?"
_UNDATED = (
    "SELECT count(*) FROM (SELECT 1 FROM rule_matches m"
    " JOIN rule_runs r ON r.run_id = m.run_id JOIN rule_versions v ON v.sha256 = r.sha256"
)
_CUT = (
    "SELECT DISTINCT v.title FROM rule_runs r JOIN rule_versions v ON v.sha256 = r.sha256"
    " WHERE r.matches_stored < r.match_count"
)


def _text(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def visible_matches(
    meta: MetaDB,
    allowed: list[str] | None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[Match]:
    """Every rule match whose event is dated from `start` to `end`, newest stored first,
    one per rule and event (the newest run's), on the sources in `allowed` (None: all).
    Filtered and made distinct in SQL, so no count is taken from a cut list."""
    where, args = ["1 = 1"], list[object]()
    if start is not None:
        where.append("m.event_time >= ?")
        args.append(_text(start))
    if end is not None:  # stored times may carry fractions of the end's second
        where.append("m.event_time < ?")
        args.append(_text(end + timedelta(seconds=1)))
    if allowed is not None:
        where.append(f"m.source_id IN ({','.join('?' * len(allowed)) or 'NULL'})")
        args += allowed
    with meta.connect() as con:
        rows = con.execute(
            f"{_SELECT} WHERE {' AND '.join(where)} {_ONE_PER_RULE_AND_EVENT}", args
        ).fetchall()
    return [
        Match(str(r[0]), str(r[1]).lower(), str(r[2]), r[3], str(r[4]), str(r[5])) for r in rows
    ]


@dataclass(frozen=True, slots=True)
class MatchTotals:
    """Detections' numbers for `start <= event time < next`, one per rule and event."""

    events: int  # distinct matched events
    matches: int  # rule matches, one per rule and event (D221)
    rules: int  # rules that matched, told apart by title as the chart shows them
    by_rule: dict[str, list[int]]  # rule matches per rule title in each bucket
    by_top_level: dict[str, int]  # each event once, under the highest level that matched it
    undated: int  # matches with no event time from runs over the range: in no count
    capped: list[str]  # rules a run of which over the range kept only part of its matches
    rows: list[tuple[Match, datetime]]  # the matches counted, with their event times

    def busiest(self, n: int) -> list[tuple[str, list[int]]]:
        """The `n` rules with the most matched events, most first, then by title: the
        Dashboard's Matches by rule chart and the report's busiest rules."""
        return sorted(self.by_rule.items(), key=lambda kv: (-sum(kv[1]), kv[0]))[:n]

    def versions(self) -> list[str]:
        """The rule versions (sha256) of the matches counted: the rules that matched."""
        return sorted({m.sha for m, _ in self.rows})


def _when(text: str | None) -> datetime | None:
    """An event time as the run stored it, in UTC; None when there is none."""
    try:
        return utc(datetime.fromisoformat(text)) if text else None
    except ValueError:
        return None


def match_totals(
    meta: MetaDB,
    allowed: list[str] | None,
    start: datetime,
    next: datetime,
    buckets: list[datetime],
) -> MatchTotals:
    """Detections' numbers on the sources in `allowed` (None: all), for events dated from
    `start` up to but not including `next`, compared as times, with no row cap. `buckets`
    are the starts of the chart's buckets; the last one runs to `next`."""
    rows: list[tuple[Match, datetime]] = [
        (m, at)
        for m in visible_matches(meta, allowed, start, next)
        if (at := _when(m.when)) is not None and start <= at < next
    ]
    by_rule: dict[str, list[int]] = defaultdict(lambda: [0] * len(buckets))
    top: dict[str, int] = {}
    for m, at in rows:
        if (i := bisect_right(buckets, at) - 1) >= 0:
            by_rule[m.rule][i] += 1
        rank = LEVEL_ORDER.get(m.level, len(LEVELS))
        top[m.event_id] = min(rank, top.get(m.event_id, rank))
    names = (*LEVELS, NO_LEVEL)
    by_top_level = dict.fromkeys(names, 0)
    for rank in top.values():
        by_top_level[names[rank]] += 1
    undated, capped = _undated_and_capped(meta, allowed, start, next)
    return MatchTotals(
        len(top), len(rows), len({m.rule for m, _ in rows}), dict(by_rule), by_top_level,
        undated, capped, rows,
    )  # fmt: skip


def _undated_and_capped(
    meta: MetaDB, allowed: list[str] | None, start: datetime, next: datetime
) -> tuple[int, list[str]]:
    """Matches with no event time, one per rule and event, from runs whose range reaches
    into the range; and the titles of the rules such a run of which, on a source in
    `allowed`, kept only part of its matches (`MAX_STORED_MATCHES`). Run ranges are stored
    as UTC ISO text."""
    over = [next.astimezone(UTC).isoformat(), start.astimezone(UTC).isoformat()]
    undated, cut = ["m.event_time IS NULL", _OVER], [_OVER]
    if allowed is not None:
        marks = ",".join("?" * len(allowed)) or "NULL"
        undated.append(f"m.source_id IN ({marks})")
        cut.append(f"EXISTS (SELECT 1 FROM json_each(r.sources_in_scope) WHERE value IN ({marks}))")  # noqa: S608  # placeholders only
    mine = allowed or []
    with meta.connect() as con:
        n = con.execute(
            f"{_UNDATED} WHERE {' AND '.join(undated)} GROUP BY v.rule_id, m.event_id)",
            over + mine,
        ).fetchone()[0]
        titles = con.execute(f"{_CUT} AND {' AND '.join(cut)}", over + mine).fetchall()
    return int(n), sorted(str(t[0]) for t in titles)
