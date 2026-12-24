"""`clock.zone` is the one copy of what the Dashboard, Ask, and the alert items each wrote
out, and `times.utc_of` reads a result cell through `times.utc` where the live tail, the
events around a moment, and the admin change view each had their own copy (code health,
2026-12-04)."""

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.core import clock
from app.core.times import utc_of


@pytest.mark.parametrize("name", ["Europe/Berlin", "America/New_York", "UTC"])
def test_a_time_zone_by_its_name(name: str) -> None:
    assert clock.zone(name) == ZoneInfo(name)


@pytest.mark.parametrize("name", [None, "", "Not/AZone", "../etc/passwd", "a\x00b"])
def test_no_name_or_an_unknown_one_is_utc(name: str | None) -> None:
    assert clock.zone(name) == ZoneInfo("UTC")


def test_utc_reads_a_datetime_or_its_text() -> None:
    at = datetime(2026, 11, 5, 20, 3, 35, tzinfo=UTC)
    assert utc_of(at) == at and utc_of(at).tzinfo is UTC
    assert utc_of("2026-11-05T20:03:35+00:00") == at
    assert utc_of("2026-11-05 20:03:35") == at  # no offset: UTC already
    assert utc_of(datetime(2026, 11, 5, 20, 3, 35)) == at
    east = datetime(2026, 11, 5, 22, 3, 35, tzinfo=timezone(timedelta(hours=2)))
    assert utc_of(east) == at and utc_of(east).utcoffset() == timedelta(0)
    assert utc_of("2026-11-05T22:03:35+02:00").hour == 20
    with pytest.raises(ValueError):
        utc_of("yesterday")
