"""Scheduled saved searches and Sigma rules (SPEC 5.5, Slice 4).

A schedule runs a saved search's SQL or an imported rule on a cron schedule, as its owner.
Nothing is ever sent to a model: schedules run stored SQL or a stored rule only.

Every run first checks that the schedule may still run, and pauses it with a reason when:
- the owner is gone or disabled, or can no longer run schedules (auditor role), or the
  schedule was made in the no-accounts local mode and accounts now exist;
- the saved search is deleted, no longer visible to the owner, or its SQL or parameters
  changed since the schedule was made or last resumed (someone must review the change);
- the rule is gone or disabled;
- the owner lost access to a source the schedule read when it was made or resumed.
Resuming takes a new snapshot of the definition and of the owner's sources.

Ranges are half-open, [start, end): a run ends `lag_seconds` before its fire time (so late
events are still caught) and the next run starts where the last successful one ended, so
nothing falls between runs and nothing is counted twice. A failed run does not move the
start forward; the next run covers its range again.

Each run stores row count, duration, the sources read, and a capped sample (rule runs store
the match list and point at the rule run). Only the newest `keep_runs` runs are kept per
schedule; every run is in the audit log regardless (`schedule.run`).

What a schedule is, and making, changing, and listing schedules, is `schedule_definitions.py`.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from app.ai.identity import IdentityStore
from app.alerts.render import Alert, AlertKind
from app.auth.users import User
from app.core.branding import PRODUCT_NAME
from app.core.errors import AppError, NotFoundError, log_detail
from app.core.ids import AUTO_PARSER, new_id
from app.detect.runner import about_events
from app.engine.duckdb import QueryScope
from app.engine.views import permitted_sources, scope_sources
from app.search.cron import Cron
from app.search.params import bind, compile_sql, identity_values
from app.search.schedule_definitions import (
    Schedule,
    ScheduleDefinitions,
    ScheduleRun,
    _schedule,
    _Stop,
)

log = structlog.get_logger()

# What one row is, from its key columns (the panels' `rowNoun` in headline.ts): "3
# addresses" only when every key column names the same kind of thing; else "rows".
_NOUNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(^|_)(ip|addr|address|src|dst)(_|$)|src_endpoint|dst_endpoint"), "addresses"),
    (re.compile(r"user|person|actor|account|who"), "people"),
    (re.compile(r"host|device|machine|computer"), "devices"),
    (re.compile(r"source"), "sources"),
    (re.compile(r"service|app"), "services"),
    (re.compile(r"rule"), "rules"),
    (re.compile(r"domain|site|url"), "domains"),
]
_NOT_KEY = re.compile(r"^(n|count|total)$|_count$|[^s]s$", re.IGNORECASE)


_ONE = {
    "addresses": "address", "people": "person", "devices": "device", "sources": "source",
    "services": "service", "rules": "rule", "domains": "domain", "matches": "match",
    "rows": "row",
}  # fmt: skip


def counted(n: int, noun: str) -> str:
    """ "1 address", "32 addresses"; an owner's own label is kept as written."""
    return f"{n:,} {_ONE.get(noun, noun) if n == 1 else noun}"


def _noun_of(column: str) -> str | None:
    c = column.lower()
    return next((n for rx, n in _NOUNS if rx.search(c)), None)


def row_noun(sched: "Schedule", columns: list[str]) -> str:
    if sched.kind == "rule":
        return "matches"
    if sched.headline_label and sched.headline_kind == "rows":
        return sched.headline_label
    keys = [c for c in columns if not _NOT_KEY.search(c)]
    named = {n for c in keys if (n := _noun_of(c)) is not None}
    first = _noun_of(columns[0]) if columns else None
    return first if first and len(named) == 1 else "rows"


LATE = timedelta(minutes=5)  # a run this late covers up to now, not just to its fire time
MAX_LAST_INTERVAL = timedelta(days=31)
DUE_PER_TICK = 20
RULE_COLUMNS = ("event_id", "event_time", "source_id")  # a rule run's sample columns


def _parser_name(template_id: Any) -> str:
    return "Automatic" if template_id in (None, AUTO_PARSER) else str(template_id)


class ScheduleService(ScheduleDefinitions):
    # --- alert targets (ADR-0007) ------------------------------------------------------------

    def _about(self, run: ScheduleRun) -> tuple[list[str], list[str]]:
        """Who and which devices the run's rows are about (ADR-0038 row 28): from the kept
        rows' own columns, or for a rule run (it keeps event ids) from those events, read
        from the sources the run read."""
        people, devices = _column(run, "actor_user_name"), _column(run, "device_hostname")
        ids = _column(run, "event_id")
        if (people or devices) or not ids or not run.sources_in_scope:
            return people, devices
        start = datetime.fromisoformat(run.range_start) if run.range_start else None
        end = datetime.fromisoformat(run.range_end) if run.range_end else None
        scope = QueryScope(run.sources_in_scope, start, end)
        return about_events(self._engine, scope, ids, "schedule.about")

    def _notify(self, sched: Schedule, run: ScheduleRun) -> None:
        """Raise an alert item and queue an alert for a flagged run or a rule run with
        matches (when no threshold is set); queue an alert for a schedule that paused itself.
        Summaries only (ADR-0007 row 2); the message links to the item (ADR-0037 row 9)."""
        kind = _message_kind(sched, run.status, run.row_count, run.flagged)
        if kind is None:
            return
        link = f"{self._link}/dashboard" if self._link else None
        if kind != "pause" and self._items is not None:
            about = self._about(run)
            item = self._items.raise_item(
                "rule" if sched.kind == "rule" else "schedule",
                sched.target_id if sched.kind == "rule" else sched.schedule_id,
                sched.name,
                ref_id=run.run_id,
                why=run.flag_reason,
                count=run.row_count,
                sources=run.sources_in_scope,
                owner_id=sched.owner_id,
                shared=sched.shared,
                range_start=run.range_start,
                range_end=run.range_end,
                people=about[0],
                devices=about[1],
                # One open item per schedule or rule and day (ADR-0043 row 1).
                group=(sched.target_id if sched.kind == "rule" else sched.schedule_id, sched.kind),
                change=f"{run.row_count or 0} rows, {run.range_start} to {run.range_end}",
            )
            if item.state == "closed":
                return  # muted: recorded, not sent
            if not (item.fresh or item.rose):
                return  # a repeat on today's open item: counted there, not sent again
            link = f"{self._link}/alerts#item={item.item_id}" if self._link else None
        if self._dispatcher is None:
            return
        targets = self.targets_of(sched.schedule_id)
        if kind != "pause" and not targets:
            return
        if kind == "pause":
            detail = f"Paused: {run.error or 'no reason given'}"
        elif sched.kind == "rule":
            try:
                row, _ = self._rules.get(sched.target_id)
                detail = f"Rule: {row.title} by {row.author or 'author not stated'}"
            except NotFoundError:
                detail = "Rule"
        else:
            detail = "Saved search"
        alert = Alert(
            kind=kind,
            title=sched.name,
            detail=detail,
            count=None if kind == "pause" else run.row_count,
            reason=run.flag_reason,
            range_start=run.range_start,
            range_end=run.range_end,
            link=link,
            product=PRODUCT_NAME,
        )
        if kind == "pause" and self.stops is not None:
            # A self-pause stops detection: never silent, every alert target when the
            # schedule has none (D33 as amended).
            self.stops.notify(alert, targets, sched.schedule_id, run.run_id)
            return
        if targets:
            self._dispatcher.enqueue(alert, targets, sched.schedule_id, run.run_id)

    def late_targets(self, rule_id: str, source_id: str, matched: int) -> list[str]:
        """The alert targets that hear of `matched` late matches of a rule on a source (a
        rule re-run over reparsed events, D241): those of each unpaused schedule of the rule
        whose scheduled run would have alerted on them. Such a run goes ahead (the checks
        that pause a schedule pass: owner, rule enabled and unchanged, sources kept), its
        owner may read the source now (CLAUDE.md rule 13), and its count meets the
        schedule's threshold as a run's would. Reads only; nothing is paused or recorded."""
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT * FROM schedules WHERE kind = 'rule' AND target_id = ? AND paused = 0",
                (rule_id,),
            ).fetchall()
        out: set[str] = set()
        for r in rows:
            sched = _schedule(r)
            try:
                owner = self._check(sched)
            except _Stop:
                continue  # a scheduled run would pause it, not alert
            allowed = permitted_sources(self._meta, owner)
            if allowed is not None and source_id not in allowed:
                continue  # its run could never read the source
            if sched.threshold_kind == "change_pct":
                # A change against the last run's window cannot be judged for a late run
                # (other window): late matches count as flagged; told, not silent (D241).
                flagged = matched > 0
            else:
                flagged, _ = self._flag(sched, matched)
            if _message_kind(sched, "ok", matched, flagged) is None:
                continue
            out.update(self.targets_of(sched.schedule_id))
        return sorted(out)

    # --- running ---------------------------------------------------------------------------

    def tick(self) -> int:
        """Run every schedule that is due. Returns how many ran (including pauses)."""
        now = self._clock().astimezone(UTC)
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT * FROM schedules WHERE paused = 0 AND next_run_at IS NOT NULL"
                " AND next_run_at <= ? ORDER BY next_run_at LIMIT ?",
                (now.isoformat(), DUE_PER_TICK),
            ).fetchall()
        for r in rows:
            sched = _schedule(r)
            fire = datetime.fromisoformat(sched.next_run_at or now.isoformat())
            try:
                self.run(sched, fire)
            except Exception as exc:  # one broken schedule never stops the others
                log.warning(
                    "schedule.tick_failed", schedule_id=sched.schedule_id, **log_detail(exc)
                )
            with self._meta.connect() as con:
                con.execute(
                    "UPDATE schedules SET next_run_at = ? WHERE schedule_id = ? AND paused = 0",
                    (self.next_run(sched.cron, max(now, fire)), sched.schedule_id),
                )
        return len(rows)

    def run(self, sched: Schedule, fire: datetime | None = None) -> ScheduleRun:
        """Run one schedule now (or for the fire time it was due at), as its owner."""
        now = self._clock().astimezone(UTC)
        fire = fire or now
        nominal = now if now - fire > LATE else fire
        end = nominal - timedelta(seconds=self._config.lag_seconds)
        start = self._range_start(sched, end, nominal)
        last = end - timedelta(microseconds=1)  # the engine's range is inclusive: [start, last]
        run_id = new_id()
        try:
            owner = self._check(sched)
        except _Stop as exc:
            return self._pause(sched, run_id, now, str(exc))
        status, error = "ok", None
        columns: list[str] = []
        sample: list[list[Any]] = []
        count: int | None = None
        elapsed = 0
        read: list[str] = []
        truncated = False
        rule_run_id: str | None = None
        headline: str | None = None
        search_sql: str | None = None
        values: dict[str, Any] = {}
        try:
            if sched.kind == "search":
                search = self._searches.get(sched.target_id, owner)
                values = bind(search.params, sched.params, start, last, search.sql)
                allowed = permitted_sources(self._meta, owner)
                sources = scope_sources(allowed, search.sources)
                scope = QueryScope(sources, start, last)
                # {{person:...}}: Identities as they are at this run (D205), the part the
                # owner's scope shows (T70, D219).
                values |= identity_values(
                    search.sql,
                    IdentityStore(self._meta),
                    self._engine,
                    scope,
                    role=owner.role,
                )
                sql = compile_sql(search.sql).strip().rstrip(";")
                search_sql = sql
                # The full count, not just the rows a result can hold.
                total = self._engine.run(
                    f"SELECT count(*) FROM ({sql}) AS counted",  # noqa: S608  # saved, guarded SQL
                    scope,
                    values,
                    name="schedule.count",
                    large=True,
                )
                result = self._engine.run(
                    sql,
                    scope,
                    values,
                    row_cap=self._config.sample_rows,
                    name="schedule.run",
                    large=True,
                )
                count = int(total.rows[0][0]) if total.rows else 0
                columns, elapsed, read = (
                    result.columns,
                    total.elapsed_ms + result.elapsed_ms,
                    result.sources,
                )
                sample = result.rows
                truncated = count > len(sample)
                headline = self._headline(sched, sql, scope, values, columns, sample, count)
            else:
                rr = self._rule_runner.run(sched.target_id, owner, start, last, None)
                rule_run_id, count, elapsed, read = (
                    rr.run_id,
                    rr.match_count,
                    rr.elapsed_ms,
                    rr.sources_in_scope,
                )
                if rr.status == "failed":
                    status, error = "failed", rr.error
                matches = self._rule_runner.matches(rr.run_id, owner)
                columns = list(RULE_COLUMNS)
                sample = [
                    [m.event_id, m.event_time, m.source_id]
                    for m in matches[: self._config.sample_rows]
                ]
                truncated = count > len(sample)
                headline = str(count)
        except AppError as exc:
            status, error = "failed", f"{type(exc).__name__}: {exc}"[:500]
        flagged, reason = (
            self._flag(sched, count, columns)
            if status == "ok" and count is not None
            else (False, None)
        )
        changed = (
            self._parser_change(sched, start, last, read, search_sql, values)
            if status == "ok" and count == 0 and read
            else None
        )
        run = ScheduleRun(
            run_id, sched.schedule_id, now.isoformat(), start.isoformat(), end.isoformat(),
            status, count, elapsed, read, columns, sample, truncated, flagged, reason, error,
            rule_run_id, changed, sched.definition_change, headline,
        )  # fmt: skip
        self._save(run)
        self._notify(sched, run)
        self._audit.write(
            "schedule.run",
            "failure" if error else "success",
            sched.owner_id,
            None,
            {
                "schedule_id": sched.schedule_id,
                "run_id": run_id,
                "kind": sched.kind,
                "target_id": sched.target_id,
                "rows": count,
                "flagged": flagged,
                "sources_in_scope": read,
                **({"error": error} if error else {}),
            },
        )
        return run

    def _range_start(self, sched: Schedule, end: datetime, nominal: datetime) -> datetime:
        if sched.lookback_minutes:
            return end - timedelta(minutes=sched.lookback_minutes)
        with self._meta.connect() as con:
            prev = con.execute(
                "SELECT range_end FROM schedule_runs WHERE schedule_id = ? AND range_end IS NOT"
                " NULL AND status = 'ok' ORDER BY started_at DESC LIMIT 1",
                (sched.schedule_id,),
            ).fetchone()
        if prev is not None:
            last = datetime.fromisoformat(prev["range_end"])
            if timedelta(0) < end - last <= MAX_LAST_INTERVAL:
                return last
        # First run, or a long gap: one interval of the schedule (measured from the fire
        # time, before the lag shifts it), ending at this run's end.
        nxt = Cron.parse(sched.cron).next_after(nominal, self._tz)
        return end - min(nxt - nominal, MAX_LAST_INTERVAL)

    def _check(self, sched: Schedule) -> User:
        owner = self._owner(sched)
        try:
            sha, scope, _ = self.snapshot(sched.kind, sched.target_id, owner)
        except NotFoundError as exc:
            what = "saved search" if sched.kind == "search" else "rule"
            raise _Stop(f"The {what} was deleted or is no longer visible to the owner") from exc
        if sched.kind == "search" and sha != sched.target_sha256:
            raise _Stop("The saved search changed since this schedule was set; review and resume")
        if sched.kind == "rule":
            row, _ = self._rules.get(sched.target_id)
            if not row.enabled:
                raise _Stop("The rule was disabled")
            if row.sha256 != sched.target_sha256:
                raise _Stop("The rule was re-imported with different content; review and resume")
        if sched.scope_sources is None and scope is not None:
            raise _Stop("The owner no longer has access to every source")
        if sched.scope_sources is not None and scope is not None:
            lost = set(sched.scope_sources) - set(scope)
            if lost:
                raise _Stop(f"The owner lost access to {len(lost)} source(s) this schedule read")
        return owner

    def _pause(self, sched: Schedule, run_id: str, now: datetime, reason: str) -> ScheduleRun:
        with self._meta.connect() as con:
            con.execute(
                "UPDATE schedules SET paused = 1, paused_reason = ?, updated_at = ?"
                " WHERE schedule_id = ?",
                (reason, now.isoformat(), sched.schedule_id),
            )
        run = ScheduleRun(
            run_id, sched.schedule_id, now.isoformat(), None, None, "paused", None, None, [],
            [], [], False, False, None, reason, None,
        )  # fmt: skip
        self._save(run)
        self._notify(sched, run)
        self._audit.write(
            "schedule.pause",
            "success",
            sched.owner_id,
            None,
            {"schedule_id": sched.schedule_id, "reason": reason, "by": "system"},
        )
        return run

    def _parser_change(
        self,
        sched: Schedule,
        start: datetime,
        last: datetime,
        read: list[str],
        sql: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> str | None:
        """A zero right after rows: did an administrator change the parser of a source this
        panel reads since that run? Searches written against `message` stop matching when a
        source moves from a generic parser to a specific one (F36).

        Only an audited `source.parser_change` counts, never the template mix shifting under
        Automatic (F53). The source must be one the run read, and for a saved search, one the
        query returned rows from in the run before the change; a panel that never read the
        source never shows its change."""
        with self._meta.connect() as con:
            prev = con.execute(
                "SELECT started_at, range_start, range_end, row_count FROM schedule_runs"
                " WHERE schedule_id = ? AND status = 'ok' ORDER BY started_at DESC LIMIT 1",
                (sched.schedule_id,),
            ).fetchone()
            if prev is None or not prev["row_count"] or prev["range_start"] is None:
                return None  # the panel must have had rows last time and none now
            audits = con.execute(
                "SELECT ts, detail FROM audit_log WHERE action = 'source.parser_change'"
                " AND outcome = 'success' ORDER BY audit_id"
            ).fetchall()
        before = datetime.fromisoformat(prev["range_start"])
        prev_end = datetime.fromisoformat(prev["range_end"] or prev["range_start"])
        since = datetime.fromisoformat(prev["started_at"])  # changes after that run
        if before >= start:
            return None
        changes: dict[str, tuple[datetime, Any, Any]] = {}
        for row in audits:
            try:
                at = datetime.fromisoformat(row["ts"])
                detail = json.loads(row["detail"])
            except (ValueError, TypeError):
                continue
            source = str(detail.get("source_id", ""))
            if at > since and source in read:
                first = changes.get(source)
                changes[source] = (at, first[1] if first else detail.get("from"), detail.get("to"))
        notes = []
        for source in sorted(changes):
            if sql is not None and not self._fed(sql, source, before, prev_end, values or {}):
                continue
            at, old, new = changes[source]
            when = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
            notes.append(f"{source} at {when} ({_parser_name(old)} to {_parser_name(new)})")
        if not notes:
            return None
        return (
            "Parser changed for " + "; ".join(notes)[:400] + ". Searches on message may no"
            " longer match: use raw or parsed fields."
        )

    def _fed(
        self, sql: str, source: str, start: datetime, end: datetime, values: dict[str, Any]
    ) -> bool:
        """Did this search return rows from `source` over the earlier run's range?"""
        try:
            result = self._engine.run(
                f"SELECT count(*) FROM ({sql}) AS counted",  # noqa: S608  # saved, guarded SQL
                QueryScope([source], start, end),
                values,
            )
        except AppError:
            return False
        return bool(result.rows and int(result.rows[0][0]) > 0)

    def _flag(
        self, sched: Schedule, count: int, columns: list[str] | None = None
    ) -> tuple[bool, str | None]:
        """Whether the run is flagged, and why in plain words: "32 addresses over
        threshold (0)", never "32 is above 0" (ADR-0038, owner 16:21)."""
        v = sched.threshold_value
        if sched.threshold_kind is None or v is None:
            return False, None
        noun = row_noun(sched, columns or [])
        if sched.threshold_kind == "above":
            return (
                (True, f"{counted(count, noun)} over threshold ({v:g})")
                if count > v
                else (False, None)
            )
        if sched.threshold_kind == "below":
            return (
                (True, f"{counted(count, noun)} under threshold ({v:g})")
                if count < v
                else (False, None)
            )
        with self._meta.connect() as con:
            prev = con.execute(
                "SELECT row_count FROM schedule_runs WHERE schedule_id = ? AND status = 'ok'"
                " ORDER BY started_at DESC LIMIT 1",
                (sched.schedule_id,),
            ).fetchone()
        if prev is None or prev["row_count"] is None:
            return False, None
        before = int(prev["row_count"])
        if before == 0:
            return (count > 0, f"{counted(count, noun)}, up from 0") if count > 0 else (False, None)
        change = abs(count - before) / before * 100
        if change > v:
            return True, f"{counted(count, noun)}, was {before:,}: changed {change:.0f}%"
        return False, None

    def _headline(
        self,
        sched: Schedule,
        sql: str,
        scope: QueryScope,
        values: dict[str, Any],
        columns: list[str],
        sample: list[list[Any]],
        count: int,
    ) -> str | None:
        """The panel's number over the whole result (not the stored sample), as text."""
        kind, col = sched.headline_kind, sched.headline_column
        if kind == "rows" or not col:
            return str(count)
        if col not in columns:
            return None
        if kind == "first":
            return (
                None
                if not sample or sample[0][columns.index(col)] is None
                else (str(sample[0][columns.index(col)]))
            )
        ident = '"' + col.replace('"', '""') + '"'
        agg = f"sum({ident})" if kind == "sum" else f"count(DISTINCT {ident})"
        try:
            got = self._engine.run(
                f"SELECT {agg} FROM ({sql}) AS headline",  # noqa: S608  # saved, guarded SQL; quoted column from the result
                scope,
                values,
            )
        except AppError:
            return None  # a sum over text, for example: shown as "no value", the run is fine
        value = got.rows[0][0] if got.rows else None
        if value is None:
            return "0"
        return str(int(value)) if float(value).is_integer() else f"{float(value):.6g}"

    def _save(self, run: ScheduleRun) -> None:
        with self._meta.connect() as con:
            con.execute(
                "INSERT INTO schedule_runs (run_id, schedule_id, started_at, range_start,"
                " range_end, status, row_count, elapsed_ms, sources_in_scope, columns, sample,"
                " truncated, flagged, flag_reason, error, rule_run_id, parser_change,"
                " definition_change, headline)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run.run_id,
                    run.schedule_id,
                    run.started_at,
                    run.range_start,
                    run.range_end,
                    run.status,
                    run.row_count,
                    run.elapsed_ms,
                    json.dumps(run.sources_in_scope),
                    json.dumps(run.columns),
                    json.dumps(run.sample, default=str),
                    int(run.truncated),
                    int(run.flagged),
                    run.flag_reason,
                    run.error,
                    run.rule_run_id,
                    run.parser_change,
                    run.definition_change,
                    run.headline,
                ),
            )
            if run.definition_change and run.status == "ok":
                con.execute(
                    "UPDATE schedules SET definition_change = NULL WHERE schedule_id = ?",
                    (run.schedule_id,),
                )
            con.execute(
                "UPDATE schedules SET last_run_at = ? WHERE schedule_id = ?",
                (run.started_at, run.schedule_id),
            )
            con.execute(
                "DELETE FROM schedule_runs WHERE schedule_id = ? AND run_id NOT IN ("
                " SELECT run_id FROM schedule_runs WHERE schedule_id = ?"
                " ORDER BY started_at DESC, run_id DESC LIMIT ?)",
                (run.schedule_id, run.schedule_id, self._config.keep_runs),
            )


def _message_kind(
    sched: Schedule, status: str, count: int | None, flagged: bool
) -> AlertKind | None:
    """Which message a run sends, if any: a pause, a flag (its threshold met), or for a
    rule schedule with no threshold, a match."""
    if status == "paused":
        return "pause"
    if status == "ok" and flagged:
        return "flag"
    if (
        status == "ok"
        and sched.kind == "rule"
        and sched.threshold_kind is None
        and (count or 0) > 0
    ):
        return "match"
    return None


def _column(run: ScheduleRun, name: str) -> list[str]:
    """Distinct values of one column in the run's kept rows (who and which devices fired)."""
    if name not in (run.columns or []):
        return []
    i = run.columns.index(name)
    return [str(r[i]) for r in run.sample or [] if i < len(r) and r[i] not in (None, "")]
