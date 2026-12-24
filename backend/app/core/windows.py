"""Page windows (24 hours, 7 days, 30 days) and when the window before can be compared
(ADR-0038 edit 10): shared by the Dashboard sections, Microsoft 365, and AI Watch."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Literal

from app.core.clock import zone

Window = Literal["24h", "7d", "30d"]
# The window before must have data for this share of its length on every source that
# counts toward a section, or the section shows no changes (owner 2026-10-30).
MIN_COVERAGE = 0.9


@dataclass(slots=True)
class History:
    """Whether the window before can be compared: every source that counts toward the
    section has data for at least MIN_COVERAGE of it. `since`: the latest first event
    among those sources, for "sources start Oct 21". `starts`: while not compared, when the
    window before will be covered ("comparisons start Nov 23"; `settle`)."""

    compared: bool
    since: datetime | None = None
    starts: datetime | None = None


def bounds(
    window: Window, now: datetime, tz: str = "UTC"
) -> tuple[datetime, datetime, list[datetime]]:
    """Window start, the start of the window before, and the bucket starts (hours for 24
    hours, the viewer's days otherwise, in UTC; the last bucket holds now)."""
    if window == "24h":
        top = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        buckets = [top - timedelta(hours=23 - i) for i in range(24)]
        start = buckets[0]
        return start, start - timedelta(hours=24), buckets
    days = 7 if window == "7d" else 30
    local = now.astimezone(zone(tz))
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    # Wall-clock days in the viewer's zone (ZoneInfo gives each its own offset, so a day
    # across a clock change is 23 or 25 hours).
    buckets = [(today - timedelta(days=days - 1 - i)).astimezone(UTC) for i in range(days)]
    start = buckets[0]
    before = (today - timedelta(days=2 * days - 1)).astimezone(UTC)
    return start, before, buckets


def history_of(
    first: dict[str, datetime], counted: Iterable[str], start: datetime, before: datetime
) -> History:
    """Compared only when each counted source began before (or soon enough into) the
    window before."""
    span = start - before
    firsts = [first[s] for s in counted if s in first]
    if not firsts:
        return History(True)
    latest = max(firsts)
    covered = (start - max(before, latest)) / span if span else 1.0
    return History(covered >= MIN_COVERAGE, latest if latest > before else None)


def comparisons_start(
    latest: datetime,
    start: datetime,
    before: datetime,
    now: datetime,
    window: Window | None = None,
    tz: str = "UTC",
) -> datetime:
    """When comparisons start (fix list item 8): the first moment `history_of` finds the
    window before covered, that is when the window's start is MIN_COVERAGE of a window after
    `latest`, the latest first event of the counted sources. `window`: a Dashboard window,
    which moves a whole bucket at a time (`bounds`: hours for 24 hours, the viewer's days
    otherwise); None: a window of the same length ending now (Agents), whose length never
    changes, so the estimate is exact.

    For a Dashboard window the estimate is then checked against `history_of` itself at
    each step: a day across a clock change is 23 or 25 hours, so the window before on that
    date may be an hour longer or shorter than today's. The answer is the first step at which the
    rule compares, so the date and the comparison never disagree."""
    need = latest + MIN_COVERAGE * (start - before)
    if window is None:
        return need + (now - start)
    if window == "24h":
        hour = need.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        first = hour if hour >= need else hour + timedelta(hours=1)
        guess = first + timedelta(hours=23)

        def step(at: datetime, n: int) -> datetime:
            return at + timedelta(hours=n)
    else:
        where = zone(tz)
        local = need.astimezone(where)
        day = local.date()
        if datetime.combine(day, time.min, where) < need:
            day += timedelta(days=1)
        days = 7 if window == "7d" else 30
        guess = datetime.combine(day + timedelta(days=days - 1), time.min, where).astimezone(UTC)

        def step(at: datetime, n: int) -> datetime:
            d = at.astimezone(where).date() + timedelta(days=n)
            return datetime.combine(d, time.min, where).astimezone(UTC)

    def compared(at: datetime) -> bool:
        s, b, _ = bounds(window, at, tz)
        return history_of({"x": latest}, ["x"], s, b).compared

    # A clock change moves the answer by at most one step; a few steps bound the search.
    for _ in range(3):
        if compared(guess):
            break
        guess = step(guess, 1)
    for _ in range(3):
        if not compared(step(guess, -1)):
            break
        guess = step(guess, -1)
    return guess
