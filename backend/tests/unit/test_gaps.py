"""F55: a source that stops sending for hours is called out, with or without history."""

from datetime import UTC, datetime, timedelta

import pytest

from app.search.gaps import find_gaps

START = datetime(2026, 10, 22, 0, tzinfo=UTC)
HOURS = [START + timedelta(hours=i) for i in range(24)]


def test_five_empty_hours_while_others_flow_is_one_gap() -> None:
    """The F55 case: paloalto_fw sent nothing 09:00 to 14:00 UTC."""
    counts = [40] * 24
    counts[9:14] = [0] * 5
    (gap,) = find_gaps(counts, HOURS, others=[100] * 24)
    assert (gap.start, gap.end, gap.hours) == (
        "2026-10-22T09:00:00+00:00",
        "2026-10-22T14:00:00+00:00",
        5,
    )
    assert gap.others_flowing and not gap.ongoing


def test_silence_until_now_is_ongoing() -> None:
    counts = [40] * 20 + [0, 0, 0, 0]
    (gap,) = find_gaps(counts, HOURS, others=[0] * 24)
    assert gap.ongoing and gap.end is None and gap.hours == 4
    assert not gap.others_flowing  # nothing else flowed either: say only the gap


def test_one_empty_hour_and_bursty_sources_are_not_gaps() -> None:
    one = [40] * 24
    one[5] = 0
    assert find_gaps(one, HOURS) == []
    bursty = [0, 0, 5, 0, 0, 0, 3, 0, 0, 0, 0, 9] * 2  # sends in a third of hours
    assert find_gaps(bursty, HOURS) == []


def test_the_current_hour_alone_is_never_a_gap() -> None:
    counts = [40] * 23 + [0]
    assert find_gaps(counts, HOURS) == []


def test_a_new_source_with_little_history_is_not_judged() -> None:
    counts = [0] * 18 + [10, 10, 10, 0, 0, 5]
    assert find_gaps(counts, HOURS) == []


# --- a past range: `closed` (every hour complete) and `around` (ADR-0058 numbers row 13) ---


def _counts(*runs: tuple[int, int]) -> list[int]:
    """Hourly counts from (events per hour, hours) runs, oldest first."""
    return [n for n, k in runs for _ in range(k)]


def _found(counts: list[int], **how: bool) -> list[tuple[int, int, bool, bool]]:
    """Each gap as (index of its first hour, hours, ongoing, judged)."""
    hours = [START + timedelta(hours=i) for i in range(len(counts))]
    index = {h.isoformat(): i for i, h in enumerate(hours)}
    return [(index[g.start], g.hours, g.ongoing, g.judged) for g in find_gaps(counts, hours, **how)]


MONTH_OF_SILENCES = _counts((5, 100), (0, 90), (5, 150), (0, 90), (5, 150), (0, 90), (5, 74))
TWO_ON_ONE_DAY = _counts((5, 6), (0, 5), (5, 3), (0, 5), (5, 4), (5, 1))  # the last is filling
AROUND = [
    (
        "three 90-hour silences in a month are all listed",
        MONTH_OF_SILENCES,  # 744 hours; 474 of the 654 others sent (72%) for each
        {"closed": True, "around": True},
        [(100, 90, False, True), (340, 90, False, True), (580, 90, False, True)],
    ),
    (
        "two 5-hour silences on one day are both listed",
        TWO_ON_ONE_DAY,  # 13 of the 18 other complete hours sent (72%) for each
        {"around": True},
        [(6, 5, False, True), (14, 5, False, True)],
    ),
    (
        "silent 90, sending 4, silent 90: both listed, the second judged past the first",
        _counts((5, 30), (0, 90), (5, 4), (0, 90), (5, 30)),
        {"closed": True, "around": True},
        [(30, 90, False, True), (124, 90, False, True)],
    ),
    (
        "a silence from before what is read is judged on the hours after it",
        _counts((0, 20), (5, 40)),
        {"closed": True, "around": True},
        [(0, 20, False, True)],
    ),
    (
        "the hours after are judged too: a source mostly silent after it has no gap",
        _counts((0, 20), (5, 4), (0, 20)),
        {"closed": True, "around": True},
        [],
    ),
    (
        "fewer than 6 hours on both sides is listed as not judged",
        _counts((5, 3), (0, 10), (5, 4)),
        {"closed": True, "around": True},
        [(3, 10, False, False)],
    ),
    (
        "a source that sends in half its hours has no gap",
        _counts(*[(5, 2), (0, 2)] * 50),
        {"closed": True, "around": True},
        [],
    ),
    (
        "closed: a silence up to the last hour read is ongoing, with no filling hour added",
        _counts((5, 30), (0, 3)),
        {"closed": True, "around": True},
        [(30, 3, True, True)],
    ),
    (
        "closed: the last hour is one of the hours a silence is judged on",
        _counts((0, 10), (5, 6)),
        {"closed": True, "around": True},
        [(0, 10, False, True)],
    ),
    (
        "not closed: the last hour is still filling and is not judged on",
        _counts((0, 10), (5, 6)),
        {"around": True},
        [(0, 10, False, False)],
    ),
    (
        "closed with the share rule: the last hour is one of the other hours",
        _counts((5, 5), (0, 2), (5, 1)),
        {"closed": True},
        [(5, 2, False, True)],
    ),
    (
        "not closed with the share rule: 5 other complete hours are too few",
        _counts((5, 5), (0, 2), (5, 1)),
        {},
        [],
    ),
]


@pytest.mark.parametrize(
    ("counts", "how", "expected"), [c[1:] for c in AROUND], ids=[c[0] for c in AROUND]
)
def test_gaps_over_a_past_range(
    counts: list[int], how: dict[str, bool], expected: list[tuple[int, int, bool, bool]]
) -> None:
    assert _found(counts, **how) == expected


def test_health_gaps_are_unchanged_without_around() -> None:
    """Health's own call keeps the share rule over its window (ADR-0034 row 14): silences
    count against each other there, and every gap it lists is judged."""
    assert _found(TWO_ON_ONE_DAY) == []
    assert _found(MONTH_OF_SILENCES, closed=True) == []
    one = [40] * 24
    one[9:14] = [0] * 5
    assert _found(one) == [(9, 5, False, True)]
    assert _found([40] * 20 + [0] * 4) == [(20, 4, True, True)]
