"""The Monthly report's month (ADR-0058 decision rows 2 and 19, question 18): one calendar
month in the install's zone as `start <= t < next`, whole-hour zones only, and the hour
from which last month's report can be made."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.core.errors import ReportZoneError
from app.search.report import month, opens_at

US = timedelta(microseconds=1)


def test_february_ends_on_its_last_day() -> None:
    feb = month("UTC", 2027, 2)
    assert (feb.start, feb.next) == (
        datetime(2027, 2, 1, tzinfo=UTC),
        datetime(2027, 3, 1, tzinfo=UTC),
    )
    assert feb.end == datetime(2027, 2, 28, 23, 59, 59, 999_999, tzinfo=UTC)
    assert month("UTC", 2028, 2).end.day == 29  # a leap year
    december = month("UTC", 2026, 12)
    assert december.next == datetime(2027, 1, 1, tzinfo=UTC) == month("UTC", 2027, 1).start


@pytest.mark.parametrize(
    ("tz", "year", "number", "start_utc", "next_utc"),
    [
        # Clocks go forward on March 8: the month is an hour short of 31 days.
        ("America/New_York", 2026, 3, datetime(2026, 3, 1, 5), datetime(2026, 4, 1, 4)),
        # Clocks go back on October 25: an hour more than 31 days.
        ("Europe/Berlin", 2026, 10, datetime(2026, 9, 30, 22), datetime(2026, 10, 31, 23)),
    ],
)
def test_a_month_across_a_clock_change_runs_from_midnight_to_midnight(
    tz: str, year: int, number: int, start_utc: datetime, next_utc: datetime
) -> None:
    m = month(tz, year, number)
    assert m.start.astimezone(UTC) == start_utc.replace(tzinfo=UTC)
    assert m.next.astimezone(UTC) == next_utc.replace(tzinfo=UTC)
    assert m.end.astimezone(UTC) == next_utc.replace(tzinfo=UTC) - US
    # Each bound is midnight on a first day in the install's zone, as the zone has it.
    for bound in (m.start, m.next):
        assert bound.tzinfo == ZoneInfo(tz)
        assert (bound.day, bound.hour, bound.minute) == (1, 0, 0)


def test_midnight_on_the_first_belongs_to_the_new_month_only() -> None:
    october, november = month("Europe/Berlin", 2026, 10), month("Europe/Berlin", 2026, 11)
    first = november.start
    assert october.next == first and october.end == first - US
    assert november.holds(first) and not october.holds(first)
    assert october.holds(october.end) and not november.holds(october.end)
    assert october.holds(october.start) and not october.holds(october.start - US)
    # The same instant written in UTC is the same answer.
    assert november.holds(first.astimezone(UTC)) and not october.holds(first.astimezone(UTC))


@pytest.mark.parametrize("tz", ["Asia/Kolkata", "Asia/Kathmandu", "Australia/Adelaide"])
def test_a_zone_off_the_hour_is_refused(tz: str) -> None:
    with pytest.raises(ReportZoneError, match="Monthly reports need a time zone on the hour"):
        month(tz, 2026, 10)


def test_last_month_opens_40_hours_after_it_ends_at_four_on_the_second() -> None:
    assert opens_at(month("UTC", 2026, 10)) == datetime(2026, 11, 2, 16, tzinfo=UTC)
    berlin = opens_at(month("Europe/Berlin", 2026, 10))
    assert (berlin.day, berlin.hour, berlin.utcoffset()) == (2, 16, timedelta(hours=1))
    # Clocks go back in New York on November 1: still the 2nd at 16:00 there.
    ny = opens_at(month("America/New_York", 2026, 10))
    assert ny.astimezone(UTC) == datetime(2026, 11, 2, 21, tzinfo=UTC)
