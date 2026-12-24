"""Alert item records (ADR-0037): an item, a line of its history, a mute, and how an item
and its change lines are read from a stored row."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Literal

Kind = Literal["schedule", "rule", "ai_watch", "gap"]


def agent_rule(subject: str, ref_id: str | None) -> str | None:
    """The rule of an agent's item, read from its ref id `<subject>:<what>`. The one reader:
    AI Watch raises by it, and grouping and the rule-change check read it back. None for
    the standing review item (`what` is "agent") and for a ref that is not an agent's."""
    ref = ref_id or ""
    if not subject.startswith("agent:") or not ref.startswith(subject + ":"):
        return None
    what = ref[len(subject) + 1 :]
    if what == "agent":
        return None
    return "agent_busy" if what.startswith("busy:") else "agent_change"


@dataclass(slots=True)
class ItemEvent:
    at: str
    user_id: str | None
    action: str  # close | reopen
    reason: str | None
    note: str | None


@dataclass(slots=True)
class AlertItem:
    item_id: str
    kind: str
    subject: str
    ref_id: str | None
    title: str
    detail: str
    why: str | None
    count: int | None
    sources: list[str]
    owner_id: str | None
    shared: bool
    range_start: str | None
    range_end: str | None
    created_at: str
    state: str  # open | closed
    closed_at: str | None
    closed_by: str | None
    close_reason: str | None
    note: str | None
    resolved: str | None  # the condition ended (a quiet source sending again)
    schedule_id: str | None = None  # the schedule whose run fired, for its rows
    severity: str | None = None  # high | medium, as stored; None for schedules and rules
    # Who and which devices the item is about, from the rows that fired (ADR-0038 row 28).
    people: list[str] = field(default_factory=list)
    devices: list[str] = field(default_factory=list)
    # How many devices and addresses the raise named, when it said (more than `devices`
    # when the list was cut at MAX_NAMES); None for items that never said.
    devices_total: int | None = None
    # What an AI detection matched, when its drill needs it (ADR-0055): the paste sites of
    # a paste-site item (rule 7), or the sensitivity label ids or plugin and agent ids a
    # Copilot item matched (rules 3 and 4); empty for every other item.
    hosts: list[str] = field(default_factory=list)
    # An AI detection's AI usage service, the UTC hour of its hit ("YYYY-MM-DDTHH"), and the
    # Activity rows it is about (ADR-0055 row 4): sessions (rules 5 and 6) or Copilot threads,
    # for its chip, and a Copilot rule's drill. None and empty for every other item.
    service: str | None = None
    hit_hour: str | None = None
    row_keys: list[str] = field(default_factory=list)
    history: list[ItemEvent] = field(default_factory=list)
    # The group (ADR-0043 row 1): one open item per entity, rule, and day; repeats add to
    # `count` and `changes` and move `last_seen`.
    entity: str | None = None
    rule: str | None = None
    day: str | None = None
    last_seen: str | None = None
    changes: list[str] = field(default_factory=list)
    more: int = 0  # changes beyond MAX_CHANGES
    follows: str | None = None  # the closed item this one follows (ADR-0049 3.1)
    # Raised or grown by a rule re-run over reparsed events (D241): late, with the range of
    # those events' times.
    late: bool = False
    late_start: str | None = None
    late_end: str | None = None
    # What this raise did: created the item, or raised its severity. Only these notify
    # (row 4); a repeat that only adds to the count does not.
    fresh: bool = False
    rose: bool = False


@dataclass(slots=True)
class Mute:
    mute_id: str
    kind: str
    subject: str
    title: str
    until: str
    created_by: str | None
    created_at: str
    # When it stopped silencing alerts: ended by hand, or ran out; None while in force.
    ended_at: str | None = None


def item_of(r: sqlite3.Row) -> AlertItem:
    return AlertItem(
        item_id=r["item_id"],
        kind=r["kind"],
        subject=r["subject"],
        ref_id=r["ref_id"],
        title=r["title"],
        detail=r["detail"],
        why=r["why"],
        count=r["count"],
        sources=json.loads(r["sources"] or "[]"),
        owner_id=r["owner_id"],
        shared=bool(r["shared"]),
        range_start=r["range_start"],
        range_end=r["range_end"],
        created_at=r["created_at"],
        state=r["state"],
        closed_at=r["closed_at"],
        closed_by=r["closed_by"],
        close_reason=r["close_reason"],
        note=r["note"],
        resolved=r["resolved"],
        schedule_id=r["run_schedule"],
        severity=r["severity"],
        people=json.loads(r["people"] or "[]"),
        devices=json.loads(r["devices"] or "[]"),
        devices_total=r["devices_total"],
        hosts=json.loads(r["hosts"] or "[]"),
        service=r["service"],
        hit_hour=r["hit_hour"],
        row_keys=json.loads(r["row_keys"] or "[]"),
        entity=r["entity"],
        rule=r["rule"],
        day=r["day"],
        last_seen=r["last_seen"],
        changes=changes_of(r["changes"])[0],
        more=changes_of(r["changes"])[1],
        follows=r["follows"],
        late=bool(r["late"]),
        late_start=r["late_start"],
        late_end=r["late_end"],
    )


def changes_of(raw: str | None) -> tuple[list[str], int]:
    try:
        v = json.loads(raw or "{}")
    except ValueError:
        return [], 0
    return [str(x) for x in v.get("lines", [])], int(v.get("more", 0))
