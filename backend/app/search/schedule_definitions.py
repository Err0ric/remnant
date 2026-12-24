"""What a schedule and one of its runs are, as the `schedules` and `schedule_runs` tables
keep them (SPEC 5.5), and schedule definitions: making, changing, listing, and deleting
schedules, their alert targets, and the owner a schedule runs as. Running them is
`ScheduleService` (search/schedules.py), which extends the class here.
"""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from app.alerts.dispatch import AlertDispatcher
from app.alerts.items import AlertItems
from app.alerts.stops import DetectionStops
from app.auth.users import LOCAL_USER, User, UserStore
from app.core import clock
from app.core.config import SchedulesConfig
from app.core.errors import ConflictError, NotFoundError, ParamInvalidError
from app.core.ids import new_id
from app.detect.runner import RuleRunner
from app.detect.store import RuleStore
from app.engine.duckdb import QueryEngine
from app.engine.views import permitted_sources, scope_sources
from app.meta.audit import AuditLog
from app.meta.db import MetaDB
from app.search.cron import PRESETS, Cron
from app.search.dashboards import PanelView
from app.search.params import bind
from app.search.saved import SavedSearch, SavedSearchStore

Kind = Literal["search", "rule"]
ThresholdKind = Literal["above", "below", "change_pct"]
PanelWidth = Literal["third", "half", "full"]
# The number on a Dashboard panel (ADR-0034 row 1): row count, or a value of one column
# over the whole result.
HeadlineKind = Literal["rows", "sum", "distinct", "first"]

# The reason stored when someone pauses a schedule themselves; any other reason is a pause
# the system made (D236), which is what the Dashboard reports as detection not running.
PAUSED_BY_PERSON = "Paused by a person"


@dataclass(frozen=True, slots=True)
class Schedule:
    schedule_id: str
    kind: Kind
    target_id: str
    name: str
    owner_id: str
    shared: bool
    cron: str
    lookback_minutes: int | None
    params: dict[str, Any]
    target_sha256: str
    scope_sources: list[str] | None  # None: every source (owner was an admin)
    threshold_kind: ThresholdKind | None
    threshold_value: float | None
    paused: bool
    paused_reason: str | None
    next_run_at: str | None
    last_run_at: str | None
    created_at: str
    updated_at: str
    # Dashboard display (trial finding): the owner's choice, seen by everyone.
    panel_width: PanelWidth = "third"
    panel_view: PanelView = "table"
    # What changed in the definition since the last run (F37); the next run records it.
    definition_change: str | None = None
    headline_kind: HeadlineKind = "rows"
    headline_column: str | None = None
    headline_label: str | None = None


@dataclass(frozen=True, slots=True)
class ScheduleRun:
    run_id: str
    schedule_id: str
    started_at: str
    range_start: str | None
    range_end: str | None
    status: str
    row_count: int | None
    elapsed_ms: int | None
    sources_in_scope: list[str]
    columns: list[str]
    sample: list[list[Any]]
    truncated: bool
    flagged: bool
    flag_reason: str | None
    error: str | None
    rule_run_id: str | None
    # Set when the run found nothing, the one before found rows, and a source it read
    # switched parser (template) in between (trial finding F36).
    parser_change: str | None = None
    # The first run after the target, its parameters, its range, or the saved search
    # changed says what changed (F37).
    definition_change: str | None = None
    # The panel's number for this run (ADR-0034): None when the column was not in the
    # result, so the panel says so instead of showing a wrong number.
    headline: str | None = None


def _schedule(r: sqlite3.Row) -> Schedule:
    scope = r["scope_sources"]
    return Schedule(
        schedule_id=r["schedule_id"],
        kind=r["kind"],
        target_id=r["target_id"],
        name=r["name"],
        owner_id=r["owner_id"],
        shared=bool(r["shared"]),
        cron=r["cron"],
        lookback_minutes=r["lookback_minutes"],
        params=json.loads(r["params"]),
        target_sha256=r["target_sha256"],
        scope_sources=None if scope is None else [str(s) for s in json.loads(scope)],
        threshold_kind=r["threshold_kind"],
        threshold_value=r["threshold_value"],
        paused=bool(r["paused"]),
        paused_reason=r["paused_reason"],
        next_run_at=r["next_run_at"],
        last_run_at=r["last_run_at"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
        panel_width=r["panel_width"],
        panel_view=r["panel_view"],
        definition_change=r["definition_change"],
        headline_kind=r["headline_kind"],
        headline_column=r["headline_column"],
        headline_label=r["headline_label"],
    )


def _run(r: sqlite3.Row) -> ScheduleRun:
    return ScheduleRun(
        run_id=r["run_id"],
        schedule_id=r["schedule_id"],
        started_at=r["started_at"],
        range_start=r["range_start"],
        range_end=r["range_end"],
        status=r["status"],
        row_count=r["row_count"],
        elapsed_ms=r["elapsed_ms"],
        sources_in_scope=[str(s) for s in json.loads(r["sources_in_scope"])],
        columns=json.loads(r["columns"] or "[]"),
        sample=json.loads(r["sample"] or "[]"),
        truncated=bool(r["truncated"]),
        flagged=bool(r["flagged"]),
        flag_reason=r["flag_reason"],
        error=r["error"],
        rule_run_id=r["rule_run_id"],
        parser_change=r["parser_change"],
        definition_change=r["definition_change"],
        headline=r["headline"],
    )


def sees(s: Schedule, user: User) -> bool:
    return user.role == "admin" or s.owner_id == user.user_id or s.shared


COLUMN_NAME_MAX = 120


class _Stop(Exception):  # noqa: N818  # a signal to pause, not an error
    """The schedule may not run as it stands; the message says why."""


def search_sha(search: SavedSearch) -> str:
    """What a review covers: the SQL and the parameter definitions."""
    defn = {"sql": search.sql, "params": [p.model_dump() for p in search.params]}
    return hashlib.sha256(json.dumps(defn, sort_keys=True).encode()).hexdigest()


class ScheduleDefinitions:
    def __init__(
        self,
        meta: MetaDB,
        config: SchedulesConfig,
        users: UserStore,
        local_mode: Callable[[], bool],
        searches: SavedSearchStore,
        rules: RuleStore,
        rule_runner: RuleRunner,
        engine: QueryEngine,
        audit: AuditLog,
        clock: Callable[[], datetime] = lambda: clock.now(),
        *,
        dispatcher: AlertDispatcher | None = None,
        link: str | None = None,
        items: AlertItems | None = None,
    ) -> None:
        self._items = items
        self._meta = meta
        self._config = config
        self._tz = ZoneInfo(config.timezone)
        self._users = users
        self._local_mode = local_mode
        self._searches = searches
        self._rules = rules
        self._rule_runner = rule_runner
        self._engine = engine
        self._audit = audit
        self._clock = clock
        self._dispatcher = dispatcher
        self._link = link
        self.stops: DetectionStops | None = None  # set by the app (D33 as amended)

    # --- definition snapshot -----------------------------------------------------------------

    def snapshot(
        self, kind: Kind, target_id: str, owner: User
    ) -> tuple[str, list[str] | None, str]:
        """(definition sha256, the owner's sources for it now, display name of the target).
        Raises NotFoundError when the owner cannot see the target."""
        allowed = permitted_sources(self._meta, owner)
        if kind == "search":
            search = self._searches.get(target_id, owner)
            return search_sha(search), scope_sources(allowed, search.sources), search.name
        row, _ = self._rules.get(target_id)
        return row.sha256, allowed, row.title

    def next_run(self, cron: str, after: datetime) -> str:
        return Cron.parse(cron).next_after(after, self._tz).isoformat()

    def _owner(self, sched: Schedule) -> User:
        if sched.owner_id == LOCAL_USER.user_id:
            if not self._local_mode():
                raise _Stop("Made before accounts existed; an administrator must take it over")
            owner = LOCAL_USER
        else:
            found = self._users.get(sched.owner_id)
            if found is None or found.disabled:
                raise _Stop("The owner's account is disabled or removed")
            owner = found
        if owner.role == "auditor":
            raise _Stop("The owner's role can no longer run schedules")
        return owner

    def _check_params(
        self,
        kind: Kind,
        target_id: str,
        owner: User,
        params: dict[str, Any],
        now: datetime | None = None,
    ) -> None:
        """Refuses now the parameters a run would refuse."""
        if kind == "search":
            search = self._searches.get(target_id, owner)
            now = now or self._clock().astimezone(UTC)
            bind(search.params, params, now, now, search.sql)
        elif params:
            raise ParamInvalidError("Rules take no parameters")

    # --- changes (the API checks who may make them) ----------------------------------------

    def create(
        self,
        owner: User,
        kind: Kind,
        target_id: str,
        name: str | None,
        cron: str,
        lookback_minutes: int | None,
        params: dict[str, Any],
        shared: bool,
        threshold_kind: ThresholdKind | None,
        threshold_value: float | None,
    ) -> Schedule:
        expr = _cron(cron)
        if (threshold_kind is None) != (threshold_value is None):
            raise ParamInvalidError("Give both a threshold kind and a value, or neither")
        sha, scope, target_name = self.snapshot(kind, target_id, owner)
        now = self._clock().astimezone(UTC)
        self._check_params(kind, target_id, owner, params, now)
        sid = new_id()
        with self._meta.connect() as con:
            con.execute(
                "INSERT INTO schedules (schedule_id, kind, target_id, name, owner_id, shared,"
                " cron, lookback_minutes, params, target_sha256, scope_sources, threshold_kind,"
                " threshold_value, paused, next_run_at, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (
                    sid,
                    kind,
                    target_id,
                    name or target_name[:120],
                    owner.user_id,
                    int(shared),
                    expr,
                    lookback_minutes,
                    json.dumps(params),
                    sha,
                    None if scope is None else json.dumps(scope),
                    threshold_kind,
                    threshold_value,
                    self.next_run(expr, now),
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
        return self.get(sid)

    def update(
        self,
        s: Schedule,
        name: str | None = None,
        cron: str | None = None,
        lookback_minutes: int | None = None,  # 0 clears it: last interval
        shared: bool | None = None,
        threshold_kind: str | None = None,  # "none" clears it
        threshold_value: float | None = None,
        paused: bool | None = None,
        panel_width: PanelWidth | None = None,
        panel_view: PanelView | None = None,
        headline_kind: HeadlineKind | None = None,
        headline_column: str | None = None,  # "" clears it
        headline_label: str | None = None,  # "" clears it
        kind: Kind | None = None,
        target_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> Schedule:
        sets: dict[str, Any] = {}
        notes: list[str] = []
        new_kind, new_target = kind or s.kind, target_id or s.target_id
        retarget = (new_kind, new_target) != (s.kind, s.target_id)
        if retarget or (params is not None and params != s.params):
            # A new definition: checked as the owner it runs as, like a new schedule.
            try:
                owner = self._owner(s)
            except _Stop as exc:
                raise ConflictError(f"Cannot change it: {exc}") from exc
            sha, scope, target_name = self.snapshot(new_kind, new_target, owner)
            # A new target starts without the old target's parameters unless given.
            values = params if params is not None else ({} if retarget else s.params)
            self._check_params(new_kind, new_target, owner, values)
            sets |= {
                "kind": new_kind,
                "target_id": new_target,
                "params": json.dumps(values),
                "target_sha256": sha,
                "scope_sources": None if scope is None else json.dumps(scope),
            }
            what = "saved search" if new_kind == "search" else "rule"
            notes.append(
                f"Now runs the {what} {target_name[:120]}" if retarget else "Parameters changed"
            )
        if panel_width is not None:
            sets["panel_width"] = panel_width
        if panel_view is not None:
            sets["panel_view"] = panel_view
        if headline_kind is not None:
            sets["headline_kind"] = headline_kind
        if headline_column is not None:
            sets["headline_column"] = headline_column.strip()[:COLUMN_NAME_MAX] or None
        if headline_label is not None:
            sets["headline_label"] = headline_label.strip()[:60] or None
        kind_after = sets.get("headline_kind", s.headline_kind)
        column_after = sets.get("headline_column", s.headline_column)
        if kind_after != "rows" and not column_after:
            raise ParamInvalidError("Pick the column the headline reads")
        if name is not None:
            sets["name"] = name
        expr = s.cron
        if cron is not None:
            expr = sets["cron"] = _cron(cron)
        if lookback_minutes is not None and (lookback_minutes or None) != s.lookback_minutes:
            sets["lookback_minutes"] = lookback_minutes or None
            notes.append(
                f"Range changed from {_range_label(s.lookback_minutes)}"
                f" to {_range_label(lookback_minutes or None)}"
            )
        if shared is not None:
            sets["shared"] = int(shared)
        if threshold_kind == "none":
            sets["threshold_kind"] = sets["threshold_value"] = None
        elif threshold_kind is not None:
            if threshold_value is None:
                raise ParamInvalidError("Give a threshold value with the threshold kind")
            sets["threshold_kind"], sets["threshold_value"] = threshold_kind, threshold_value
        if paused is True and not s.paused:
            sets["paused"], sets["paused_reason"] = 1, PAUSED_BY_PERSON
        elif paused is False and s.paused:
            # Resuming is a review: a new snapshot of the definition and of the owner's
            # sources, taken as the owner, so a change is only ever accepted on purpose.
            try:
                owner = self._owner(s)
                sha, scope, _ = self.snapshot(s.kind, s.target_id, owner)
            except (_Stop, NotFoundError) as exc:
                raise ConflictError(f"Cannot resume: {exc}") from exc
            sets |= {
                "paused": 0,
                "paused_reason": None,
                "target_sha256": sha,
                "scope_sources": None if scope is None else json.dumps(scope),
            }
            if sha != s.target_sha256:
                what = "saved search" if s.kind == "search" else "rule"
                notes.append(f"The {what} changed; accepted on resume")
        running = not s.paused if paused is None else not paused
        if running and ("cron" in sets or "paused" in sets):
            sets["next_run_at"] = self.next_run(expr, self._clock().astimezone(UTC))
        if not sets:
            return s
        if notes:
            sets["definition_change"] = "; ".join(filter(None, [s.definition_change, *notes]))[:500]
        sets["updated_at"] = self._clock().astimezone(UTC).isoformat()
        cols = ", ".join(f"{k} = ?" for k in sets)
        with self._meta.connect() as con:
            con.execute(
                f"UPDATE schedules SET {cols} WHERE schedule_id = ?",  # noqa: S608  # keys are fixed names set above
                (*sets.values(), s.schedule_id),
            )
        return self.get(s.schedule_id)

    def accept_search_change(self, search_id: str, editor: User) -> list[str]:
        """The owner of a saved search changed it: their own running schedules of it take
        the new definition at once and note it (F37). Anyone else's schedules of it still
        pause at their next run until their owner reviews and resumes (SPEC 5.5)."""
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT * FROM schedules WHERE kind = 'search' AND target_id = ?"
                " AND owner_id = ? AND paused = 0",
                (search_id, editor.user_id),
            ).fetchall()
        changed = []
        for r in rows:
            s = _schedule(r)
            try:
                sha, scope, _ = self.snapshot("search", search_id, editor)
            except NotFoundError:
                continue
            if sha == s.target_sha256:
                continue
            note = "; ".join(filter(None, [s.definition_change, "The saved search was edited"]))
            with self._meta.connect() as con:
                con.execute(
                    "UPDATE schedules SET target_sha256 = ?, scope_sources = ?,"
                    " definition_change = ?, updated_at = ? WHERE schedule_id = ?",
                    (
                        sha,
                        None if scope is None else json.dumps(scope),
                        note[:500],
                        self._clock().astimezone(UTC).isoformat(),
                        s.schedule_id,
                    ),
                )
            changed.append(s.schedule_id)
        return changed

    def delete(self, s: Schedule) -> None:
        with self._meta.connect() as con:
            con.execute("DELETE FROM schedules WHERE schedule_id = ?", (s.schedule_id,))

    # --- alert targets (ADR-0007) ------------------------------------------------------------

    def check_targets(self, target_ids: list[str]) -> None:
        with self._meta.connect() as con:
            known = {r[0] for r in con.execute("SELECT target_id FROM alert_targets").fetchall()}
        if set(target_ids) - known:
            raise ParamInvalidError("Unknown alert target")

    def set_targets(self, schedule_id: str, target_ids: list[str]) -> None:
        wanted = sorted(set(target_ids))
        self.check_targets(wanted)
        with self._meta.connect() as con:
            con.execute("DELETE FROM schedule_alert_targets WHERE schedule_id = ?", (schedule_id,))
            con.executemany(
                "INSERT INTO schedule_alert_targets (schedule_id, target_id) VALUES (?, ?)",
                [(schedule_id, t) for t in wanted],
            )

    def targets_of(self, schedule_id: str) -> list[str]:
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT target_id FROM schedule_alert_targets WHERE schedule_id = ? ORDER BY 1",
                (schedule_id,),
            ).fetchall()
        return [r[0] for r in rows]

    # --- reading ---------------------------------------------------------------------------

    def get(self, schedule_id: str) -> Schedule:
        with self._meta.connect() as con:
            r = con.execute(
                "SELECT * FROM schedules WHERE schedule_id = ?", (schedule_id,)
            ).fetchone()
        if r is None:
            raise NotFoundError("No such schedule")
        return _schedule(r)

    def all(self) -> list[Schedule]:
        with self._meta.connect() as con:
            rows = con.execute("SELECT * FROM schedules ORDER BY name COLLATE NOCASE").fetchall()
        return [_schedule(r) for r in rows]

    def runs(self, schedule_id: str, limit: int = 30) -> list[ScheduleRun]:
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT * FROM schedule_runs WHERE schedule_id = ?"
                " ORDER BY started_at DESC, run_id DESC LIMIT ?",
                (schedule_id, limit),
            ).fetchall()
        return [_run(r) for r in rows]


def _cron(text: str) -> str:
    """A preset name (hourly, daily, weekdays) or five cron fields, normalized."""
    return Cron.parse(PRESETS.get(text.strip().lower(), text)).expr


def _range_label(minutes: int | None) -> str:
    if not minutes:
        return "since the last run"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"last {days} day{'s' if days != 1 else ''}"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"last {hours} hour{'s' if hours != 1 else ''}"
    return f"last {minutes} minutes"
