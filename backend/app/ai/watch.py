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

import ipaddress
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

import structlog

from app.ai import alert_codes, detections, flags
from app.ai.agents import AgentStatus, agents
from app.ai.catalog import NON_USAGE, Catalog
from app.ai.detections import Settings as DetectionSettings
from app.ai.internal_tools import counted
from app.ai.test_records import HOOKS
from app.ai.usage import (
    HOST_EXPR,
    MACHINE_EXPR,
    MCP_EXPR,
    NO_MCP_NAMES,
    USE_ROW,
    WHO_EXPR,
    Usage,
    _values,
)
from app.alerts.dispatch import AlertDispatcher
from app.alerts.items import AlertItem, AlertItems
from app.alerts.render import Alert
from app.alerts.stops import DetectionStops
from app.core import clock
from app.core.branding import PRODUCT_NAME
from app.core.errors import ParamInvalidError, log_detail
from app.core.job_status import JobStatus
from app.engine.ai_hosts import counted_row
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.persons import person_sql
from app.meta.audit import AuditLog
from app.meta.db import MetaDB
from app.search.addresses import address_sql
from app.search.identity import IdentityMap, by_person, page_map

log = structlog.get_logger(__name__)

MAX_TARGETS = 10
BATCH = 20_000  # rows read per check; the cursor moves past what was read
LOOKBACK_FIRST_RUN = timedelta(hours=1)
AGENT_CHECK_EVERY = timedelta(hours=1)
BLOCKED_LINE = " blocked or failed tool calls in an hour "  # in the line, for its severity
ON_BURST = "mcp_failures on burst"  # an agent's hour whose rule 5 hit a burst item carries


def is_mcp_item(kind: str, name: str) -> bool:
    """An MCP server, or a tool named `mcp__<server>__<tool>` (ADR-0043 row 8). Any other
    tool is built in: Claude Code adds built-ins with its updates, so there is no list."""
    return kind == "MCP server" or name.startswith("mcp__")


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


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def device_list(devices: list[str], seen: dict[str, set[str]]) -> list[str]:
    """What an item lists of its devices, in the order kept when it is cut at 20 (owner,
    2026-11-14): host names first, newest first as the review lists them, since a host
    name can name its person (the hooks plugin) and an address cannot; then the addresses
    those hosts were seen at, in the same order; then devices known only by an address."""
    hosts = [d for d in devices if not _is_ip(d)]
    out = dict.fromkeys(hosts)
    for d in hosts:
        out.update(dict.fromkeys(sorted(seen.get(d, set()) - {d})))
    out.update(dict.fromkeys(d for d in devices if _is_ip(d)))
    return list(out)


def _device_words(device: str, ips: set[str]) -> str:
    """A device with no person as an alert names it: its host name and where it was seen."""
    at = sorted(ips - {device})
    if _is_ip(device):
        return f"address {device} (no host name seen)"
    if not at:
        return f"{device} (no address seen)"
    return f"{device} at {', '.join(at[:3])}" + (" and more" if len(at) > 3 else "")


def _ts(value: datetime) -> str:
    return f"TIMESTAMPTZ '{value.astimezone(UTC).isoformat()}'"


class AiWatch:
    def __init__(
        self,
        meta: MetaDB,
        engine: QueryEngine,
        catalog: Catalog,
        dispatcher: AlertDispatcher,
        audit: AuditLog,
        link: str | None,
        clock: Callable[[], datetime] = lambda: clock.now(),
        items: AlertItems | None = None,
        agent_sources: Callable[[], list[str]] = list,
        usage: Usage | None = None,
        learning_days: int = 14,
        blocked_burst: int = 10,
        identities: Callable[[], IdentityMap] = IdentityMap,
        tz: str = "UTC",
    ) -> None:
        self._identities = identities  # the whole Identities map (`IdentityStore.load`)
        self._tz = tz  # the install's time zone: rule 7's day starts at its midnight
        self._detected_at: datetime | None = None
        self._items = items
        # ADR-0043: a new agent's "changed" alerts wait this long; this many blocked or
        # failed tool calls in an hour for one agent is a high alert.
        self._learning_days = learning_days
        self._blocked_burst = blocked_burst
        # Hourly, every service in use in the last REVIEW_WINDOW that is not approved gets
        # an item if it has none, so a decision is never skipped because its events came
        # before the watch's cursor (owner, 2026-10-23).
        self._usage = usage
        self._reviewed_at: datetime | None = None
        # Agent changes come from telemetry sources: an agent item is restricted for a
        # viewer who cannot read them.
        self._agent_sources = agent_sources
        self._meta = meta
        self._engine = engine
        self._catalog = catalog
        self._dispatcher = dispatcher
        self._audit = audit
        self._link = link
        self._clock = clock
        # Which steps are failing, for Health and the AI Watch panel (owner, 2026-11-03).
        self.jobs = JobStatus()
        self.stops: DetectionStops | None = None  # set by the app (D33 as amended)

    def now(self) -> datetime:
        """The watch's clock, which AI Watch's summary uses too (settable in tests)."""
        return self._clock()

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
        self._reviewed_at = self._detected_at = None
        with self._meta.connect() as con:
            con.execute("UPDATE ai_watch SET agents_checked_at = NULL WHERE id = 1")
        self.tick()
        failing = {f.job: f for f in self.jobs.failing("ai_watch.")}
        out: list[tuple[str, str | None]] = []
        for step in self.STEPS:
            f = failing.get(f"ai_watch.{step}")
            out.append((step, None if f is None else describe(f.error, f.engine_error, f.detail)))
        return out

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
        scope = QueryScope(sources=None)
        rows = self._engine.run(self._sql(since), scope, timeout_s=30.0).rows
        newest = since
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
            if seen and seen > newest:
                newest = seen
            subject = str(who or machine or "unknown")
            if kind == "sensitive":
                counts = sensitive.setdefault(subject, {})
                for cat, n in (json.loads(sens) if isinstance(sens, str) else (sens or {})).items():
                    counts[str(cat)] = counts.get(str(cat), 0) + int(n)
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
            con.execute("UPDATE ai_watch SET cursor = ? WHERE id = 1", (newest.isoformat(),))
        return sent

    def _catalog_service(self, sid: str) -> Any:
        return next((sv for sv in self._catalog.services() if sv.id == sid), None)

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
        api = self._catalog_service("anthropic_api")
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
            first = [d for d in devices if not _is_ip(d)] + [d for d in devices if _is_ip(d)]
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

    def _agents(self, s: WatchSettings, now: datetime) -> int:
        """Hourly: an item per agent change, and one alert listing changes not alerted
        before when agent alerts are on (ADR-0020 row 3)."""
        with self._meta.connect() as con:
            row = con.execute("SELECT agents_checked_at FROM ai_watch WHERE id = 1").fetchone()
        last = _parse(row["agents_checked_at"] if row else None)
        if last is not None and now - last < AGENT_CHECK_EVERY:
            return 0
        lines: list[str] = []
        for a in agents(self._engine, None, now):
            # The label names the person when there is one (D185).
            who = f" ({', '.join(a.owners)})" if a.owners and a.kind != "Claude Code" else ""
            if a.state == "new":  # a new agent is a change too (QA F12); once per agent
                if self._agent_first(a.agent, "agent", "first seen", now):
                    lines.append(f"{a.label}{who}: new agent")
                    self._raise_agent(a.agent, "agent", a.label, f"{a.label}{who}: new agent", now)
                continue
            if a.state != "changed":
                continue
            learning = self._learning(a, now)
            for item in a.new_items:
                if not self._agent_first(a.agent, item["kind"], item["name"], now):
                    continue
                # Recorded either way, for the baseline and the Agents page (ADR-0043).
                mcp = is_mcp_item(item["kind"], item["name"])
                if not mcp and (item["kind"] == "Tool" or learning):
                    continue  # a built-in tool never alerts; others wait out the learning
                line = f"{a.label}{who}: new {item['kind']} {item['name']}"
                item_ = self._raise_agent(
                    a.agent, f"{item['kind']}:{item['name']}", a.label, line, now
                )
                if item_ is None or item_.fresh or item_.rose:
                    lines.append(line)
            if learning:
                continue  # no busy-hour alert while the agent's usual hour is still forming
            if a.recent_peak is not None and self._agent_first(
                a.agent, "busy hour", now.date().isoformat(), now
            ):
                line = (
                    f"{a.label}{who}: {a.recent_peak} events in an hour"
                    f" (usual busiest {a.usual_peak})"
                )
                lines.append(line)
                self._raise_agent(a.agent, f"busy:{now.date()}", a.label, line, now)
        extra = self._account_and_blocked(now)
        lines += extra
        # A burst of blocked or failed calls is high (ADR-0043 row 12); the rest medium.
        high = any(BLOCKED_LINE in line for line in extra)
        with self._meta.connect() as con:
            con.execute(
                "UPDATE ai_watch SET agents_checked_at = ? WHERE id = 1", (now.isoformat(),)
            )
        if not lines or not (s.enabled and s.agents):
            return 0
        self._alert(
            "ai_agent", lines, s.target_ids, now - AGENT_CHECK_EVERY, now,
            "high" if high else "medium",
        )  # fmt: skip
        return 1

    def _account_and_blocked(self, now: datetime) -> list[str]:
        """The last hour's personal Claude accounts on company devices (medium, once per
        account and device) and bursts of blocked or failed tool calls (high, grouped per
        agent and day), ADR-0043 rows 11 and 12. Not silenced by the learning period."""
        if self._items is None:
            return []
        scope = QueryScope(None, now - AGENT_CHECK_EVERY, now)
        out: list[str] = []
        domains = [d.lower() for d in self._identities().domains]
        if domains:
            for email, device in self._engine.run(PERSONAL_SQL, scope, timeout_s=30.0).rows:
                at = str(email).rsplit("@", 1)[-1]
                if not device or at in domains:
                    continue
                line = f"Personal Claude account {email} on {device}"
                item = self._raise(
                    f"account:{email}", line, ref_id=f"personal:{email}:{device}",
                    why=line, people=[str(email)], devices=[str(device)], severity="medium",
                    sources=self._agent_sources(), range_end=now.isoformat(),
                )  # fmt: skip
                if item.fresh:
                    out.append(line)
        rows = self._engine.run(
            BLOCKED_SQL, scope, {"burst": self._blocked_burst}, timeout_s=30.0
        ).rows
        for agent, n, by_machine in rows:
            who = str(agent)[3:]
            line = f"{n}{BLOCKED_LINE}by Claude Code for {who}"
            item = self._raise(
                f"agent:{agent}", f"AI agent: blocked or failed calls, {who}",
                why=line, count=int(n), severity="high", sources=self._agent_sources(),
                people=[who] if "@" in who else None, range_end=now.isoformat(),
                # Keyed by its machine when no person was seen (D242: shown as one).
                devices=[who] if by_machine and who != "?" else None,
                group=(f"agent:{agent}", "blocked_calls"), change=line,
            )  # fmt: skip
            if item.fresh or item.rose:
                out.append(line)
        return out

    def _detections(self, s: WatchSettings, now: datetime) -> int:
        """Hourly: the detections (ADR-0055) over what arrived since the last check, one item
        per rule, person, and hour. Items only: no message goes to alert targets."""
        # Part of AI Watch: off with its switch, as the page says (UI gate of 716).
        if self._items is None or not s.enabled:
            return 0
        if self._detected_at is not None and now - self._detected_at < AGENT_CHECK_EVERY:
            return 0
        self._detected_at = now  # a failing check is tried again next hour, not every 30 s
        with self._meta.connect() as con:
            row = con.execute("SELECT detections_cursor FROM ai_watch WHERE id = 1").fetchone()
        since = _parse(row["detections_cursor"] if row else None) or now - LOOKBACK_FIRST_RUN
        ai = sorted(sv.id for sv in self._catalog.services() if sv.kind != NON_USAGE)
        d = s.detections
        for hit in detections.check(
            self._engine, d, since - detections.OVERLAP, now, self._tz,
            self._catalog.domain_table(), ai, self._identities().domains,
        ):  # fmt: skip
            self._raise_detection(hit, detections.line(hit, d), now)
        with self._meta.connect() as con:
            con.execute(
                "UPDATE ai_watch SET detections_cursor = ? WHERE id = 1", (now.isoformat(),)
            )
        return 0

    def _raise_detection(self, hit: detections.Hit, line: str, now: datetime) -> None:
        """One item per rule, person (or device), and hour, keyed by the rule: its subject
        `<rule>:<who>`, so a mute or an Approved close is of that rule only. Rule 6 is raised
        once per session (a later hour's crossing of the same session adds nothing), and a
        rule 7 item lists the addresses and machines its contacts came from and the paste
        sites they reached, for its drill. A check that reads the same rows again brings the
        item's count, devices, and range up to date (`refresh`): the rows judged whole are
        its whole evidence (`window`)."""
        subject, hour = f"{hit.rule}:{hit.who}", hit.hour()
        if hit.rule == detections.MCP_FAILURES and self._carried(hit, now):
            return
        key = f"session:{hit.session}" if hit.session else hour
        devices = device_list(sorted(hit.seen), {}) if hit.seen else []
        if hit.by_machine and hit.who != "?":
            devices = [hit.who, *(x for x in devices if x != hit.who)]
        self._raise(
            subject, f"{detections.TITLE[hit.rule]}: {hit.who}", ref_id=f"{subject}:{key}",
            why=line, count=hit.count, severity=detections.SEVERITY[hit.rule],
            sources=sorted(hit.sources), range_start=hit.first.isoformat(),
            range_end=hit.last.isoformat(),
            people=None if hit.by_machine or hit.who == "?" else [hit.who],
            devices=devices or None, devices_total=len(devices) if devices else None,
            hosts=sorted(hit.what) if hit.rule in detections.MATCHED_IDS else None,
            mark=(detections.SERVICE.get(hit.rule), hour, sorted(hit.rows)),
            group=(f"{subject}:{hour}", hit.rule), change=line, refresh=True, window=True,
        )  # fmt: skip

    def _carried(self, hit: detections.Hit, now: datetime) -> bool:
        """Is this rule 5 hit carried by the burst item of its agent and hour? Once noted on
        one, it stays carried, however far that item's times move as the burst grows: a
        later check that reads the session again raises no second item (ADR-0055 rule 5)."""
        agent, hour = f"cc|{hit.who}", hit.hour()
        with self._meta.connect() as con:
            noted = con.execute(
                "SELECT 1 FROM ai_agent_items WHERE agent = ? AND item_kind = ? AND item = ?",
                (agent[:300], ON_BURST, hour),
            ).fetchone()
        if noted is not None:
            return True
        if not self._on_burst(hit):
            return False
        self._agent_first(agent, ON_BURST, hour, now)
        return True

    def _on_burst(self, hit: detections.Hit) -> bool:
        """Rule 5 (ADR-0055): when the burst alert (blocked or failed calls in an hour)
        already has an item for this agent and hour, that item says "after a call to MCP
        server X" instead of a second item being raised. The burst check reads the hour
        before it, so its item for the hit was raised or grown within the hour after it."""
        assert self._items is not None
        agent = f"agent:cc|{hit.who}"
        if alert_codes.codes_on(self._meta):
            agent = (
                alert_codes.Coder(
                    self._items.refs, agent, [], [], [hit.who] if hit.by_machine else []
                ).key(agent)
                or agent
            )
        lo, hi = hit.at.isoformat(), (hit.at + AGENT_CHECK_EVERY).isoformat()
        what = ", ".join(sorted(hit.what))
        return self._items.note(
            "ai_watch", agent, "blocked_calls", (lo, hi), f"After a call to MCP server {what}."
        )

    def _learning(self, a: AgentStatus, now: datetime) -> bool:
        """Is this agent in its learning period (ADR-0043 row 7)? From when it was first
        recorded as new, else its first event in the baseline window."""
        if self._learning_days <= 0:
            return False
        with self._meta.connect() as con:
            r = con.execute(
                "SELECT first_seen FROM ai_agent_items WHERE agent = ? AND item_kind = 'agent'",
                (a.agent[:300],),
            ).fetchone()
        first = _parse(r["first_seen"] if r else None) or _parse(a.first_seen)
        return first is not None and now - first < timedelta(days=self._learning_days)

    def _raise_agent(
        self,
        agent: str,
        what: str,
        label: str,
        line: str,
        now: datetime,
        refresh: bool = False,
        count: int | None = None,
    ) -> AlertItem | None:
        """`what` "agent" is the agent's standing review item (one per agent, closed when
        someone decides); anything else is a change, grouped per agent, rule, and day
        (ADR-0043 row 1)."""
        if self._items is None:
            return None
        rule = (
            None
            if what == "agent"
            else "agent_busy"
            if what.startswith("busy:")
            else "agent_change"
        )
        return self._raise(
            f"agent:{agent}",
            f"AI agent changed: {label}" if what != "agent" else f"AI agent not reviewed: {label}",
            ref_id=f"agent:{agent}:{what}",
            # A Claude Code agent is keyed by its person, or its device when none was seen.
            people=[agent[3:]] if agent.startswith("cc|") and "@" in agent else None,
            why=line,
            count=count,
            sources=self._agent_sources(),
            range_end=now.isoformat(),
            severity="medium",
            refresh=refresh,
            window=False,  # no start given: an agent's item keeps when it was first raised
            group=(f"agent:{agent}", rule) if rule else None,
            change=line,
        )

    def _raise(self, subject: str, title: str, **kw: Any) -> AlertItem:
        """Raise an AI Watch item that stores no name (D242, app.ai.alert_codes): each
        person in its keys and lines is a reference, and every person it codes is kept in
        its people, so reading it names them again for a viewer who may see them. Until
        the start rewrite has completed, items are stored as before."""
        assert self._items is not None
        if not alert_codes.codes_on(self._meta):
            return self._items.raise_item("ai_watch", subject, title, **kw)
        texts = [title, *(kw.get(k) for k in ("detail", "why", "change"))]
        c = alert_codes.Coder(self._items.refs, subject, kw.pop("people", None) or [], texts,
                  kw.get("devices") or [])  # fmt: skip
        for k in ("detail", "why", "change"):
            if kw.get(k) is not None:
                kw[k] = c.text(kw[k])
        kw["ref_id"] = c.key(kw.get("ref_id"))
        if kw.get("group") is not None:
            kw["group"] = (c.key(kw["group"][0]), kw["group"][1])
        return self._items.raise_item(
            "ai_watch", c.key(subject) or "", c.text(title) or "",
            people=c.all_people() or None, **kw,
        )  # fmt: skip

    def _agent_first(self, agent: str, kind: str, item: str, now: datetime) -> bool:
        with self._meta.connect() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO ai_agent_items (agent, item_kind, item, first_seen)"
                " VALUES (?, ?, ?, ?)",
                (agent[:300], kind[:40], item[:200], now.isoformat()),
            )
            return cur.rowcount == 1

    def _first(self, kind: str, name: str, subject: str, now: datetime) -> bool:
        with self._meta.connect() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO ai_sightings (kind, name, subject, first_seen)"
                " VALUES (?, ?, ?, ?)",
                (kind, name[:200], subject[:200], now.isoformat()),
            )
            return cur.rowcount == 1

    def _alert(
        self,
        kind: str,
        lines: list[str],
        targets: list[str],
        since: datetime,
        now: datetime,
        severity: str = "medium",
    ) -> None:
        """Messages to alert targets carry only a reference and a link (D242, replaces
        ADR-0029 G5's per-target checkbox): the kind, the severity, how many items are new
        or changed, and a link to Alerts. No line, person, machine, service, or MCP name
        leaves. The audit row keeps the lines as the watch saw them."""
        self._audit.write(
            {"ai_new": "ai.sighting", "ai_agent": "ai.agent_change"}.get(kind, "ai.sensitive"),
            "success",
            None,
            None,
            {"count": len(lines), "items": lines[:50]},
        )
        if not targets:
            return
        n = len(lines)
        alert = Alert(
            kind="ai_new"
            if kind == "ai_new"
            else "ai_agent"
            if kind == "ai_agent"
            else "ai_sensitive",
            title="AI watch alert",
            detail=f"{n} new or changed {'item' if n == 1 else 'items'}; open Alerts to see them",
            count=n,
            reason=None,
            range_start=since.isoformat(),
            range_end=now.isoformat(),
            link=f"{self._link}/alerts" if self._link else None,
            product=PRODUCT_NAME,
            severity=severity,
        )
        self._dispatcher.enqueue(alert, targets, None, None)

    def _sql(self, since: datetime) -> str:
        pairs = self._catalog.domain_table()
        after = f"time_observed > {_ts(since)}"
        # A DNS record's line kind by its source's whole day, not by the rows after the
        # cursor: a check that reads a lookup's answers after its query (read last time)
        # must still see that query (D294). From the day before the cursor's, so a line that
        # arrives a little late is decided with its day too.
        day = datetime.combine(since.astimezone(UTC).date() - timedelta(days=1), time(0), UTC)
        kind = counted_row(_ts(day), _ts(self._clock() + timedelta(days=1)))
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


# Hook records of the last hour with a signed-in account, per account and device.
PERSONAL_SQL = f"""
SELECT lower(json_extract_string(unmapped, '$.attr.claude_account_email')) AS email,
       device_hostname
FROM events
WHERE {HOOKS}
  AND nullif(json_extract_string(unmapped, '$.attr.claude_account_email'), '') IS NOT NULL
GROUP BY 1, 2"""  # noqa: S608  # fixed SQL text

# Agents with at least $burst blocked or failed tool calls in the hour (bookkeeping left out).
BLOCKED_SQL = f"""
SELECT 'cc|' || coalesce(nullif(actor_user_name, ''), device_hostname, '?') AS agent, count(*),
       count(nullif(actor_user_name, '')) = 0 AS by_machine
FROM events
WHERE {HOOKS} AND message = 'claude_hooks.post_tool_use_failure'
  AND {counted("json_extract_string(unmapped, '$.attr.tool_name')")}
GROUP BY 1
HAVING count(*) >= $burst"""  # noqa: S608  # fixed SQL text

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


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        v = datetime.fromisoformat(value.replace(" ", "T", 1) if "T" not in value else value)
    except ValueError:
        return None
    return v if v.tzinfo else v.replace(tzinfo=UTC)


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
