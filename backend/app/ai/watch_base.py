"""AI Watch's base: what its steps share, and the hourly agents and detections steps."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from app.ai import alert_codes, detections
from app.ai.agents import AgentStatus, agents
from app.ai.catalog import NON_USAGE, Catalog
from app.ai.identity import IdentityMap
from app.ai.internal_tools import counted
from app.ai.test_records import HOOKS
from app.ai.usage import Usage
from app.alerts.dispatch import AlertDispatcher
from app.alerts.item_records import AlertItem, agent_rule
from app.alerts.items import AlertItems
from app.alerts.render import Alert
from app.alerts.stops import DetectionStops
from app.core import clock
from app.core.branding import PRODUCT_NAME
from app.core.job_status import JobStatus
from app.core.net import is_ip
from app.engine.duckdb import QueryEngine, QueryScope
from app.meta.audit import AuditLog
from app.meta.db import MetaDB

if TYPE_CHECKING:
    from app.ai.watch import WatchSettings

AGENT_CHECK_EVERY = timedelta(hours=1)
LOOKBACK_FIRST_RUN = timedelta(hours=1)
# New events are read a slice of time at a time, so a check that has fallen behind catches
# up step by step instead of reading everything since its last good one at once.
SLICE = timedelta(hours=1)
BLOCKED_LINE = " blocked or failed tool calls in an hour "  # in the line, for its severity
ON_BURST = "mcp_failures on burst"  # an agent's hour whose rule 5 hit a burst item carries


def is_mcp_item(kind: str, name: str) -> bool:
    """An MCP server, or a tool named `mcp__<server>__<tool>` (ADR-0043 row 8). Any other
    tool is built in: Claude Code adds built-ins with its updates, so there is no list."""
    return kind == "MCP server" or name.startswith("mcp__")


def device_list(devices: list[str], seen: dict[str, set[str]]) -> list[str]:
    """What an item lists of its devices, in the order kept when it is cut at 20 (owner,
    2026-11-14): host names first, newest first as the review lists them, since a host
    name can name its person (the hooks plugin) and an address cannot; then the addresses
    those hosts were seen at, in the same order; then devices known only by an address."""
    hosts = [d for d in devices if not is_ip(d)]
    out = dict.fromkeys(hosts)
    for d in hosts:
        out.update(dict.fromkeys(sorted(seen.get(d, set()) - {d})))
    out.update(dict.fromkeys(d for d in devices if is_ip(d)))
    return list(out)


class WatchBase:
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
        self._now = False  # "Check now": a failing step does not wait for its next try
        self._slice = SLICE  # what the next read of new events covers
        self._tries = 0  # at the smallest slice
        self.stops: DetectionStops | None = None  # set by the app (D33 as amended)

    def now(self) -> datetime:
        """The watch's clock, which AI Watch's summary uses too (settable in tests)."""
        return self._clock()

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
            self._catalog.domain_table(), ai, self._identities(),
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
        rule = agent_rule(f"agent:{agent}", f"agent:{agent}:{what}")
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

    def _alert(
        self,
        kind: Literal["ai_new", "ai_agent", "ai_sensitive"],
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
            kind=kind,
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


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        v = datetime.fromisoformat(value.replace(" ", "T", 1) if "T" not in value else value)
    except ValueError:
        return None
    return v if v.tzinfo else v.replace(tzinfo=UTC)
