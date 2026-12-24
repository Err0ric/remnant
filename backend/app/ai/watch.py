"""AI watch (ADR-0015 rows 9 and 13): one alert for first sightings of AI use that is not
approved, and one for records with sensitive-data signals, per check.

Every check also raises review items on Alerts (ADR-0035 row 11, ADR-0037 row 13), whether
or not alert messages are on: one per service or MCP server that is not approved or not
reviewed yet, one per person and day with sensitive-data signals, and one per agent change.
Hourly, the detections (ADR-0055, `app.ai.detections`) raise one item per rule, person,
and hour.

Runs as the system over every source, like the quiet-source watch (ADR-0014): it reads
only what it needs (service host, person, machine, MCP server name, sensitive counts)
from events received since the last check, and alerts carry a summary, never content.
A first sighting is a (kind, name, person or machine) the watch has not seen before;
sightings are kept, so restarts do not repeat alerts.
"""

from __future__ import annotations

import json
import time as timer
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

import structlog

from app.ai import detections, flags
from app.ai.addresses import address_sql
from app.ai.agents import agents
from app.ai.catalog import NON_USAGE
from app.ai.detections import Settings as DetectionSettings
from app.ai.identity import by_person, page_map
from app.ai.usage import (
    HOST_EXPR,
    MACHINE_EXPR,
    MCP_EXPR,
    NO_MCP_NAMES,
    USE_ROW,
    WHO_EXPR,
    _values,
)
from app.ai.watch_base import (
    AGENT_CHECK_EVERY,
    LOOKBACK_FIRST_RUN,
    SLICE,
    WatchBase,
    _parse,
    device_list,
)
from app.alerts.external_cap import MAX_TARGETS
from app.core.errors import (
    AppError,
    ParamInvalidError,
    QueryMemoryError,
    QueryTimeoutError,
    log_detail,
)
from app.core.net import is_ip
from app.engine.ai_hosts import counted_row
from app.engine.duckdb import QueryScope
from app.engine.persons import person_sql

log = structlog.get_logger(__name__)

BATCH = 20_000  # rows read per slice; the cursor moves past what was read
LEAST = timedelta(minutes=1)  # a slice too heavy to read is cut down to this
GIVE_UP = 5  # tries at the smallest slice before it is left out, which Health says
CATCH_UP_S = 10.0  # seconds a round may spend on slices; the next one goes on
# With nothing newer the cursor follows the clock this far behind: a line is written a
# little after the time it carries as received.
SETTLED = timedelta(minutes=5)
RETRY = timedelta(seconds=30)
RETRY_MAX = timedelta(minutes=30)
SKIPPED = "ai.watch_skipped"  # its audit row: the times a check left out
REVIEW_WINDOW = timedelta(days=7)
WORK_DAYS = (0, 1, 2, 3, 4)


@dataclass(frozen=True, slots=True)
class WatchSettings:
    enabled: bool
    include_unreviewed: bool
    sensitive: bool
    target_ids: list[str]
    updated_at: str | None
    updated_by: str | None
    agents: bool = False  # alert when an AI agent changes (ADR-0020 row 3)
    # Working hours for the After hours flag (D283), in the install's time zone.
    work_days: list[int] = field(default_factory=lambda: list(WORK_DAYS))
    work_start: str = "08:00"
    work_end: str = "18:00"
    # Each detection's switch and settings (ADR-0055).
    detections: DetectionSettings = field(default_factory=DetectionSettings)

    def hours(self, tz: str) -> flags.WorkingHours:
        return flags.hours(self.work_days, self.work_start, self.work_end, tz)


@dataclass(frozen=True, slots=True)
class Progress:
    """How far the check of new events has read, and what it left out in REVIEW_WINDOW."""

    upto: datetime
    skipped: list[tuple[datetime, datetime]]


@dataclass(slots=True)
class _Review:
    """One service or MCP server that needs review, across a check's rows."""

    label: str
    status: str
    people: set[str] = field(default_factory=set)
    # Seen with no person named, in the order seen (the review lists the newest first);
    # a dict as an ordered set.
    devices: dict[str, None] = field(default_factory=dict)
    matched: set[str] = field(default_factory=set)  # devices seen with a person
    sources: set[str] = field(default_factory=set)
    # The addresses each device with no person was seen at (owner review, item 8).
    seen: dict[str, set[str]] = field(default_factory=dict)

    def add_device(self, machine: str) -> None:
        """Add a device, or move it to the end when seen again: rows come oldest first."""
        self.devices.pop(machine, None)
        self.devices[machine] = None

    def newest_first(self) -> None:
        """Devices added oldest first (the 30-second check reads rows by time observed),
        listed newest first, the order the hourly review lists them in."""
        self.devices = dict.fromkeys(reversed(list(self.devices)))

    def saw(self, machine: str, ip: object) -> None:
        if ip:
            self.seen.setdefault(machine, set()).add(str(ip))


def _device_words(device: str, ips: set[str]) -> str:
    """A device with no person as an alert names it: its host name and where it was seen."""
    at = sorted(ips - {device})
    if is_ip(device):
        return f"address {device} (no host name seen)"
    if not at:
        return f"{device} (no address seen)"
    return f"{device} at {', '.join(at[:3])}" + (" and more" if len(at) > 3 else "")


def _ts(value: datetime) -> str:
    return f"TIMESTAMPTZ '{value.astimezone(UTC).isoformat()}'"


class AiWatch(WatchBase):
    def settings(self) -> WatchSettings:
        with self._meta.connect() as con:
            r = con.execute("SELECT * FROM ai_watch WHERE id = 1").fetchone()
        if r is None:
            return WatchSettings(False, False, True, [], None, None)
        return WatchSettings(
            bool(r["enabled"]),
            bool(r["include_unreviewed"]),
            bool(r["sensitive"]),
            list(json.loads(r["target_ids"])),
            r["updated_at"],
            r["updated_by"],
            bool(r["agents"]),
            json.loads(r["work_days"]) if r["work_days"] else list(WORK_DAYS),
            r["work_start"] or "08:00",
            r["work_end"] or "18:00",
            detections.load(r["detections"]),
        )

    def configure(
        self,
        enabled: bool,
        include_unreviewed: bool,
        sensitive: bool,
        target_ids: list[str],
        actor: str,
        ip: str | None,
        agents: bool = False,
        hours: tuple[list[int], str, str] | None = None,
        rules: DetectionSettings | None = None,
    ) -> WatchSettings:
        """`hours`: working days, start, and end ("08:00"); `rules`: the detections' switches
        and settings. None keeps those saved."""
        wanted = sorted(set(target_ids))
        if len(wanted) > MAX_TARGETS:
            raise ParamInvalidError(f"At most {MAX_TARGETS} alert targets")
        before = self.settings()
        work = before.hours("UTC") if hours is None else flags.hours(*hours, "UTC")
        rules = before.detections if rules is None else detections.checked(rules)
        now = self._clock().astimezone(UTC).isoformat()
        with self._meta.connect() as con:
            known = {r[0] for r in con.execute("SELECT target_id FROM alert_targets")}
            if set(wanted) - known:
                raise ParamInvalidError("Unknown alert target")
            con.execute(
                "INSERT INTO ai_watch (id, enabled, include_unreviewed, sensitive, target_ids,"
                " cursor, updated_at, updated_by, agents, work_days, work_start, work_end,"
                " detections) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET enabled = excluded.enabled,"
                " include_unreviewed = excluded.include_unreviewed,"
                " sensitive = excluded.sensitive, target_ids = excluded.target_ids,"
                " updated_at = excluded.updated_at, updated_by = excluded.updated_by,"
                " agents = excluded.agents, work_days = excluded.work_days,"
                " work_start = excluded.work_start, work_end = excluded.work_end,"
                " detections = excluded.detections",
                (
                    int(enabled),
                    int(include_unreviewed),
                    int(sensitive),
                    json.dumps(wanted),
                    now,  # first run starts from now: no flood of old sightings
                    now,
                    actor,
                    int(agents),
                    json.dumps(list(work.days)),
                    flags.hm(work.start),
                    flags.hm(work.end),
                    json.dumps(detections.plain(rules)),
                ),
            )
        after = self.settings()
        self._audit.write(
            "ai.watch_change",
            "success",
            actor,
            ip,
            {"from": _plain(before), "to": _plain(after)},
        )
        return after

    # --- checking ------------------------------------------------------------------------

    STEPS = ("events", "agents", "detections", "review")

    def tick(self) -> int:
        """Check events received since the last check; returns alert messages queued.

        Every check raises AI Watch items for the review queue on Alerts (ADR-0035 row 11,
        ADR-0037 row 13): a service or MCP server that is not approved (or not reviewed
        yet), a sensitive-data signal, an agent change. Messages go out only when the
        watch's alerts are turned on, as before.

        Four steps, each on its own (owner, 2026-11-03): new events (every check), agent
        changes, the detections (ADR-0055), and the hourly review. One failing step no
        longer stops the others; each failure is logged with its step, the engine's error
        class, and a safe message, and recorded in `jobs` for Health and the AI Watch
        panel."""
        sent = 0
        for step, run in self._steps():
            if self._waits(f"ai_watch.{step}"):
                continue
            try:
                sent += run()
            except Exception as exc:  # one step failing must not stop the others
                f = self.jobs.failed(f"ai_watch.{step}", exc, self._clock().astimezone(UTC))
                log.warning("ai_watch.step_failed", step=step, **log_detail(exc))
                if self.stops is not None:
                    self.stops.failing(
                        f"ai_watch:{step}", f"AI Watch: {step}",
                        describe(f.error, f.engine_error, f.detail), "health#ai-watch",
                        self.settings().target_ids,
                    )  # fmt: skip
            else:
                self.jobs.ok(f"ai_watch.{step}")
                if self.stops is not None:
                    self.stops.working(f"ai_watch:{step}", "health#ai-watch")
        return sent

    def check_now(self) -> list[tuple[str, str | None]]:
        """Every step at once, the hourly ones included, for "Check now" on Health:
        (step, None when it worked or the safe error detail)."""
        self._now = True
        self._reviewed_at = self._detected_at = None
        with self._meta.connect() as con:
            con.execute("UPDATE ai_watch SET agents_checked_at = NULL WHERE id = 1")
        try:
            self.tick()
        finally:
            self._now = False
        failing = {f.job: f for f in self.jobs.failing("ai_watch.")}
        out: list[tuple[str, str | None]] = []
        for step in self.STEPS:
            f = failing.get(f"ai_watch.{step}")
            out.append((step, None if f is None else describe(f.error, f.engine_error, f.detail)))
        return out

    def _waits(self, job: str) -> bool:
        """A step that failed is tried in the next two rounds, then after 1, 2, 4 minutes and so on
        up to RETRY_MAX: one that fails for a while must not load the server at every round."""
        failing = {f.job: f for f in self.jobs.failing(job)}
        f = failing.get(job)
        if f is None or f.count < 3 or self._now:
            return False
        wait = min(RETRY * 2 ** min(f.count - 2, 10), RETRY_MAX)
        return bool(self._clock().astimezone(UTC) - f.last_at < wait)

    def _steps(self) -> list[tuple[str, Callable[[], int]]]:
        s = self.settings()
        now = self._clock().astimezone(UTC)

        def review() -> int:
            self._reconcile(now)
            return 0

        return [
            ("events", lambda: self._check_events(s, now)),
            ("agents", lambda: self._agents(s, now)),
            # After agents: a burst item of the same hour takes rule 5's hit (ADR-0055).
            ("detections", lambda: self._detections(s, now)),
            ("review", review),
        ]

    def _check_events(self, s: WatchSettings, now: datetime) -> int:
        with self._meta.connect() as con:
            # The cursor lives in the settings row; make it before the first check.
            con.execute(
                "INSERT OR IGNORE INTO ai_watch (id, enabled, include_unreviewed, sensitive,"
                " target_ids, cursor, updated_at) VALUES (1, 0, 0, 1, '[]', ?, ?)",
                ((now - LOOKBACK_FIRST_RUN).isoformat(), now.isoformat()),
            )
            row = con.execute("SELECT cursor FROM ai_watch WHERE id = 1").fetchone()
        since = _parse(row["cursor"] if row else None) or now - LOOKBACK_FIRST_RUN
        rows, upto = self._new_rows(since, now)
        services = {sv.id: sv for sv in self._catalog.services()}
        rules = self._catalog.mcp_rules()
        fresh_ai: list[str] = []
        sensitive: dict[str, dict[str, int]] = {}
        # Claude Code sends to the Anthropic API; a service cleared for Confidential data
        # (ADR-0020 row 4) is where sensitive data may go, so it is not an alert or item.
        api = services.get("anthropic_api")
        sensitive_ok = not (api is not None and api.data_level == "confidential")
        review: dict[tuple[str, str], _Review] = {}
        for src, kind, name, who, machine, observed, sens, ip in rows:
            seen = _parse(str(observed)) if observed is not None else None
            subject = str(who or machine or "unknown")
            if kind == "sensitive":
                counts = sensitive.setdefault(subject, {})
                for cat, n in _cats(sens).items():
                    counts[cat] = counts.get(cat, 0) + n
                # Items are per person and the day the signal was received.
                if sensitive_ok:
                    day = (seen or now).date().isoformat()
                    self._raise_sensitive(
                        subject, _cats(sens), [str(src)], since, now, day=day,
                        machine=not who and bool(machine),
                    )  # fmt: skip
                continue
            if kind == "service":
                svc = services.get(str(name))
                if svc is not None and svc.kind == NON_USAGE:
                    continue  # a vendor tag on another site is not AI use
                status = svc.status if svc else "unreviewed"
                label = svc.name if svc else str(name)
            else:
                status = self._catalog.mcp_status(str(name), rules)
                label = f"MCP {name}"
            if status == "approved":
                continue
            r = review.setdefault((str(kind), str(name)), _Review(label, str(status)))
            if who:
                r.people.add(str(who))
                if machine:
                    r.matched.add(str(machine))
            elif machine:
                r.add_device(str(machine))
                r.saw(str(machine), ip)
            r.sources.add(str(src))
            if status == "unreviewed" and not s.include_unreviewed:
                continue
            if self._first(kind, str(name), subject, now):
                fresh_ai.append(
                    f"{label} by {subject}"
                    + (" (not approved)" if status == "not_approved" else "")
                )
        for (kind, name), r in review.items():
            r.newest_first()
            self._raise_use(kind, name, r, since, now)
        if not sensitive_ok:
            sensitive = {}
        sent = 0
        if s.enabled and fresh_ai:
            high = any(line.endswith(" (not approved)") for line in fresh_ai)
            self._alert("ai_new", fresh_ai, s.target_ids, since, now, "high" if high else "medium")
            sent += 1
        if s.enabled and sensitive and s.sensitive:
            lines = [
                f"{who}: " + ", ".join(f"{c} x{n}" for c, n in sorted(cats.items()))
                for who, cats in sorted(sensitive.items())
            ]
            self._alert("ai_sensitive", lines, s.target_ids, since, now, "high")
            sent += 1
        with self._meta.connect() as con:
            con.execute("UPDATE ai_watch SET cursor = ? WHERE id = 1", (upto.isoformat(),))
        return sent

    def _new_rows(self, since: datetime, now: datetime) -> tuple[list[list[Any]], datetime]:
        """The rows of AI use received after `since`, oldest first, and the time they are read
        up to, where the next check goes on: a slice at a time, for as long as a round may
        take. A slice too heavy for the server is tried again smaller. Raises only when
        nothing at all could be read."""
        began, at, rows = timer.monotonic(), since, list[list[Any]]()
        while True:
            upto = at + self._slice
            last = upto >= now  # with no end: every line received so far
            try:
                got = self._engine.run(
                    self._sql(at, None if last else upto), QueryScope(sources=None), timeout_s=30.0
                ).rows
            except (QueryMemoryError, QueryTimeoutError) as exc:
                end = max(at, now) if last else upto
                if self._too_heavy(at, end, exc):
                    at = end  # left out, and said so
                elif at == since:
                    raise
                break
            self._slice, self._tries = min(self._slice * 2, SLICE), 0
            newest = max((t for r in got if (t := _parse(str(r[5])))), default=at)
            if len(got) == BATCH:
                # Cut at the limit: the last instant may be cut in the middle, so it is read
                # again, unless it is all there is.
                whole = [r for r in got if _parse(str(r[5])) != newest]
                got = whole or got
                at = max(t for r in got if (t := _parse(str(r[5]))))
            else:
                at = max(newest, now - SETTLED, at) if last else upto
            rows += got
            if last or len(rows) >= BATCH or timer.monotonic() - began > CATCH_UP_S:
                break
        return rows, at

    def _too_heavy(self, at: datetime, upto: datetime, exc: AppError) -> bool:
        """After a slice the server could not read: a smaller one next time. At the smallest,
        after GIVE_UP tries, True: it is left out, in the audit log and on Health."""
        if upto - at > LEAST:
            self._slice = max((upto - at) / 4, LEAST)
            return False
        self._tries += 1
        if self._tries < GIVE_UP:
            return False
        self._tries = 0
        log.warning("ai_watch.skipped", start=at.isoformat(), end=upto.isoformat(),
                    **log_detail(exc))  # fmt: skip
        self._audit.write(
            SKIPPED, "failure", None, None,
            {"start": at.isoformat(), "end": upto.isoformat(), "reason": type(exc).__name__},
        )  # fmt: skip
        return True

    def progress(self) -> Progress | None:
        """How far the check of new events has read, for Health; None before the first."""
        with self._meta.connect() as con:
            row = con.execute("SELECT cursor FROM ai_watch WHERE id = 1").fetchone()
            left = con.execute(
                "SELECT detail FROM audit_log WHERE action = ? AND ts > ? ORDER BY audit_id",
                (SKIPPED, (self._clock().astimezone(UTC) - REVIEW_WINDOW).isoformat()),
            ).fetchall()
        upto = _parse(row["cursor"] if row else None)
        if upto is None:
            return None
        skipped = [json.loads(r["detail"]) for r in left]
        return Progress(
            upto,
            [
                (datetime.fromisoformat(d["start"]), datetime.fromisoformat(d["end"]))
                for d in skipped
            ],
        )

    def _reconcile(self, now: datetime) -> None:
        if self._usage is None or self._items is None:
            return
        if self._reviewed_at is not None and now - self._reviewed_at < AGENT_CHECK_EVERY:
            return
        # Hourly, and also after a failure: a failing review is tried again next hour, not
        # every 30 seconds, and says so on Health meanwhile.
        self._reviewed_at = now
        since = now - REVIEW_WINDOW
        services = {sv.id: sv for sv in self._catalog.services()}
        for sid, sources, people, devices, matched, seen in self._usage.review(
            QueryScope(None, since, now)
        ):
            svc = services.get(str(sid))
            if svc is None or svc.kind == NON_USAGE or svc.status == "approved":
                continue
            r = _Review(svc.name, svc.status)
            r.people = {str(p) for p in people or []}
            r.devices = dict.fromkeys(str(d) for d in devices or [])
            r.matched = {str(m) for m in matched or []}
            r.sources = {str(x) for x in sources or []}
            for machine, ip in seen or []:
                r.saw(str(machine), ip)
            self._raise_use("service", str(sid), r, since, now, refresh=True)
        rules = self._catalog.mcp_rules()
        for name, sources, people, devices, matched in self._usage.review_mcp(
            QueryScope(None, since, now)
        ):
            status = self._catalog.mcp_status(str(name), rules)
            if status == "approved":
                continue
            r = _Review(f"MCP {name}", str(status))
            r.people = {str(p) for p in people or []}
            r.devices = dict.fromkeys(str(d) for d in devices or [])
            r.matched = {str(m) for m in matched or []}
            r.sources = {str(x) for x in sources or []}
            self._raise_use("mcp", str(name), r, since, now, refresh=True)
        # Sensitive data: every person and day with signals in the window has an item.
        days: dict[tuple[str, str], tuple[dict[str, int], set[str], set[bool]]] = {}
        sens_rows = self._engine.run(
            SENSITIVE_SQL, QueryScope(None, since, now), timeout_s=30.0
        ).rows
        for src, who, day, sens, by_machine in sens_rows:
            cats, srcs, how = days.setdefault((str(who), str(day)[:10]), ({}, set(), set()))
            for cat, n in _cats(sens).items():
                cats[cat] = cats.get(cat, 0) + n
            srcs.add(str(src))
            how.add(bool(by_machine))
        api = services.get("anthropic_api")
        if not (api is not None and api.data_level == "confidential"):
            for (who, day), (cats, srcs, how) in sorted(days.items()):
                self._raise_sensitive(
                    who, cats, sorted(srcs), since, now, day=day, refresh=True,
                    machine=how == {True} and who != "unknown",
                )  # fmt: skip
        # Agents have no approval status: Close on their item is the decision.
        for a in agents(self._engine, None, now):
            seen = _parse(a.last_seen)
            if seen is None or seen < since:
                continue
            owners = list(self._people(a.owners).values())  # each owner's names
            who = ", ".join(" / ".join(p) for p in owners) if owners else "no person matched"
            names = ", ".join(m.name for m in a.machines)
            where = f"; {'devices' if len(a.machines) > 1 else 'device'} {names}" if names else ""
            self._raise_agent(
                a.agent, "agent", a.label, f"In use; owner {who}{where}", now, refresh=True,
                count=len(owners),
            )  # fmt: skip

    def _people(self, names: Iterable[str]) -> dict[str, list[str]]:
        """Each person among `names` (one Identities key, `identity.people`) and the names
        they were seen under. Raised with no viewer, so only the links these names show
        are applied (`page_map` for no role): an item never joins two names through an
        account it does not name, and anyone who may read it reads every name it lists."""
        names = sorted(set(names))
        return by_person(names, page_map(self._identities(), None, names))

    # --- review items (ADR-0035 row 11) --------------------------------------------------

    def _raise_use(
        self,
        kind: str,
        name: str,
        r: _Review,
        since: datetime,
        now: datetime,
        refresh: bool = False,
    ) -> None:
        if self._items is None:
            return
        not_approved = r.status == "not_approved"
        state = "not approved" if not_approved else "not reviewed"
        people = sorted(r.people)
        persons = list(self._people(people).values())  # each person's names
        devices = [d for d in r.devices if d not in r.matched]
        # People and devices are never added into one number (owner, 2026-10-22).
        parts = []
        if persons:
            parts.append(
                f"{len(persons)} {'person' if len(persons) == 1 else 'people'}: "
                + ", ".join(" / ".join(p) for p in persons[:5])
                + (" and more" if len(persons) > 5 else "")
            )
        if devices:
            # The text names host names before address-only devices, newest first within
            # each, as the stored list does: a host name can name its person.
            first = [d for d in devices if not is_ip(d)] + [d for d in devices if is_ip(d)]
            parts.append(
                f"{len(devices)} {'device' if len(devices) == 1 else 'devices'} not matched to a"
                " person: "
                + ", ".join(_device_words(d, r.seen.get(d, set())) for d in first[:5])
                + (" and more" if len(devices) > 5 else "")
            )
        # Each device by its host name and the addresses it was seen at, every one a link on
        # Alerts (told apart by shape there): a device known only by its address is that.
        named = device_list(devices, r.seen)
        self._raise(
            f"{kind}:{name}",
            # Waiting for a decision, not necessarily new: the title says which decision.
            (
                f"AI service {state}: {r.label}"
                if kind == "service"
                else f"MCP server {state}: {name}"
            ),
            ref_id=f"{kind}:{name}",
            people=list(people),
            devices=named,
            devices_total=len(named),
            why="Not approved" if not_approved else "Not reviewed yet",
            detail=". ".join(parts),
            count=len(persons),
            sources=sorted(r.sources),
            range_start=since.isoformat(),
            range_end=now.isoformat(),
            # Breadth, for severity only: more than one person or unmatched device.
            severity="high" if not_approved and len(persons) + len(devices) > 1 else "medium",
            # Only the hourly 7-day check sees all of a service's use; a 30-second check
            # sees a slice, so it raises but never rewrites (owner, 2026-10-23).
            refresh=refresh,
            # The hourly review's 7 days are all the item counts: its range is replaced.
            window=refresh,
        )

    def _raise_sensitive(
        self,
        who: str,
        cats: dict[str, int],
        sources: list[str],
        since: datetime,
        now: datetime,
        day: str,
        refresh: bool = False,
        machine: bool = False,
    ) -> None:
        """`machine`: `who` is the machine's host name, no person was seen (D242)."""
        if self._items is None:
            return
        self._raise(
            f"sensitive:{who}",
            f"Sensitive data to AI: {who}",
            # One item per person and day the signals were received.
            ref_id=f"sensitive:{who}:{day}",
            people=None if machine else [who],
            devices=[who] if machine else None,
            why=", ".join(f"{c} x{n}" for c, n in sorted(cats.items())),
            count=sum(cats.values()),
            sources=sources,
            range_start=since.isoformat(),
            range_end=now.isoformat(),
            severity="high",
            refresh=refresh,
            # A person's day: the review's 7 days are not its evidence, so it keeps its start.
            window=False,
        )

    def _first(self, kind: str, name: str, subject: str, now: datetime) -> bool:
        with self._meta.connect() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO ai_sightings (kind, name, subject, first_seen)"
                " VALUES (?, ?, ?, ?)",
                (kind, name[:200], subject[:200], now.isoformat()),
            )
            return cur.rowcount == 1

    def _sql(self, since: datetime, upto: datetime | None = None) -> str:
        pairs = self._catalog.domain_table()
        after = f"time_observed > {_ts(since)}"
        if upto is not None:
            after += f" AND time_observed <= {_ts(upto)}"
        # A DNS record's line kind by its source's whole day, not by the rows after the
        # cursor: a check that reads a lookup's answers after its query (read last time)
        # must still see that query (D294). From the day before the cursor's, so a line that
        # arrives a little late is decided with its day too.
        day = datetime.combine(since.astimezone(UTC).date() - timedelta(days=1), time(0), UTC)
        kind = counted_row(_ts(day), _ts((upto or self._clock()) + timedelta(days=1)))
        return f"""
SELECT * FROM (
WITH cat(service_id, domain) AS (VALUES {_values(pairs)}),
h AS (
  SELECT source_id AS src, {HOST_EXPR} AS host, {WHO_EXPR} AS who,
         {MACHINE_EXPR} AS machine, {address_sql("src_endpoint_ip")} AS ip,
         time_observed AS obs, row_number() OVER () AS rid
  FROM events WHERE {after} AND {USE_ROW} AND {kind}
),
svc AS (
  SELECT src, 'service' AS kind, cat.service_id AS name, who, machine, obs, ip,
         row_number() OVER (PARTITION BY rid ORDER BY length(cat.domain) DESC) AS rn
  FROM h JOIN cat ON h.host = cat.domain OR ends_with(h.host, '.' || cat.domain)
)
SELECT src, kind, name, {person_sql("who")} AS who, machine, obs, CAST(NULL AS VARCHAR) AS sens, ip
FROM svc WHERE rn = 1
UNION ALL
SELECT src, 'mcp', name, who, machine, obs, NULL, NULL FROM (
  SELECT source_id AS src, {MCP_EXPR} AS name, {WHO_EXPR} AS who, device_hostname AS machine,
         time_observed AS obs
  FROM events WHERE {after} AND template_id = 'claude_code_otel'
  UNION ALL
  SELECT source_id, message, {WHO_EXPR}, device_hostname, time_observed
  FROM events WHERE {after} AND template_id = 'mcp_inventory'
) WHERE name IS NOT NULL AND lower(name) NOT IN {NO_MCP_NAMES}
UNION ALL
SELECT source_id, 'sensitive', NULL, {WHO_EXPR}, device_hostname, time_observed,
       json_extract(unmapped, '$.attr.sensitive')::VARCHAR, NULL
FROM events WHERE {after} AND template_id = 'claude_code_otel'
  AND TRY_CAST(json_extract_string(unmapped, '$.attr.sensitive_total') AS BIGINT) > 0
) ORDER BY obs
LIMIT {BATCH}"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


SENSITIVE_SQL = f"""
SELECT source_id, coalesce({WHO_EXPR}, device_hostname, 'unknown') AS who,
       CAST(time_observed AS DATE) AS day,
       json_extract(unmapped, '$.attr.sensitive')::VARCHAR AS sens,
       {WHO_EXPR} IS NULL AS by_machine
FROM events
WHERE template_id = 'claude_code_otel'
  AND TRY_CAST(json_extract_string(unmapped, '$.attr.sensitive_total') AS BIGINT) > 0
LIMIT 20000"""  # noqa: S608  # fixed SQL text


def _cats(sens: Any) -> dict[str, int]:
    """Sensitive-data categories and counts from a record (never the content)."""
    raw = json.loads(sens) if isinstance(sens, str) else (sens or {})
    return {str(c): int(n) for c, n in raw.items()}


def _plain(s: WatchSettings) -> dict[str, Any]:
    return {
        "enabled": s.enabled,
        "include_unreviewed": s.include_unreviewed,
        "sensitive": s.sensitive,
        "targets": s.target_ids,
        "agents": s.agents,
        "working_hours": [s.work_days, s.work_start, s.work_end],
        "detections": detections.plain(s.detections),
    }


def describe(error: str, engine_error: str | None, detail: str | None) -> str:
    """A failure in one line for Health: the message, or the classes when there is none."""
    kind = engine_error or error
    return f"{kind}: {detail}" if detail else kind
