"""The flag rules of AI usage (ADR-0054 rows 5 to 7, D283), one test group per rule."""

from datetime import UTC, datetime, time, timedelta

import pytest

from app.ai import flags
from app.core.errors import ParamInvalidError

T0 = datetime(2026, 11, 2, 12, tzinfo=UTC)  # a Monday


def test_points_and_score() -> None:
    assert flags.score([]) == 0
    assert flags.score(["not_approved", "new_mcp", "first_seen", "volume_outlier"]) == 11
    assert flags.score(["unreviewed", "after_hours"]) == 3
    # Shown chips that are not scored add nothing; a flag twice counts once.
    assert flags.score(["personal_account", "blocked", "after_hours", "after_hours"]) == 1
    assert max(flags.POINTS.values()) == flags.POINTS["not_approved"] == 4
    assert set(flags.LABELS) == set(flags.POINTS)


def test_approval_from_status() -> None:
    assert flags.approval("not_approved") == "not_approved"
    assert flags.approval("unreviewed") == "unreviewed"
    assert flags.approval("approved") is None


def test_first_ever_takes_the_earliest_of_index_and_rows() -> None:
    index = {"service:chatgpt": T0 - timedelta(days=40)}
    assert flags.first_ever(index, "service:chatgpt", T0) == T0 - timedelta(days=40)
    assert flags.first_ever({}, "service:chatgpt", T0, None, T0 - timedelta(hours=1)) == (
        T0 - timedelta(hours=1)
    )
    assert flags.first_ever({}, "mcp:github") is None


def test_is_new_inside_the_window_only() -> None:
    assert flags.is_new(T0, T0)
    assert not flags.is_new(T0 - timedelta(seconds=1), T0)
    assert not flags.is_new(None, T0)


def test_new_mcp_uses_the_index() -> None:
    seen = {"github": T0 + timedelta(hours=1), "jira": T0 + timedelta(hours=2)}
    # jira was seen on a closed day long before: not new, though first in the rows read.
    index = {"mcp:jira": T0 - timedelta(days=90)}
    assert flags.new_mcp(index, seen, T0) == {"github"}


@pytest.mark.parametrize(
    ("day", "earlier", "fires"),
    [
        (61, [20] * 7, True),  # over 3 times a median of 20, at least 20
        (60, [20] * 7, False),  # exactly 3 times: not over
        (61, [20] * 6, False),  # 6 earlier active days: too few (owner, 2026-11-21)
        (61, [20] * 6 + [0] * 20, False),  # empty days are not active days
        (19, [1] * 10, False),  # under 20 events never fires
        (40, [1, 1, 1, 1, 1, 100, 100, 100], True),  # median of the active days, 1
    ],
)
def test_volume_outlier(day: int, earlier: list[int], fires: bool) -> None:
    assert flags.volume_outlier(day, earlier) is fires


def test_busy_hour_kept_as_it_was() -> None:
    assert flags.busy_hour(5, 16)
    assert not flags.busy_hour(5, 15)
    assert not flags.busy_hour(4, 100)  # a usual busiest hour under 5 never fires
    assert not flags.busy_hour(None, 100)
    assert not flags.busy_hour(10, None)


def test_after_hours_default_week() -> None:
    w = flags.WorkingHours()
    monday_9 = datetime(2026, 11, 2, 9, tzinfo=UTC)
    assert not w.outside(monday_9, monday_9 + timedelta(hours=8, minutes=59))
    assert not w.outside(monday_9, monday_9 + timedelta(hours=9))  # 18:00 sharp is inside
    assert w.outside(monday_9, monday_9 + timedelta(hours=9, seconds=1))
    assert w.outside(monday_9 - timedelta(hours=2), monday_9)  # starts at 07:00
    saturday = datetime(2026, 11, 7, 11, tzinfo=UTC)
    assert w.outside(saturday, saturday + timedelta(minutes=5))
    # Inside hours at both ends, but across the night between.
    assert w.outside(datetime(2026, 11, 2, 17, tzinfo=UTC), datetime(2026, 11, 3, 9, tzinfo=UTC))


def test_after_hours_with_midnight_ends() -> None:
    always = flags.hours(list(range(7)), "00:00", "24:00", "UTC")
    assert flags.hm(always.end) == "24:00"
    late = datetime(2026, 11, 2, 23, 59, 30, tzinfo=UTC)
    assert not always.outside(late, late + timedelta(days=2))  # across two midnights
    weekdays = flags.hours([0, 1, 2, 3, 4], "00:00", "24:00", "UTC")
    assert weekdays.outside(late, late + timedelta(days=6))  # runs through Saturday


def test_after_hours_in_the_install_zone() -> None:
    w = flags.WorkingHours(tz="America/New_York")
    # 13:00 UTC is 08:00 in New York on 2 November 2026 (EST).
    assert not w.outside(
        datetime(2026, 11, 2, 13, tzinfo=UTC), datetime(2026, 11, 2, 14, tzinfo=UTC)
    )
    assert w.outside(datetime(2026, 11, 2, 12, tzinfo=UTC), datetime(2026, 11, 2, 14, tzinfo=UTC))


def test_hours_from_settings_are_checked() -> None:
    w = flags.hours([4, 0, 0], "07:30", "16:00", "UTC")
    assert w.days == (0, 4) and w.start == time(7, 30) and w.end == time(16)
    for bad in (([], "08:00", "18:00"), ([7], "08:00", "18:00"), ([0], "18:00", "08:00"),
                ([0], "8am", "18:00")):  # fmt: skip
        with pytest.raises(ParamInvalidError):
            flags.hours(*bad, "UTC")
