"""Flags on AI use, each rule once (ADR-0054 rows 5 to 7, D283).

The AI usage table, the Dashboard AI Watch tiles and items, People & devices, and the
person page call these; no other module decides what is first seen, new, an outlier, or
after hours. Five flags count toward a row's score, each worth fixed points. The score
orders rows only: it raises no alert and is not stored, but for the five highest-scoring
sessions of a stored Monthly report, kept with service, kind, flags, and day and no person,
device, address, or row key (ADR-0058 decision row 10, T92). Personal account and blocked
or failed calls (D188) are shown, not scored, and stay where they are. No model is called.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from app.core.errors import ParamInvalidError

# The scored flags, in the order a row lists them, with their points (owner, 2026-11-21).
POINTS: dict[str, int] = {
    "not_approved": 4,
    "unreviewed": 2,
    "new_mcp": 3,
    "first_seen": 2,
    "volume_outlier": 2,
    "after_hours": 1,
}
LABELS: dict[str, str] = {
    "not_approved": "Not approved",
    "unreviewed": "Unreviewed",
    "new_mcp": "New MCP server",
    "first_seen": "First seen",
    "volume_outlier": "Volume outlier",
    "after_hours": "After hours",
}


def score(flags: Iterable[str]) -> int:
    """The sum of the points of the scored flags among `flags` (0 to 12)."""
    return sum(POINTS.get(f, 0) for f in set(flags))


def approval(status: str) -> str | None:
    """Not approved, or Unreviewed, from the catalog's review status."""
    return {"not_approved": "not_approved", "unreviewed": "unreviewed"}.get(status)


# --- first seen and new MCP server --------------------------------------------------------


def moment(v: object) -> datetime | None:
    """A time from a result row: a datetime, or its ISO text from a paged result."""
    if v is None or v == "":
        return None
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace(" ", "T", 1))
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def first_ever(index: dict[str, datetime], key: str, *seen: object) -> datetime | None:
    """When `key` ("service:<id>", "mcp:<name>", "agent:<key>") was first seen ever: the
    earliest of `AiRollup.first_seen` (the first-seen record, kept past the lake day, and
    the closed days indexed) and the times seen in rows read now (today, or days the rollup
    does not have). The AI Watch rule (owner, 2026-10-29), never just the start of a window."""
    found = [t for t in (index.get(key), *map(moment, seen)) if t is not None]
    return min(found) if found else None


def is_new(first: datetime | None, start: datetime) -> bool:
    """First seen, or a new MCP server: its first event ever falls at or after `start`."""
    return first is not None and first >= start


def new_mcp(index: dict[str, datetime], seen: dict[str, object], start: datetime) -> set[str]:
    """MCP servers whose first use ever is at or after `start`; `seen` holds each server's
    first use in the rows read now."""
    return {m for m, t in seen.items() if is_new(first_ever(index, f"mcp:{m}", t), start)}


# --- volume outlier and the agent busy hour ----------------------------------------------

OUTLIER_FACTOR = 3.0
OUTLIER_MIN_EVENTS = 20
OUTLIER_DAYS = 30  # the days before the row's last active day that make the baseline
OUTLIER_MIN_DAYS = 7  # earlier active days needed before it can fire (owner, 2026-11-21)


def volume_outlier(day_events: int, earlier: Sequence[int]) -> bool:
    """A row's events on its last active day are over 3 times the person's median daily
    events for that service on their active days in the 30 days before, and at least 20.
    `earlier` holds the events of each earlier day of that person's and service's own use
    still kept; fewer than 7 active never fire. Judged per row, never from one day for a
    whole page (owner, 2026-12-06)."""
    active = [n for n in earlier if n > 0]
    if len(active) < OUTLIER_MIN_DAYS or day_events < OUTLIER_MIN_EVENTS:
        return False
    return day_events > OUTLIER_FACTOR * median(active)


BUSY_FACTOR = 3.0
BUSY_MIN_USUAL = 5


def busy_hour(usual: int | None, peak: int | None) -> bool:
    """The AI Watch agent alert: one agent's busiest hour in the last 24 hours is over 3
    times its usual busiest hour, which is at least 5. A different number from the volume
    outlier (one agent's hour, not a person's day) and kept as it was (owner, 2026-11-21)."""
    return (
        usual is not None
        and peak is not None
        and usual >= BUSY_MIN_USUAL
        and (peak > BUSY_FACTOR * usual)
    )


# --- after hours -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkingHours:
    """Working days (0 is Monday) and hours in the install's time zone (`schedules.timezone`).
    No per-person time zones (ADR-0054 row 7)."""

    days: tuple[int, ...] = (0, 1, 2, 3, 4)
    start: time = time(8)
    end: time = time(18)
    tz: str = "UTC"

    def outside(self, first: datetime, last: datetime) -> bool:
        """Whether any moment from `first` to `last` falls outside working hours."""
        zone = ZoneInfo(self.tz)
        a, b = first.astimezone(zone), max(first, last).astimezone(zone)
        day = a.date()
        while day <= b.date():
            if day.weekday() not in self.days:
                return True
            opens = datetime.combine(day, self.start, zone)
            closes = datetime.combine(day, self.end, zone)
            # A day the span runs through counts from midnight to midnight.
            lo = a if day == a.date() else datetime.combine(day, time(0), zone)
            hi = b if day == b.date() else datetime.combine(day, time.max, zone)
            if lo < opens or hi > closes:
                return True
            day += timedelta(days=1)
        return False


MIDNIGHT = "24:00"  # the end of the day, as an end time


def hm(t: time) -> str:
    """A working-hours time as the settings store it: "08:00", or "24:00" for midnight."""
    return MIDNIGHT if t == time.max else t.strftime("%H:%M")


def hours(days: Sequence[int], start: str, end: str, tz: str) -> WorkingHours:
    """Working hours from the settings' text ("08:00", "18:00", "24:00"), checked."""
    try:
        s = time.fromisoformat(start)
        e = time.max if end == MIDNIGHT else time.fromisoformat(end)
    except ValueError as exc:
        raise ParamInvalidError("Give working hours as HH:MM") from exc
    picked = tuple(sorted(set(days)))
    if not picked or any(d < 0 or d > 6 for d in picked):
        raise ParamInvalidError("Pick at least one working day")
    if s >= e:
        raise ParamInvalidError("Working hours must end after they start")
    return WorkingHours(picked, s, e, tz)
