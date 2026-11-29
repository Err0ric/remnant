"""`-n auto` on the build Mac stays inside its memory (owner, 2026-11-27)."""

import pytest

from tests.conftest import GB, auto_workers


@pytest.mark.parametrize(
    ("platform", "cpus", "gb", "want"),
    [
        ("darwin", 12, 18, 9),  # the build Mac: memory decides
        ("darwin", 8, 64, 8),  # never more than the CPUs
        ("darwin", 8, 2, 2),  # never fewer than two
        ("linux", 4, 16, None),  # CI keeps xdist's own count
    ],
)
def test_workers_follow_memory_on_a_mac_only(
    platform: str, cpus: int, gb: int, want: int | None
) -> None:
    assert auto_workers(platform, cpus, gb * GB) == want
