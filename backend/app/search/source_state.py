"""One state per source for Health and the Dashboard footer (handoff item 4).

Both pages read it from GET /api/overview, so "N of M healthy", the quiet list, and the
longest wait are counted once, here. Quiet is not healthy. The built-in `server_events`
records only when someone uses or probes the server (sign-ins, changes, refusals), so a
quiet night is expected: it is never called quiet and never the longest wait; its errors
still count.

An admin may also mark a push source "Quiet is normal for up to N days" (D260): while its
newest event is inside those days (`quiet_ok`), no events in 24 hours and gap hours are not a
problem and it counts as healthy ("idle" when it is silent now). Errors (a listener that is
down, a full spool), reading problems, refused records, and an alert someone set up (a
firing quiet alert, an open gap alert) still count. Past N days, or never sent, it is quiet.

A source whose every file another source reads (one reader per file, SPEC 3.5) stores
nothing by design: it is "shared", neither healthy nor a problem, and left out of the count
("1 of 8") as it is out of the problems; the summary says how many there are.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from app.alerts.quiet import Watch

Condition = Literal["healthy", "quiet", "gap", "attention", "error", "paused", "shared"]
# A source problem as every page draws it: unhealthy (drawn in --danger on Health: an error,
# or a quiet watch firing with gap hours on the chart) or needs attention (anything else that
# is not healthy or paused, a source that is only quiet among them). None: not a problem.
Problem = Literal["unhealthy", "attention"]
BEHIND_S = 3600  # reading more than this far behind needs attention (as Health showed)


@dataclass(frozen=True, slots=True)
class SourceInput:
    source_id: str
    state: str  # waiting | reading | error | disabled
    last_event_at: str | None = None  # last received: the longest wait
    newest_event_at: str | None = None  # newest dated event: how long it has been quiet
    total_24h: int = 0
    gaps: int = 0  # gaps in the 24 hours
    ongoing_gap: bool = False
    quiet_since: str | None = None  # the quiet watch is firing
    gap_alert: str | None = None  # an open source gap alert
    quiet_expected: bool = False
    # Marked "Quiet is normal" and its newest event is inside that period (D260).
    quiet_ok: bool = False
    # Reading problems (warnings, retries, a time offset, far behind): needs attention.
    reading_issue: bool = False
    records_skipped: int = 0
    files_waiting: int = 0
    read_by: str | None = None  # every file it lists is read by this other source


@dataclass(frozen=True, slots=True)
class Wait:
    source_id: str
    # Quiet: the newest dated event; the longest wait: last received. None: never sent.
    last_event_at: str | None


@dataclass(frozen=True, slots=True)
class SourceSummary:
    total: int  # every source; a paused one counts in the total but is never healthy
    healthy: int
    quiet: list[Wait] = field(default_factory=list)  # longest quiet first
    gaps: int = 0  # gaps in 24 hours on sources that are not quiet
    longest_wait: Wait | None = None  # over sources that are not quiet
    idle: int = 0  # healthy sources silent inside their "Quiet is normal" days (D260)
    shared: int = 0  # sources whose every file another source reads: not in the total


def condition(s: SourceInput) -> Condition:
    if s.state == "disabled":
        return "paused"
    if s.state == "error":
        return "error"
    if s.state == "waiting":
        return "attention"  # not read yet
    if s.read_by:
        return "shared"  # stores nothing by design: another source reads its files
    silent = (s.ongoing_gap or s.total_24h == 0) and not s.quiet_ok
    if not s.quiet_expected and (s.quiet_since or s.gap_alert or silent):
        return "quiet"
    if s.reading_issue or s.records_skipped or s.files_waiting:
        return "attention"
    if s.gaps and not s.quiet_expected and not s.quiet_ok:
        return "gap"
    return "healthy"


def idle(s: SourceInput, c: Condition) -> bool:
    """Healthy and silent now, inside its "Quiet is normal" days: Health says "Idle"."""
    return c == "healthy" and s.quiet_ok and (s.ongoing_gap or s.total_24h == 0)


def needing_attention(conditions: Iterable[Condition]) -> int:
    """How many sources have something wrong: every condition but healthy and paused. A
    source someone paused on purpose is not a problem to flag (the rail's Health dot)."""
    return sum(1 for c in conditions if c not in ("healthy", "paused", "shared"))


def problem(c: Condition, quiet_firing: bool, gap_hours: bool) -> Problem | None:
    """The one definition of a source problem (fix list 2026-11-16 item 12): Health's rows,
    its Sources tab count, the rail's Health dot, and its color all read it. Unhealthy is
    exactly what Health draws in the danger color: an error, or a firing quiet watch with
    gap hours in the 24 hours shown (`gap_hours`). A source only quiet (no gap hours) is
    drawn greyed, so it needs attention. A source marked "Quiet is normal" inside its days
    (D260, D262) is healthy, so never one."""
    if c in ("healthy", "paused", "shared"):
        return None
    if c == "error" or (c == "quiet" and quiet_firing and gap_hours):
        return "unhealthy"
    return "attention"


def _quiet_from(s: SourceInput) -> str | None:
    """What "quiet 2 d" counts from: the newest dated event, else the last received."""
    return s.newest_event_at or s.last_event_at


def assess(sources: list[SourceInput]) -> tuple[dict[str, Condition], SourceSummary]:
    """Each source's condition, and the one summary both pages print."""
    conditions = {s.source_id: condition(s) for s in sources}
    on = [s for s in sources if conditions[s.source_id] not in ("paused", "shared")]
    shared = sum(1 for c in conditions.values() if c == "shared")
    oldest_first = sorted(on, key=lambda s: s.last_event_at or "")
    quiet = [
        Wait(s.source_id, _quiet_from(s))
        for s in sorted(on, key=lambda s: _quiet_from(s) or "")
        if conditions[s.source_id] == "quiet"
    ]
    waits = [
        s
        for s in oldest_first
        if s.last_event_at
        and conditions[s.source_id] != "quiet"
        and not (s.quiet_expected or s.quiet_ok)
    ]
    summary = SourceSummary(
        total=len(sources) - shared,  # paused in the total, as before; shared not
        healthy=sum(1 for s in on if conditions[s.source_id] == "healthy"),
        quiet=quiet,
        gaps=sum(
            s.gaps
            for s in on
            if conditions[s.source_id] != "quiet" and not (s.quiet_expected or s.quiet_ok)
        ),
        longest_wait=Wait(waits[0].source_id, waits[0].last_event_at) if waits else None,
        idle=sum(1 for s in on if idle(s, conditions[s.source_id])),
        shared=shared,
    )
    return conditions, summary


def summarize(
    data: dict[str, Any], watches: Iterable[Watch], gaps: dict[str, tuple[str, str]]
) -> SourceSummary:
    """The Overview as sent (`data`, its `asdict`), each source given in place its quiet
    watch, open gap alert, condition, and problem; and the "N of M healthy" summary. One
    assembly for GET /api/overview, the rail's Health count, and the monthly report."""
    quiet = {w.source_id: w.quiet_since for w in watches if w.state == "quiet"}
    for s in data["sources"]:
        s["quiet_since"] = quiet.get(s["source_id"])
        gap = gaps.get(s["source_id"])
        last = s.get("last_event_at")
        if gap is not None and (last is None or _instant(last) <= _instant(gap[1])):
            s["gap_alert"] = gap[0]
    volume = {v["source_id"]: v for v in data["volume"]}
    inputs = {s["source_id"]: _input(s, volume.get(s["source_id"])) for s in data["sources"]}
    conditions, summary = assess(list(inputs.values()))
    for s in data["sources"]:
        s["condition"] = conditions[s["source_id"]]
        s["idle"] = idle(inputs[s["source_id"]], s["condition"])
        i = inputs[s["source_id"]]
        # Gap hours as Health draws them: none for a source inside "Quiet is normal".
        s["problem"] = problem(s["condition"], bool(i.quiet_since), bool(i.gaps) and not i.quiet_ok)
        s.pop("reading_issue", None)
    return summary


def _input(s: dict[str, Any], v: dict[str, Any] | None) -> SourceInput:
    gaps = (v or {}).get("gaps") or []
    return SourceInput(
        source_id=s["source_id"],
        state=s["state"],
        last_event_at=s.get("last_event_at"),
        newest_event_at=s.get("newest_event_at"),
        total_24h=int((v or {}).get("total") or 0),
        gaps=len(gaps),
        ongoing_gap=any(g.get("ongoing") for g in gaps),
        quiet_since=s.get("quiet_since"),
        gap_alert=s.get("gap_alert"),
        quiet_expected=bool(s.get("quiet_expected")),
        quiet_ok=bool(s.get("quiet_ok")),
        reading_issue=bool(s.get("reading_issue")),
        records_skipped=int(s.get("records_skipped") or 0),
        files_waiting=int(s.get("files_waiting") or 0),
        read_by=s.get("read_by"),
    )


def _instant(iso: str) -> datetime:
    when = datetime.fromisoformat(iso)
    return when if when.tzinfo else when.replace(tzinfo=UTC)
