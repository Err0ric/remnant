"""AI usage > Inventory (ADR-0038 section 7): one typed list of everything AI seen in the
caller's own view: AI services, agents, MCP servers, Claude accounts the hooks plugin
reported (ADR-0054 row 8), and Microsoft 365 apps with a granted consent. Each row has its
type, review status (services and MCP servers only), people, devices, first and last seen,
where it was seen, and for a Claude account its tier.

An admin can exclude a row (row 21): it leaves the Active list and stays under Excluded
with who excluded it, when, and why. Exclusion hides nothing from Search, alerts, or AI
Watch; it only sorts this list. Deterministic SQL; no model is called."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from app.ai import flags
from app.ai.accounts import accounts
from app.ai.activity import source_kind
from app.ai.agents import agents, masked
from app.ai.catalog import NON_USAGE, Catalog
from app.ai.consents import CONSENTS_CTE
from app.ai.people_view import HIDDEN, mask_person
from app.ai.usage import COPILOT, Usage
from app.core import clock
from app.engine.duckdb import QueryEngine, QueryScope
from app.meta.db import MetaDB
from app.search.identity import IdentityMap, page_map, people

ItemType = Literal["service", "agent", "mcp", "claude_account", "m365_app"]
TYPES: tuple[ItemType, ...] = ("service", "agent", "mcp", "claude_account", "m365_app")
TYPE_LABEL = {
    "service": "AI service",
    "agent": "Agent",
    "mcp": "MCP server",
    "claude_account": "Claude account",
    "m365_app": "Microsoft 365 app",
}
NO_ACCOUNT = "No account reported"
TIMEOUT_S = 30.0
MAX_REASON = 500

# Apps with a granted consent, one row per app (D122: each operation once).
APPS_SQL = f"""
WITH {CONSENTS_CTE}
SELECT coalesce(app, app_id, 'an app with no name') AS name,
       list(DISTINCT who) FILTER (WHERE who IS NOT NULL) AS people, min(ts) AS first_seen,
       max(ts) AS last_seen
FROM consents
WHERE coalesce(status_id, 1) <> 2
GROUP BY 1
ORDER BY last_seen DESC, 1
LIMIT 2000"""  # noqa: S608  # fixed SQL text

HOOKS_LABEL = "Claude Code hooks plugin"


@dataclass(slots=True)
class Exclusion:
    reason: str
    by: str
    at: str


@dataclass(slots=True)
class Item:
    type: str
    key: str  # unique within its type: service id, agent key, MCP name, app name
    name: str
    status: str | None  # approved, not_approved, unreviewed; None where nothing is reviewed
    people: int
    devices: int | None
    first_seen: str | None
    last_seen: str | None
    where: list[str]
    excluded: Exclusion | None = None
    # A Claude account's tier (`accounts.TIERS`) and the evidence behind it; None otherwise.
    tier: str | None = None
    evidence: str | None = None


def _iso(v: Any) -> str | None:
    if v is None:
        return None
    return v.astimezone(UTC).isoformat() if isinstance(v, datetime) else str(v)


class Exclusions:
    def __init__(self, meta: MetaDB) -> None:
        self._meta = meta

    def all(self) -> dict[tuple[str, str], Exclusion]:
        with self._meta.connect() as con:
            rows = con.execute(
                "SELECT item_type, item_key, reason, excluded_by, excluded_at"
                " FROM ai_inventory_exclusions"
            ).fetchall()
        return {(str(t), str(k)): Exclusion(str(r), str(b), str(a)) for t, k, r, b, a in rows}

    def set(self, item_type: str, key: str, reason: str, by: str) -> Exclusion:
        at = clock.now().isoformat()
        reason = reason.strip()[:MAX_REASON]
        with self._meta.connect() as con:
            con.execute(
                "INSERT INTO ai_inventory_exclusions"
                " (item_type, item_key, reason, excluded_by, excluded_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (item_type, item_key) DO UPDATE SET reason = excluded.reason,"
                " excluded_by = excluded.excluded_by, excluded_at = excluded.excluded_at",
                (item_type, key, reason, by, at),
            )
        return Exclusion(reason, by, at)

    def clear(self, item_type: str, key: str) -> bool:
        with self._meta.connect() as con:
            cur = con.execute(
                "DELETE FROM ai_inventory_exclusions WHERE item_type = ? AND item_key = ?",
                (item_type, key),
            )
        return cur.rowcount > 0


def inventory(
    engine: QueryEngine,
    usage: Usage,
    catalog: Catalog,
    allowed: list[str] | None,
    ident: IdentityMap | None,
    excluded: dict[tuple[str, str], Exclusion],
    now: datetime,
    days: int,
    named: bool = True,
    reviewed_only: bool = False,
    telemetry: list[str] | None = None,
    m365: list[str] | None = None,
    role: str | None = None,
) -> tuple[list[Item], list[str]]:
    """Every item seen in the last `days`, newest last seen first, and the sources read.
    `telemetry` and `m365` are the caller's readable sources of each kind, for the Claude
    accounts and their tiers. Not `named` (no View people in AI usage, D242): agents as
    `agents.masked` shows them and each account as its first device, as the accounts API
    masks them, with the same counts and exclusions. `reviewed_only`: only the items with a review
    status, services and MCP servers, for `to_review` and `not_approved` alone (the rail,
    D258), without reading the agents and Microsoft 365 apps (owner, 2026-11-17); it still
    reads Copilot's conversations (kept in the page cache), since they are Copilot's use
    and can make its service row, so the rail and the Inventory count the same items. `ident` is
    the whole Identities map: the tiers read its domains, and each row's people are counted
    over the part `page_map` gives the caller's `role` for the names the rows show."""
    now = now.astimezone(UTC)
    # Open-ended and to the minute, as AI usage asks: the two pages share the answer.
    scope = QueryScope(allowed, (now - timedelta(days=days)).replace(second=0, microsecond=0), None)
    found, sources = usage.all_services(scope)
    # Each row with the names of its people, counted once every row is read (`counted`).
    names: list[tuple[Item, list[str]]] = [
        (Item("service", u.service.id, u.service.name, u.service.status, 0, u.machines,
              u.first_seen, u.last_seen, ["Network and proxy logs"]), u.people)
        for u in found
        if u.service.kind != NON_USAGE
    ]  # fmt: skip
    # Copilot's conversations are its use too, as AI usage and AI Watch count it (`days`).
    co = usage.copilot_days(scope, "UTC", scope.start or now, scope.start or now)
    sources = sorted(set(sources) | set(co.sources))
    if co.rows:
        names = with_copilot(names, co.rows, catalog)
    # Telemetry, the MCP inventory, and hook records in one list (D151): closed days from
    # the AI rollup's MCP rows, today from events, one row per server name.
    mcps, mcp_read = usage.mcp_and_sources(scope)
    for m in mcps:
        where = sorted(HOOKS_LABEL if s == "hooks" else s for s in m.sources)
        names.append((
            Item("mcp", m.name, m.name, m.status, 0, m.machines, m.first_seen, m.last_seen, where),
            m.people,
        ))  # fmt: skip
    if reviewed_only:
        out = counted(names, ident, role)
        for it in out:
            it.excluded = excluded.get((it.type, it.key))
        return ordered(out), sorted(set(sources) | set(mcp_read))
    start = now - timedelta(days=days)
    listed = agents(engine, allowed, now)
    for a, real in masked(listed) if not named else [(x, x) for x in listed]:
        if _iso(a.last_seen) and str(_iso(a.last_seen)) < start.isoformat():
            continue
        names.append((
            Item("agent", a.agent, a.label, None, 0, len(a.machines), a.first_seen, a.last_seen,
                 [a.kind], excluded.get(("agent", real.agent))),
            real.owners,
        ))  # fmt: skip
    out = []
    found_accounts = accounts(
        engine, allowed, telemetry or [], m365 or [], list(ident.domains) if ident else [],
        now, days,
    )  # fmt: skip
    for i, acc in enumerate(found_accounts.rows):
        key = acc.email or "none"
        name = acc.email or NO_ACCOUNT
        evidence = acc.evidence
        if not named and acc.email:
            # A personal domain can be a name (carol-family.example), so its evidence too.
            name = mask_person(acc.email, acc.devices[0] if acc.devices else None) or HIDDEN
            key = f"row-{i}"
            if acc.tier == "personal":
                evidence = "Not an organization domain"
        out.append(
            Item("claude_account", key, name, None, 1 if acc.email else 0, len(acc.devices),
                 acc.first_seen, acc.last_seen, [HOOKS_LABEL],
                 excluded.get(("claude_account", acc.email or "none")), acc.tier, evidence)
        )  # fmt: skip
    apps = engine.run(
        APPS_SQL, scope, timeout_s=TIMEOUT_S, intel=False, name="inventory.apps", page=True
    )
    for name, who, first, last in apps.rows:
        names.append((
            Item("m365_app", str(name), str(name), None, 0, None, _iso(first), _iso(last),
                 ["Microsoft 365 consents"]),
            [str(w) for w in who or []],
        ))  # fmt: skip
    out += counted(names, ident, role)
    for it in out:
        # An agent's and an account's are by their own key, which a masked row hides.
        if it.type not in ("agent", "claude_account"):
            it.excluded = excluded.get((it.type, it.key))
    read = set(sources) | set(apps.sources) | set(mcp_read) | set(found_accounts.sources)
    return ordered(out), sorted(read)


def with_copilot(
    rows: list[tuple[Item, list[str]]], days: list[list[Any]], catalog: Catalog
) -> list[tuple[Item, list[str]]]:
    """The services with Copilot's conversation days (`Usage.copilot_days`) added to its
    row: their people, first and last seen, and Microsoft 365 where it was seen (the
    Source kind AI usage gives them). A row is added when only conversations show it."""
    svc = next(s for s in catalog.services() if s.id == COPILOT)
    found = next(((it, w) for it, w in rows if it.type == "service" and it.key == COPILOT), None)
    item, who = found or (Item("service", COPILOT, svc.name, svc.status, 0, 0, None, None, []), [])
    seen = [item.first_seen, item.last_seen, *(t for d in days for t in (d[5], d[6]))]
    moments = [m for t in seen if (m := flags.moment(t)) is not None]
    if moments:
        item.first_seen, item.last_seen = _iso(min(moments)), _iso(max(moments))
    item.where = sorted({*item.where, source_kind("m365_management_activity", "")})
    who = [*who, *(str(d[1]) for d in days if d[1])]
    return [*(r for r in rows if r[0] is not item), (item, who)]


def counted(
    rows: list[tuple[Item, list[str]]], ident: IdentityMap | None, role: str | None
) -> list[Item]:
    """The items, each with its people counted once across names (`identity.people`) over
    the part of Identities the names on every row show for `role` (`page_map`)."""
    seen = page_map(ident or IdentityMap(), role, (n for _, names in rows for n in names))
    for it, names in rows:
        it.people = len(people(names, seen))
    return [it for it, _ in rows]


def ordered(items: list[Item]) -> list[Item]:
    """Newest last seen first; equal times by type, then name, then key, so the order is
    the same on every load (fix list S6). Two passes: the sort is stable."""
    out = sorted(items, key=lambda i: (i.type, i.name.lower(), i.key))
    out.sort(key=lambda i: i.last_seen or "", reverse=True)
    return out


def to_review(items: list[Item]) -> int:
    """The one "to review" number (D258): active items nobody has marked Approved or Not
    approved, as the Inventory's Status = Unreviewed lists them. The Inventory's header,
    its table, AI usage's Needs attention line, and the rail all show this number."""
    return sum(1 for i in items if i.excluded is None and i.status == "unreviewed")


def not_approved(items: list[Item]) -> int:
    """Active items marked Not approved, as the Inventory's Status = Not approved lists
    them: the other number of AI usage's Needs attention line."""
    return sum(1 for i in items if i.excluded is None and i.status == "not_approved")


def export(items: list[Item], fmt: Literal["csv", "json"]) -> str:
    if fmt == "json":
        return json.dumps([asdict(i) for i in items], indent=2)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["type", "name", "status", "people", "devices", "first_seen", "last_seen",
                "where", "excluded", "excluded_by", "excluded_reason", "tier"])  # fmt: skip
    for i in items:
        w.writerow([
            TYPE_LABEL[i.type], _cell(i.name), i.status or "", i.people,
            "" if i.devices is None else i.devices, i.first_seen or "", i.last_seen or "",
            "; ".join(i.where), "yes" if i.excluded else "no",
            i.excluded.by if i.excluded else "", _cell(i.excluded.reason) if i.excluded else "",
            i.tier or "",
        ])  # fmt: skip
    return buf.getvalue()


def _cell(v: str) -> str:
    """No formula injection when the file opens in a spreadsheet (names come from logs)."""
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
