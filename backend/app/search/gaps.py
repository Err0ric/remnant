"""Gaps: hours a source that normally sends every hour sent nothing (F55, ADR-0034 row 14).

Needs no history: a source that sent in most complete hours of the window and then sent
nothing for two or more hours in a row has a gap, and so does one that has been silent from
some hour until now. The current hour is still filling, so it only extends a silence.

Over a past range (the Monthly report, ADR-0058 numbers row 13) every hour is complete
(`closed`), and a silence is judged on the hours around it (`around`) instead of on the
whole range, where every other silence would count against it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice

MIN_HOURS = 2  # shorter runs are normal for bursty sources
USUAL_SHARE = 0.75  # sent in at least this share of the other complete hours
MIN_OTHER_HOURS = 6  # too little left outside the run to call anything usual
AROUND_HOURS = 24  # with `around`: the hours before (or after) a run it is judged on


@dataclass(frozen=True, slots=True)
class Gap:
    start: str  # ISO start of the first empty hour
    end: str | None  # ISO end of the last empty hour; None while it continues
    hours: int
    ongoing: bool
    others_flowing: bool  # every other readable source sent events in each of these hours
    # With `around`: False when fewer than MIN_OTHER_HOURS hours lay on either side to
    # judge it on. Listed all the same: the silence is a fact, only "usual" is unknown.
    judged: bool = True


def find_gaps(
    counts: list[int],
    hours: list[datetime],
    others: list[int] | None = None,
    closed: bool = False,
    around: bool = False,
) -> list[Gap]:
    """Gaps in one source's hourly counts (oldest first; the last hour is the current one
    unless `closed`, when every hour is complete). `others` is the hourly total of every
    other source, for "other sources kept flowing".

    A run is judged on the other complete hours of the window (Health's 24 hours). With
    `around`, on the AROUND_HOURS most recent complete hours before it that are in no gap
    already listed, however far back; with fewer than MIN_OTHER_HOURS of those, on the first
    AROUND_HOURS such hours after it; with fewer on both sides it is listed, not judged."""
    if len(counts) < 2 or len(counts) != len(hours):
        return []
    complete = len(counts) if closed else len(counts) - 1
    runs: list[tuple[int, int]] = []  # [first, last] empty complete hours
    i = 0
    while i < complete:
        if counts[i] == 0:
            j = i
            while j + 1 < complete and counts[j + 1] == 0:
                j += 1
            runs.append((i, j))
            i = j + 1
        else:
            i += 1
    listed: set[int] = set()  # hours inside the gaps listed so far
    gaps = []
    for first, last in runs:
        # Silent up to the end of what is read: with a current hour, only if it is silent too.
        ongoing = last == complete - 1 and (closed or counts[-1] == 0)
        filling = 1 if ongoing and not closed else 0
        length = last - first + 1
        if length + filling < MIN_HOURS:
            continue
        judged = True
        if around:
            hours_around = _around(counts, complete, first, last, listed)
            judged = hours_around is not None
            if hours_around is not None and not _usual(hours_around):
                continue
        else:
            outside = [n for k, n in enumerate(counts[:complete]) if not first <= k <= last]
            if len(outside) < MIN_OTHER_HOURS or not _usual(outside):
                continue
        listed.update(range(first, last + 1))
        span = range(first, (len(counts) if ongoing else last + 1))
        flowing = bool(others) and all((others or [])[k] > 0 for k in span)
        gaps.append(
            Gap(
                start=hours[first].isoformat(),
                end=None if ongoing else (hours[last] + timedelta(hours=1)).isoformat(),
                hours=length + filling,
                ongoing=ongoing,
                others_flowing=flowing,
                judged=judged,
            )
        )
    return gaps


def _usual(counts: list[int]) -> bool:
    """Sent in at least USUAL_SHARE of these hours."""
    return sum(1 for n in counts if n > 0) >= USUAL_SHARE * len(counts)


def _around(
    counts: list[int], complete: int, first: int, last: int, listed: set[int]
) -> list[int] | None:
    """The hours a run [first, last] is judged on with `around`, or None when there are
    too few on both sides. Hours inside a gap already listed are passed over."""
    before = range(first - 1, -1, -1)
    after = range(last + 1, complete)
    for side in (before, after):
        hours = list(islice((counts[k] for k in side if k not in listed), AROUND_HOURS))
        if len(hours) >= MIN_OTHER_HOURS:
            return hours
    return None
