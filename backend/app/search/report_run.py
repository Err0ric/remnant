"""The monthly run (ADR-0058 decision row 19, question 12; D236; the plan's O10): with
"Make the report each month" on, last month's report is generated as the Admin who last
switched it on, once, from the moment a person could generate it by hand.

Each tick (`_schedule_loop`, every 30 seconds) does nothing while the switch is off or
the owner's report of last month exists. Otherwise it asks `why_off` as the owner: before
40 hours after the month, while a report is being generated, or while the AI rollup
recalculates, it waits and says why. Then it checks the owner again (still there, enabled,
still an Admin) and calls `generate` as that person, over their view now. A failure is
never silent: it is recorded in `jobs` (Reports and Health both read that one record) and
tried again each hour, until it works or the month is no longer whole (a source no longer
keeps it; a source with no retention mark yet is checked again, O6). Nothing is sent to
any alert target. No model is called.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import structlog

from app.ai.rollup import AiRollup
from app.auth.users import User, UserStore
from app.core import clock
from app.core.errors import ForbiddenError, ReportBusyError, ReportZoneError, log_detail
from app.core.job_status import Failure, JobStatus
from app.engine.views import permitted_sources
from app.meta.audit import AuditLog
from app.meta.db import MetaDB
from app.search.report import Deps, month, opens_at, report_sources
from app.search.report_store import Off, ReportStore, generate, last_month, why_off

log = structlog.get_logger("app")

JOB = "reports.monthly_run"
RETRY = timedelta(hours=1)
WAITS = ("not_open", "busy", "recalculating")  # `why_off` reasons the run waits out


def owner(meta: MetaDB) -> str | None:
    """The run's owner's user id; None: the switch is off."""
    with meta.connect() as con:
        row = con.execute("SELECT report_monthly_owner FROM install_settings WHERE id = 1")
        found = row.fetchone()
    return None if found is None or found[0] is None else str(found[0])


def set_owner(meta: MetaDB, user_id: str | None) -> None:
    with meta.connect() as con:
        con.execute(
            "INSERT INTO install_settings (id, report_monthly_owner) VALUES (1, ?)"
            " ON CONFLICT (id) DO UPDATE SET report_monthly_owner = excluded.report_monthly_owner",
            (user_id,),
        )


def _may_run(user: User | None) -> User:
    """The owner as they are now, or ForbiddenError with why the run cannot be theirs."""
    if user is None:
        raise ForbiddenError("The monthly run's owner was removed")
    if user.disabled:
        raise ForbiddenError(f"The monthly run's owner, {user.username}, is disabled")
    if user.role != "admin":
        raise ForbiddenError(f"The monthly run's owner, {user.username}, is no longer an Admin")
    return user


def _stops(off: Off | None) -> bool:
    """A month no longer whole for good: some source lost its days (not just unmarked)."""
    return (
        off is not None
        and off.reason == "not_whole"
        and any(w.reason != "no_mark" for w in off.not_whole)
    )


State = Literal["off", "waiting", "made", "failing"]


@dataclass(frozen=True, slots=True)
class RunState:
    """What Reports shows: who the run is as, last month, and how its run stands."""

    owner: str | None  # the owner's user name; None when off (or the account is gone)
    month: str  # YYYY-MM, last month in the install's zone
    state: State
    detail: str | None = None  # waiting: why, in `why_off`'s words
    report_id: str | None = None  # made
    # failing: the record Health shows; `extra` holds the month, the reason code (a `why_off`
    # reason, "owner", or "error"), and whether it stopped trying ("true", "false").
    failure: Failure | None = None
    opens_at: datetime | None = None  # when the run makes last month's report
    timezone: str = "UTC"  # the install's zone


class MonthlyRun:
    def __init__(
        self,
        deps: Callable[[], Deps],
        store: ReportStore,
        rollup: AiRollup,
        users: UserStore,
        audit: AuditLog,
    ) -> None:
        self._deps, self._store, self._rollup = deps, store, rollup
        self._users, self._audit = users, audit
        self.jobs = JobStatus()
        self._waiting: str | None = None
        self._stopped: str | None = None  # the month it gave up on (no longer whole)

    def switched(self) -> None:
        """The switch changed: start again from a clean state on the next tick."""
        self.jobs.ok(JOB)
        self._waiting = self._stopped = None

    def tick(self) -> None:
        deps, now = self._deps(), clock.now()
        owner_id = owner(deps.meta)
        name = last_month(deps.tz, now)
        if self._failing(name) is None:
            self.jobs.ok(JOB)  # a failure belongs to its month: another month's is not retried
        if owner_id is None or name == self._stopped:
            return
        if self._store.made(name, deps.tz, owner_id):
            self.jobs.ok(JOB)  # made, by the run or by its owner's hand
            return
        failed = self._failing(name)
        if failed is not None and now - failed.last_at < RETRY:
            return
        found = self._users.get(owner_id)
        off = None
        try:
            if found is not None:
                off = why_off(deps, self._rollup, found, name, now, self._store.lock.locked())
                if off is not None and off.reason in WAITS:
                    self._waiting = off.detail
                    self.jobs.ok(JOB)  # waiting, not failing: the next try comes after the wait
                    return
            self._waiting = None
            user = _may_run(found)
            r = generate(deps, self._store, self._rollup, user, name, now)
        except ReportBusyError as e:  # a person started one meanwhile: wait for it
            self._waiting = str(e)
            self.jobs.ok(JOB)
        except Exception as e:  # never silent (D236): both pages say it; retried hourly
            self._stopped = name if _stops(off) else None
            reason = (off.reason if off is not None
                      else "owner" if isinstance(e, ForbiddenError) else "error")  # fmt: skip
            extra = {"month": name, "reason": reason, "stopped": str(name == self._stopped).lower()}
            if off is not None and off.reason == "not_whole" and found is not None:
                # As many as the Reports notice judges, over the sources the run read.
                m = month(deps.tz, int(name[:4]), int(name[5:]))
                read = report_sources(permitted_sources(deps.meta, found), deps.sources, m)
                extra |= {"sources": str(len(off.not_whole)), "of": str(len(read))}
            self.jobs.failed(JOB, e, now, extra)
            log.warning("report.monthly_run_failed", month=name, **log_detail(e))
            what = {"month": name, "run": "monthly", "error": type(e).__name__}
            self._audit.write("report.generate", "failure", owner_id, None, what)
        else:
            self.jobs.ok(JOB)
            self._audit.write("report.generate", "success", owner_id, None, {
                "report_id": r.report_id, "month": r.month, "timezone": r.timezone,
                "sources": r.sources_in_scope, "template_version": r.template_version,
                "sha256": r.sha256, "run": "monthly",
            })  # fmt: skip

    def state(self) -> RunState:
        deps = self._deps()
        owner_id = owner(deps.meta)
        name = last_month(deps.tz, clock.now())
        try:
            opens: datetime | None = opens_at(month(deps.tz, int(name[:4]), int(name[5:])))
        except ReportZoneError:
            opens = None
        if owner_id is None:
            return RunState(None, name, "off", opens_at=opens, timezone=deps.tz)
        found = self._users.get(owner_id)
        who = None if found is None else found.username
        made = self._store.made(name, deps.tz, owner_id)
        failing = None if made else self._failing(name)
        state: State = "made" if made else "failing" if failing else "waiting"
        return RunState(who, name, state, detail=None if made or failing else self._waiting,
                        report_id=made, failure=failing, opens_at=opens,
                        timezone=deps.tz)  # fmt: skip

    def failures(self) -> list[Failure]:
        """For Health: the run's failure for last month, if any (the record Reports shows)."""
        found = self._failing(last_month(self._deps().tz, clock.now()))
        return [] if found is None else [found]

    def _failing(self, name: str) -> Failure | None:
        """The run's failure for month `name`; another month's is not shown or retried."""
        found = self.jobs.failing(JOB)
        return found[0] if found and found[0].extra.get("month") == name else None
