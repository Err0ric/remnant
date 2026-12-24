"""D221: the Detections headline counts distinct matched events, rule matches second, and
its click-through carries the same source filter the count used. ADR-0058 numbers rows 2
to 4: the counts come from `match_totals`, by level, from `start` up to `next`, and say
"at least" when a rule run kept only part of its matches."""

import json
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.windows import bounds
from app.detect.matches import MAX_STORED_MATCHES, match_totals
from app.meta.db import MetaDB
from app.search import dashboard

NOW = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)
START = NOW - timedelta(days=7)
BEFORE = START - timedelta(days=7)
AT = NOW - timedelta(hours=2)
BUCKETS = [START + timedelta(days=i) for i in range(7)]

# (title, level, event id, event time, source, rule version)
Seen = tuple[str, str, str, datetime | None, str, str]
MATCHES: list[Seen] = [
    ("SSH failed password", "medium", "e1", AT, "lin_auth", "sha-a"),
    ("SSH failed password", "medium", "e2", AT, "lin_auth", "sha-a"),
    ("SSH unknown user", "low", "e1", AT, "lin_auth", "sha-b"),
    ("SSH unknown user", "low", "e3", AT, "bastion_auth", "sha-b"),
]
CONDS = {"sha-a": "message ILIKE '%Failed password%'", "sha-b": "message ILIKE '%invalid user%'"}


def _stamp(at: datetime | None) -> str | None:
    """An event time as the runner stores it (DuckDB's text of a UTC time)."""
    if at is None:
        return None
    text = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")
    return f"{text}+00"


def _lab(
    tmp_path: Path,
    matches: Iterable[Seen],
    counted: dict[str, int] | None = None,
    span: tuple[datetime, datetime] = (BEFORE, NOW),
    read: tuple[str, ...] = ("lin_auth", "bastion_auth", "web"),
) -> MetaDB:
    """One rule per version, one run per rule over `span` that read `read`, and its
    matches. `counted`: a run's own count when it is more than it stored."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    meta = MetaDB(tmp_path / "meta.sqlite")
    rows = list(matches)
    with meta.connect() as con:
        con.execute(
            "INSERT INTO rule_imports VALUES ('imp', '/rules', 'admin', '2026-11-01', 1, 1, 0, 1, 0)"
        )
        for sha in dict.fromkeys(r[5] for r in rows):
            mine = [r for r in rows if r[5] == sha]
            rule, run = f"rule-{sha}", f"run-{sha}"
            con.execute(
                "INSERT INTO rule_versions VALUES (?, ?, ?, 'j.doe', ?, 'stable', 'linux',"
                " NULL, NULL, '[]', 'title: x', 'imp')",
                (sha, rule, mine[0][0], mine[0][1]),
            )
            con.execute(
                "INSERT INTO rules VALUES (?, ?, 'r.yml', 1, 'imp', '2026-11-01')", (rule, sha)
            )
            con.execute(
                "INSERT INTO rule_runs VALUES (?, ?, ?, 'admin', '2026-11-08', ?, ?, 'ok', ?, ?,"
                " 5, ?, NULL)",
                (
                    run, rule, sha, span[0].isoformat(), span[1].isoformat(),
                    (counted or {}).get(sha, len(mine)), len(mine), json.dumps(list(read)),
                ),
            )  # fmt: skip
            con.executemany(
                "INSERT INTO rule_matches VALUES (?, ?, ?, ?)",
                [(run, r[2], _stamp(r[3]), r[4]) for r in mine],
            )
    return meta


def _fake_run(rows: list[list[Any]] | None = None) -> Any:
    """A runner that reads no events: the (event id, person, host) rows it is given."""

    def run(sql: str, sources: list[str], **kw: Any) -> list[list[Any]]:
        return rows or []

    run.since = lambda sql, sources, start, **kw: run(sql, sources, **kw)  # type: ignore[attr-defined]  # the narrowed lookup of the same fake
    return run


def _detect(
    monkeypatch: pytest.MonkeyPatch,
    meta: MetaDB,
    allowed: list[str] | None = None,
    rows: list[list[Any]] | None = None,
) -> dashboard.Detections:
    monkeypatch.setattr(dashboard, "rule_conditions", lambda meta, shas: CONDS)
    out = dashboard._detections(
        _fake_run(rows), meta, allowed, ["lin_auth", "bastion_auth", "web"], START, BEFORE,
        NOW, BUCKETS, {},
    )  # fmt: skip
    assert out is not None
    return out


def test_headline_is_distinct_events_with_rule_matches_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    d = _detect(monkeypatch, _lab(tmp_path, MATCHES))
    assert d.matches.value == 3  # e1, e2, e3
    assert d.matches.extra == 4  # one per rule and event


def test_click_through_keeps_each_rules_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    d = _detect(monkeypatch, _lab(tmp_path, MATCHES))
    assert d.matches.drill is not None
    # Each rule's condition is limited to the sources it matched on, never every source.
    assert "list_contains(['lin_auth'], source_id)" in d.matches.drill
    assert "list_contains(['bastion_auth', 'lin_auth'], source_id)" in d.matches.drill
    assert "'web'" not in d.matches.drill
    by = {s.label: s.drill for s in d.by_rule}
    assert by["SSH failed password"] and "['lin_auth']" in by["SSH failed password"]
    assert by["SSH unknown user"] and "['bastion_auth', 'lin_auth']" in by["SSH unknown user"]
    assert d.hosts.drill and "list_contains(['lin_auth'], source_id)" in d.hosts.drill
    host = "coalesce(nullif(device_hostname, ''), nullif(dst_endpoint_hostname, ''))"
    assert d.hosts.drill.startswith(f"SELECT {host} AS host, count(*) AS events\n")


def test_involved_rows_say_how_many_rules_and_the_last_match(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ADR-0052 (DESIGN.md 6.3, Detections): the table of hosts and people involved shows
    matches, the rules that matched them, and when the last match was."""
    later = AT + timedelta(minutes=30)
    matches: list[Seen] = [
        ("SSH failed password", "medium", "e1", AT, "lin_auth", "sha-a"),
        ("SSH failed password", "medium", "e2", later, "lin_auth", "sha-a"),
        ("SSH unknown user", "low", "e1", AT, "lin_auth", "sha-b"),
        ("SSH unknown user", "low", "e3", AT, "bastion_auth", "sha-b"),
    ]
    # event id, who, host
    who = [["e1", "alice", "web-01"], ["e2", "alice", "web-01"], ["e3", None, "bastion"]]
    d = _detect(monkeypatch, _lab(tmp_path, matches), rows=who)
    rows = {(r.kind, r.label): r for r in d.involved}
    web = rows[("host", "web-01")]
    # e1 matched two rules and e2 one: three matches from two rules, the last at `later`.
    assert (web.count, web.rules, web.last) == (3, 2, later.isoformat())
    alice = rows[("user", "alice")]
    assert (alice.count, alice.rules, alice.last) == (3, 2, later.isoformat())
    bastion = rows[("host", "bastion")]
    assert (bastion.count, bastion.rules, bastion.last) == (1, 1, AT.isoformat())
    # Each rule's row names the rule, so its name can open Alerts > Rules on it.
    assert {s.label for s in d.by_rule} == {"SSH failed password", "SSH unknown user"}


# --- the true count (fixes of 2026-12-05): no number is taken from a cut list -------------


def _one_rule(matches: list[tuple[str, str, datetime]]) -> list[Seen]:
    """(event id, source, event time) as matches of one medium rule."""
    return [("SSH failed password", "medium", e, t, s, "sha-a") for e, s, t in matches]


def test_counts_hold_above_5000_matches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """3,000 matches in the window and 3,000 in the window before read 3,000 and 3,000:
    the list was cut at 5,000 for both together, so the window before read 2,000."""
    old = [(f"p{i}", "lin_auth", START - timedelta(days=1)) for i in range(3000)]
    new = [(f"n{i}", "lin_auth", AT) for i in range(3000)]
    d = _detect(monkeypatch, _lab(tmp_path, _one_rule(old + new)))
    assert (d.matches.value, d.matches.before, d.matches.extra) == (3000, 3000, 3000)
    assert sum(d.by_rule[0].counts) == 3000


def test_a_viewer_with_few_sources_gets_their_own_counts_whatever_other_sources_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The source filter comes before any limit: the install's newest 20,000 match rows
    were read first, so a viewer of one quiet source saw none of its matches."""
    mine = [(f"m{i}", "lin_auth", AT) for i in range(10)]
    theirs = [(f"t{i}", "web", AT) for i in range(20_001)]
    meta = _lab(tmp_path, _one_rule(mine + theirs))
    assert _detect(monkeypatch, meta, ["lin_auth"]).matches.value == 10
    assert _detect(monkeypatch, meta, None).matches.value == 20_011


def test_an_event_matched_by_high_and_critical_counts_once_under_critical(
    tmp_path: Path,
) -> None:
    meta = _lab(
        tmp_path,
        [
            ("Admin share opened", "high", "e1", AT, "lin_auth", "sha-h"),
            ("Admin share opened", "high", "e2", AT, "lin_auth", "sha-h"),
            ("Credential dump", "critical", "e1", AT, "lin_auth", "sha-c"),
        ],
    )
    t = match_totals(meta, None, START, NOW, BUCKETS)
    assert (t.events, t.matches, t.rules) == (2, 3, 2)
    assert t.by_top_level == {
        "critical": 1, "high": 1, "medium": 0, "low": 0, "informational": 0, "none": 0,
    }  # fmt: skip


def test_a_rule_with_no_level_counts_under_no_level_and_the_six_sum_to_the_total(
    tmp_path: Path,
) -> None:
    meta = _lab(
        tmp_path,
        [
            ("No level given", "", "e1", AT, "lin_auth", "sha-n"),
            ("Another word", "urgent", "e2", AT, "lin_auth", "sha-u"),
            ("No level given", "", "e3", AT, "lin_auth", "sha-n"),
            ("Low one", "low", "e3", AT, "lin_auth", "sha-l"),
            ("Info one", "Informational", "e4", AT, "lin_auth", "sha-i"),
        ],
    )
    t = match_totals(meta, None, START, NOW, BUCKETS)
    assert t.by_top_level["none"] == 2  # e1, e2; e3 is under low
    assert (t.by_top_level["low"], t.by_top_level["informational"]) == (1, 1)
    assert sum(t.by_top_level.values()) == t.events == 4


def test_a_match_with_no_event_time_is_undated_and_in_no_window(tmp_path: Path) -> None:
    meta = _lab(
        tmp_path,
        [
            ("SSH failed password", "medium", "e1", AT, "lin_auth", "sha-a"),
            ("SSH failed password", "medium", "e2", None, "lin_auth", "sha-a"),
        ],
        span=(START, NOW),
    )
    now = match_totals(meta, None, START, NOW, BUCKETS)
    assert (now.events, now.matches, now.undated) == (1, 1, 1)
    assert "e2" not in {m.event_id for m, _ in now.rows}
    # A range the run did not reach holds none of its matches, dated or not.
    before = match_totals(meta, None, BEFORE, START, [BEFORE])
    assert (before.events, before.undated) == (0, 0)
    # A viewer who cannot read the match's source is not told about it.
    assert match_totals(meta, ["web"], START, NOW, BUCKETS).undated == 0


def test_a_run_that_stored_fewer_than_it_counted_sets_capped(tmp_path: Path) -> None:
    """A run stores its first 1,000 matches (`MAX_STORED_MATCHES`): its own count is more,
    so every count over a range it reaches is a lower bound (ADR-0058 question 17). The
    rule is named, once however many of its runs were cut."""
    rows = _one_rule([(f"e{i}", "lin_auth", AT) for i in range(3)])
    rows += [("SSH unknown user", "low", "e9", AT, "lin_auth", "sha-b")]
    meta = _lab(tmp_path, rows, counted={"sha-a": 1500}, span=(START, NOW), read=("lin_auth",))
    with meta.connect() as con:  # a second cut run of the same rule
        con.execute(
            "INSERT INTO rule_runs SELECT 'run-2', rule_id, sha256, started_by, started_at,"
            " range_start, range_end, status, match_count, matches_stored, elapsed_ms,"
            " sources_in_scope, error FROM rule_runs WHERE run_id = 'run-sha-a'"
        )
    assert match_totals(meta, None, START, NOW, BUCKETS).capped == ["SSH failed password"]
    assert match_totals(meta, ["lin_auth", "web"], START, NOW, BUCKETS).capped
    # Not for a range the run did not reach, nor for a viewer of none of its sources.
    assert match_totals(meta, None, BEFORE, START, [BEFORE]).capped == []
    assert match_totals(meta, ["web"], START, NOW, BUCKETS).capped == []
    whole = _lab(tmp_path / "whole", rows, span=(START, NOW))
    assert match_totals(whole, None, START, NOW, BUCKETS).capped == []


def test_the_dashboard_says_capped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rows = _one_rule([("e1", "lin_auth", AT)])
    capped = _detect(monkeypatch, _lab(tmp_path, rows, counted={"sha-a": 1200})).capped
    assert capped == ["SSH failed password"]
    assert _detect(monkeypatch, _lab(tmp_path / "all", rows)).capped == []


def test_a_cut_run_in_the_window_before_only_says_so_for_the_window_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The change pills compare against the window before: a cut run there makes it an
    undercount, so the answer names that rule for the window before, not for this one."""
    rows = _one_rule([("e1", "lin_auth", START - timedelta(days=1))])
    d = _detect(monkeypatch, _lab(tmp_path, rows, counted={"sha-a": 1200}, span=(BEFORE, START)))
    assert (d.capped, d.capped_before) == ([], ["SSH failed password"])
    assert d.kept_per_run == MAX_STORED_MATCHES == 1_000


def test_a_match_at_next_belongs_to_the_next_range(tmp_path: Path) -> None:
    """`start <= event time < next`, compared as times: the window before ends where the
    window starts, and a stored fraction of a second is not cut to the whole second."""
    meta = _lab(
        tmp_path,
        _one_rule(
            [
                ("at-start", "lin_auth", START),
                ("just-before", "lin_auth", START - timedelta(milliseconds=500)),
                ("at-now", "lin_auth", NOW),
                ("just-before-now", "lin_auth", NOW - timedelta(microseconds=1)),
            ]
        ),
    )
    window = match_totals(meta, None, START, NOW, BUCKETS)
    before = match_totals(meta, None, BEFORE, START, [BEFORE])
    assert {m.event_id for m, _ in window.rows} == {"at-start", "just-before-now"}
    assert {m.event_id for m, _ in before.rows} == {"just-before"}
    # The last bucket holds what is left of the range.
    assert window.by_rule["SSH failed password"] == [1, 0, 0, 0, 0, 0, 1]


def test_the_chart_totals_equal_the_kpi(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The card's numbers and its chart come from one count, so they cannot disagree."""
    days = [START + timedelta(days=i, hours=3) for i in range(7)]
    matches: list[Seen] = [
        ("SSH failed password", "medium", f"a{i}", t, "lin_auth", "sha-a")
        for i, t in enumerate(days)
    ]
    matches += [("SSH unknown user", "high", f"a{i}", days[i], "lin_auth", "sha-b") for i in (1, 4)]
    matches += [("Sudo to root", "", "s1", days[6], "bastion_auth", "sha-c")]
    d = _detect(monkeypatch, _lab(tmp_path, matches))
    assert d.matches.extra == sum(sum(s.counts) for s in d.by_rule) == 10
    assert d.matches.value == sum(d.by_top_level.values()) == 8
    assert (d.by_top_level["high"], d.by_top_level["medium"], d.by_top_level["none"]) == (2, 5, 1)
    assert d.rules_matched.value == len(d.by_rule) == 3
    assert (d.undated, d.capped) == (0, [])


def test_a_match_late_on_a_day_of_25_hours_is_charted_on_that_day(tmp_path: Path) -> None:
    """The viewer's days are the buckets (`bounds`): November 1, 2026 in New York has 25
    hours, so a match at 11:30 PM that day is on it, not on November 2."""
    now = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
    start, _, buckets = bounds("7d", now, "America/New_York")
    late = datetime(2026, 11, 2, 4, 30, tzinfo=UTC)  # 11:30 PM EST on November 1
    meta = _lab(tmp_path, _one_rule([("e1", "lin_auth", late)]), span=(start, now))
    t = match_totals(meta, None, start, now, buckets)
    assert t.by_rule["SSH failed password"] == [0, 0, 0, 1, 0, 0, 0]
