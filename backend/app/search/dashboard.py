"""Dashboard sections (ADR-0038 edit 10): Identity, Attacks and access, and Detections, for
one page window (24 hours, 7 days, or 30 days) against the window before it.

Everything is read on the caller's view (rule 13): events through the per-session `events`
view and the guard, rule matches only on sources the caller may read. A section whose
source the viewer does not have is None, so the page hides it. Countries come from local
GeoIP (ADR-0023); "external" and "outside approved countries" use the install's lists
(`app.enrich.networks`). No model is called.
"""

from __future__ import annotations

import functools
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ai import drill
from app.ai.identity import IdentityMap, by_person, page_map, people, shown
from app.core.clock import zone
from app.core.errors import RuleRejectedError
from app.core.windows import History, Window, bounds, comparisons_start, history_of
from app.detect.matches import MAX_STORED_MATCHES, match_totals
from app.detect.rules import compile_rule
from app.engine.admin_changes import ADMIN_CHANGE, OP, admin_change_key
from app.engine.signin_classes import BLOCKED_CODE, CODE_SQL, class_sql
from app.enrich.geoip import GeoInfo, is_public
from app.enrich.networks import Network, Places, is_internal, parse_address
from app.meta.db import MetaDB
from app.search import auth_facts
from app.search.auth_facts import HOST, VPN_TEMPLATES
from app.search.dashboard_run import _Run, fact_run

TOP = 5
SMALL_MULTIPLES = 6
MAX_IPS = 5000
Lookup = Callable[[list[str]], dict[str, GeoInfo]]
# A failed Entra sign-in by the class of its error code (D158, owner 2026-11-02): only
# real failures count as "Failed sign-ins"; interrupted (a step the person then took),
# expired (background session and token refreshes), and other (a code in no class) are
# counted apart and never dropped. The classes are the engine's `signin_class` macro, from
# app/content/m365/signin_codes.yaml and this install's `m365.signin_classes`.
FAILED = class_sql("failed")
INTERRUPTED = class_sql("interrupted")
EXPIRED = class_sql("expired")
OTHER_FAILURE = class_sql("other")
NOT_COUNTED = f"status_id = 2 AND signin_class({CODE_SQL}) <> 'failed'"
BLOCKED = f"status_id = 2 AND {CODE_SQL} = {BLOCKED_CODE}"
_WHO = "nullif(trim(actor_user_name), '')"


# Mail rules and forwarding, one definition for the Dashboard and Microsoft 365 > Overview
# (owner, 2026-10-31): on `op`, the operation name in lower case without a trailing
# period. Exchange reports them only through the Management Activity API, so each record
# is one change and is counted as one (the person-and-minute key would merge two rules
# made in the same minute).
MAIL_RULE_OPS = "('new-inboxrule', 'set-inboxrule', 'updateinboxrules')"


def mail_rules(op: str = "op") -> str:
    return f"{op} IN {MAIL_RULE_OPS}"


# Admin changes (role grants, Conditional Access, mail security, ...) are the engine's one
# rule, `admin_change` (owner, 2026-11-18).
_M365_AUDIT = "template_id IN ('m365_directory_audit', 'm365_management_activity')"


INVOLVED_SQL = f"""
SELECT event_id, {_WHO} AS who, {HOST} AS host FROM events
WHERE event_id IN (SELECT unnest($ids))
LIMIT 100000"""  # noqa: S608  # fixed SQL text
# Ids per lookup: half the engine's largest result (`guard.MAX_LIMIT`), so no lookup is cut.
INVOLVED_IDS = 50_000


@dataclass(slots=True)
class Kpi:
    value: int
    before: int | None = None
    extra: int | None = None  # a second number the card states (blocked consents)
    # Search query templates behind the number, the window before, and `extra` (ADR-0039).
    drill: str | None = None
    drill_before: str | None = None  # None: the same query over the window before
    extra_drill: str | None = None


@dataclass(slots=True)
class Series:
    label: str
    counts: list[int]
    level: str | None = None  # a rule's level, for Detections
    drill: str | None = None


@dataclass(slots=True)
class Row:
    label: str
    count: int
    kind: str = ""
    detail: str = ""
    last: str | None = None
    drill: str | None = None  # rows with no entity page open Search (ADR-0039)
    rules: int | None = None  # Detections: how many rules matched this host or person


@dataclass(slots=True)
class Identity:
    failed: Kpi
    outside: Kpi | None  # None: approved countries not set
    inbox_rules: Kpi
    consents: Kpi
    role_grants: Kpi
    ca_edits: Kpi
    sign_ins: int
    failed_trend: Trend
    top_failing: list[Row]
    history: History = field(default_factory=lambda: History(True))
    failed_other: int = 0  # of failed.extra, codes in no class ("other", D158)


@dataclass(slots=True)
class Trend:
    """One line over the window with the window before on the same points: hourly for 24
    hours and 7 days, daily for 30 days (owner 2026-10-30)."""

    points: list[datetime]
    counts: list[int]
    before: list[int]


@dataclass(slots=True)
class Attacks:
    failures: Kpi
    addresses: Kpi
    countries: Kpi | None  # None: no GeoIP file
    vpn_outside: Kpi | None  # None: approved countries not set or no VPN source
    has_vpn: bool
    by_host: list[Series]
    top_sources: list[Row]
    history: History = field(default_factory=lambda: History(True))


@dataclass(slots=True)
class Detections:
    matches: Kpi
    rules_matched: Kpi  # extra: rules enabled
    hosts: Kpi
    users: Kpi
    by_rule: list[Series]
    involved: list[Row]
    history: History = field(default_factory=lambda: History(True))
    # Matched events by the highest level that matched each (`match_totals`); matches
    # with no event time (in no count); the rules a run of which kept only part of its
    # matches, in the window (its counts are lower bounds) and in the window before (the
    # changes compare against lower bounds); how many matches a run keeps.
    by_top_level: dict[str, int] = field(default_factory=dict)
    undated: int = 0
    capped: list[str] = field(default_factory=list)
    capped_before: list[str] = field(default_factory=list)
    kept_per_run: int = MAX_STORED_MATCHES


@dataclass(slots=True)
class Sections:
    window: str
    start: datetime
    end: datetime
    before: datetime  # start of the window before
    buckets: list[datetime]
    approved_set: bool
    has_public: bool
    geoip_date: str | None = None  # when the GeoIP country file was installed
    identity: Identity | None = None
    attacks: Attacks | None = None
    detections: Detections | None = None
    # Detections was asked for and is absent because no rule is enabled (and none matched
    # in the window): the page offers Enable rules there (DESIGN.md 6.3).
    no_rules: bool = False
    read: list[str] = field(default_factory=list)


def trend_points(window: Window, now: datetime, tz: str = "UTC") -> tuple[str, list[datetime]]:
    """The trend's unit and point starts: from the window start to the point holding now."""
    start, _, buckets = bounds(window, now, tz)
    if window != "7d":
        return ("hour" if window == "24h" else "day"), buckets
    top = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    hours = int((top - start) / timedelta(hours=1)) + 1
    return "hour", [start + timedelta(hours=i) for i in range(hours)]


def _trend(
    rows: list[list[Any]], points: list[datetime], span: timedelta, tz: str = "UTC"
) -> Trend:
    """Counts per point now and per the same point one window earlier. Day points match
    by the viewer's date, `len(points)` days back: a window across a clock change is an
    hour longer or shorter than the one before, so adding `span` would miss the day."""
    at = {p: i for i, p in enumerate(points)}
    now, before = [0] * len(points), [0] * len(points)
    daily = len(points) > 1 and points[1] - points[0] >= timedelta(hours=23)
    z = zone(tz)
    by_day = {p.astimezone(z).date(): i for i, p in enumerate(points)} if daily else {}
    for b, n in rows:
        t = _utc(b)
        if t is None:
            continue
        if t in at:
            now[at[t]] += int(n)
        elif daily:
            i = by_day.get(t.astimezone(z).date() + timedelta(days=len(points)))
            if i is not None:
                before[i] += int(n)
        elif t + span in at:
            before[at[t + span]] += int(n)
    return Trend(points, now, before)


NOT_ADDRESS = "Not an address"
NOT_PUBLIC = "Not a public address"
NOT_IN_GEOIP = "Not in GeoIP file"
NO_GEOIP = "No GeoIP file"


@functools.lru_cache(maxsize=262_144)
def unplaced(value: str, have_geoip: bool) -> str:
    """Why an address has no country: the value is not an address, the address is not
    public (no country exists), or the GeoIP file does not list it."""
    addr = parse_address(value)
    if addr is None:
        return NOT_ADDRESS
    if not is_public(addr):
        return NOT_PUBLIC
    return NOT_IN_GEOIP if have_geoip else NO_GEOIP


def settle(
    part: Any,
    start: datetime,
    before: datetime,
    now: datetime,
    window: Window | None = None,
    tz: str = "UTC",
) -> None:
    """One rule for every number compared with the window before (fix list items 8 and 9):
    while the section's sources do not cover the window before (`part.history`), no number
    has an earlier value, so no page shows a change, and the history says when comparisons
    start. A covered window before with a count of 0 is a real zero and keeps its change."""
    h: History = part.history
    if h.compared:
        return
    if h.since is not None:
        h.starts = comparisons_start(h.since, start, before, now, window, tz)
    for f in fields(part):
        v = getattr(part, f.name)
        for k in v if isinstance(v, list) else [v]:
            kpi = k if isinstance(k, Kpi) else getattr(k, "kpi", None)
            if isinstance(kpi, Kpi):
                kpi.before = None
                kpi.drill_before = None


def _utc(v: Any) -> datetime | None:
    """A timestamp from a result cell (the engine returns text) or a datetime, in UTC."""
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return None
    if not isinstance(v, datetime):
        return None
    return v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC)


def _iso(v: Any) -> str | None:
    t = _utc(v)
    return t.isoformat() if t else None


def _outside(
    rows: list[list[Any]], geo: Lookup, approved: set[str]
) -> tuple[Kpi, dict[str, GeoInfo]]:
    """Successful sign-ins or logins from addresses whose country is not approved, now and
    before. Addresses GeoIP cannot place are not counted."""
    found = geo([str(r[0]) for r in rows])
    now = before = 0
    for ip, ok_now, ok_before in rows:
        info = found.get(str(ip))
        if info and info.country and info.country.upper() not in approved:
            now += int(ok_now)
            before += int(ok_before)
    return Kpi(now, before), found


FAILED_SIGNIN = f"template_id = 'm365_signin' AND {FAILED}"


# Failures from addresses outside Internal networks, as the Attacks counts read them.
# Failed sign-ins with an address, outside Microsoft 365; from outside when the address is
# not internal (People and devices tests that once per address, not per row).
FAILURE_WITH_ADDRESS = (
    "class_uid = 3002 AND status_id = 2 AND template_id NOT LIKE 'm365_%'\n"
    "  AND nullif(src_endpoint_ip, '') IS NOT NULL"
)
EXTERNAL_FAILURE = FAILURE_WITH_ADDRESS + " AND NOT is_internal(src_endpoint_ip)"


def outside_where(templates: list[str], approved: tuple[str, ...]) -> str:
    """Successful sign-ins placed by GeoIP in a country not approved (unplaced: not counted)."""
    return (
        f"list_contains({drill.lits(templates)}, template_id)"
        " AND activity_id IS DISTINCT FROM 2 AND status_id = 1\n"
        f"  AND NOT list_contains({drill.lits(sorted(c.upper() for c in approved))},"
        " ip_country(src_endpoint_ip))"
    )


def changes_drill(*kinds: str) -> str:
    """One row per admin change of these kinds (every kind when none is given), as the
    change facts count them, with the events behind each."""
    # Fixed SQL text; the kinds are quoted literals and the page fills the bounds.
    which = f"kind IN ({', '.join(drill.lit(k) for k in kinds)})" if kinds else "kind IS NOT NULL"
    return (
        "WITH c AS (\n"  # noqa: S608
        f"  SELECT {drill.TS} AS ts, {OP} AS op, actor_user_name,\n"
        f"         event_id, metadata_correlation_uid, {ADMIN_CHANGE} AS kind\n"
        f"  FROM events\n  WHERE {_M365_AUDIT}\n),\n"
        f"k AS (SELECT *, {admin_change_key('kind', 'ts')} AS k FROM c WHERE {which})\n"
        "SELECT min(ts) AS time, any_value(actor_user_name) AS person, op AS operation,"
        " any_value(kind) AS change, list(event_id) AS event_ids\n"
        "FROM k\nGROUP BY k, op\n"
        "HAVING min(ts) >= TIMESTAMPTZ '{from}' AND min(ts) < TIMESTAMPTZ '{to}'\n"
        "ORDER BY time DESC, k, op"
    )


def top_people(rows: list[Any], ident: IdentityMap, role: str | None) -> list[Row]:
    """The TOP people of (name, count, last) rows, one row per Identities key with the
    names' counts added up, shown by one of the names (`identity.shown`)."""
    seen = page_map(ident, role, (r[0] for r in rows))
    groups = by_person((r[0] for r in rows), seen)
    per = {str(r[0]): r for r in rows}
    out = []
    for names in groups.values():
        last = max((per[n][2] for n in names if per[n][2] is not None), default=None)
        n = sum(int(per[n][1]) for n in names)
        out.append(Row(shown(names), n, kind="user", last=_iso(last)))
    out.sort(key=lambda r: (-r.count, r.label))
    return out[:TOP]


def _attacks(
    run: _Run,
    auth: list[str],
    vpn: list[str],
    places: Places,
    geo: Lookup,
    buckets: list[datetime],
    first: dict[str, datetime],
    start: datetime,
    before: datetime,
    rollup: Any = None,
) -> Attacks | None:
    """From the auth facts (D135): closed days from the auth rollup when it has them,
    the rest from events."""
    frun, r = fact_run(run, auth + vpn, rollup)

    def fact(name: str, sources: list[str], **extra: Any) -> list[list[Any]]:
        return frun(auth_facts.query(name, r), sources, **extra)

    nets: list[Network] = places.networks()
    try:
        return _attacks_on(fact, auth, vpn, places, geo, buckets, first, start, before, nets)
    finally:
        with run._lock:
            run.read |= frun.read


def _attacks_on(
    fact: Callable[..., list[list[Any]]],
    auth: list[str],
    vpn: list[str],
    places: Places,
    geo: Lookup,
    buckets: list[datetime],
    first: dict[str, datetime],
    start: datetime,
    before: datetime,
    nets: list[Network],
) -> Attacks | None:
    rows = [r for r in fact("fail_by_ip", auth) if not is_internal(str(r[0]), nets)]
    if not rows:
        return None
    now_ips = [str(r[0]) for r in rows if int(r[1])]
    before_ips = [str(r[0]) for r in rows if int(r[2])]
    found = geo([str(r[0]) for r in rows])
    countries = None
    if found or now_ips:
        have_geo = bool(found)
        c_now = {found[i].country for i in now_ips if i in found and found[i].country}
        c_before = {found[i].country for i in before_ips if i in found and found[i].country}
        countries = Kpi(len(c_now), len(c_before)) if have_geo else None
    hosts: dict[str, list[int]] = defaultdict(lambda: [0] * len(buckets))
    at = {b: i for i, b in enumerate(buckets)}
    counted: set[str] = set()
    for part, k, b, n in fact("fail_detail", auth, ips=now_ips):
        if part == "source":
            counted.add(str(k))
            continue
        t = _utc(b)
        if t is not None and t in at:
            hosts[str(k)][at[t]] += int(n)
    ranked = sorted(hosts.items(), key=lambda kv: (-sum(kv[1]), kv[0]))[:SMALL_MULTIPLES]
    groups: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    keys: dict[tuple[str, str], tuple[str | None, int | None]] = {}
    for ip, now, _ in rows:
        if not int(now):
            continue
        info = found.get(str(ip))
        country = (info.country_name or info.country or "") if info else ""
        network = f"AS{info.asn} {info.org or ''}".strip() if info and info.asn else ""
        key = (country or unplaced(str(ip), bool(found)), network)
        keys[key] = (info.country if info else None, info.asn if info else None)
        g = groups[key]
        g[0] += 1
        g[1] += int(now)
    top = sorted(groups.items(), key=lambda kv: (-kv[1][1], kv[0]))[:TOP]
    vpn_outside = None
    if vpn and places.approved_countries:
        logins = fact("vpn_by_ip", vpn)
        vpn_outside, _ = _outside(logins, geo, set(places.approved_countries))
    if countries is not None:
        countries.drill = drill.grouped(EXTERNAL_FAILURE, "ip_country(src_endpoint_ip)", "country")
    if vpn_outside is not None:
        vpn_outside.drill = drill.events(
            outside_where(list(VPN_TEMPLATES), places.approved_countries), drill.ADDRESS_COLUMNS
        )

    def place(key: tuple[str, str]) -> str:
        code, asn = keys.get(key, (None, None))
        c = "ip_country(src_endpoint_ip) " + (f"= {drill.lit(code)}" if code else "IS NULL")
        a = "ip_asn(src_endpoint_ip) " + (f"= {asn}" if asn is not None else "IS NULL")
        return drill.events(f"{EXTERNAL_FAILURE}\n  AND {c} AND {a}", drill.ADDRESS_COLUMNS)

    def on_host(host: str) -> str:
        cond = f"{HOST} IS NULL" if host == "(no host)" else f"{HOST} = {drill.lit(host)}"
        return drill.events(f"{EXTERNAL_FAILURE}\n  AND {cond}", drill.ADDRESS_COLUMNS)

    return Attacks(
        failures=Kpi(
            sum(int(r[1]) for r in rows),
            sum(int(r[2]) for r in rows),
            drill=drill.events(EXTERNAL_FAILURE, drill.ADDRESS_COLUMNS),
        ),
        addresses=Kpi(
            len(now_ips),
            len(before_ips),
            drill=drill.grouped(EXTERNAL_FAILURE, "src_endpoint_ip", "address"),
        ),
        countries=countries,
        vpn_outside=vpn_outside,
        has_vpn=bool(vpn),
        by_host=[Series(h, counts, drill=on_host(h)) for h, counts in ranked],
        history=history_of(first, counted, start, before),
        top_sources=[
            Row(
                country,
                n,
                kind="network",
                detail=f"{network}|{addrs}",
                drill=place((country, network)),
            )
            for (country, network), (addrs, n) in top
        ],
    )


def rules_state(meta: MetaDB, allowed: list[str] | None) -> tuple[int, str | None]:
    """How many rules are enabled on the install, and, only when none is, the newest event
    time of a rule match on a source `allowed` (None: every source) that is still kept:
    with no rule and no match since the window before, Detections has nothing to show. A
    count over the small rules table; the matches are read only when no rule is on."""
    with meta.connect() as con:
        on = int(con.execute("SELECT count(*) FROM rules WHERE enabled = 1").fetchone()[0])
        if on:
            return on, None
        if allowed is None:
            row = con.execute("SELECT max(event_time) FROM rule_matches").fetchone()
        else:
            marks = ",".join("?" * len(allowed)) or "NULL"
            row = con.execute(
                f"SELECT max(event_time) FROM rule_matches WHERE source_id IN ({marks})",  # noqa: S608  # placeholders only
                allowed,
            ).fetchone()
    return 0, (str(row[0]) if row and row[0] else None)


_CONDITIONS: dict[str, str] = {}


def rule_conditions(meta: MetaDB, shas: set[str]) -> dict[str, str]:
    """Each rule version's WHERE condition on events, compiled once per process."""
    missing = [s for s in shas if s not in _CONDITIONS]
    if missing:
        with meta.connect() as con:
            marks = ", ".join("?" for _ in missing)
            found = con.execute(
                f"SELECT sha256, yaml FROM rule_versions WHERE sha256 IN ({marks})",  # noqa: S608  # placeholders only
                missing,
            ).fetchall()
        for sha, text in found:
            try:
                _CONDITIONS[str(sha)] = compile_rule(str(text).encode()).condition
            except RuleRejectedError:
                _CONDITIONS[str(sha)] = ""
    return {s: _CONDITIONS[s] for s in shas if _CONDITIONS.get(s)}


def involved_events(
    run: _Run, readable: list[str], now: list[tuple[Any, ...]], start: datetime
) -> list[list[Any]]:
    """(event id, person, host) of the matched events `now` (`_detections`' rows), on the
    caller's view. Each matched event lives in the source its match names and at the time
    it records (`coalesce(time, time_observed)`, the column the lake is filed and filtered
    by; a reparse keeps both, D233), so only those of the caller's sources are read, from
    the first match on: not every source over the window before as well."""
    ids = sorted({m[2] for m in now})
    if not ids:
        return []
    matched = {m[4] for m in now}
    # A second earlier: the recorded time is text, so rounding never drops a row.
    first = min((m[3] for m in now if m[3] is not None), default=start) - timedelta(seconds=1)
    sources = [s for s in readable if s in matched]
    return [
        row
        for i in range(0, len(ids), INVOLVED_IDS)
        for row in run.since(INVOLVED_SQL, sources, first, ids=ids[i : i + INVOLVED_IDS])
    ]


def _detections(
    run: _Run,
    meta: MetaDB,
    allowed: list[str] | None,
    readable: list[str],
    start: datetime,
    before: datetime,
    end: datetime,
    buckets: list[datetime],
    first: dict[str, datetime],
    ident: IdentityMap | None = None,
    role: str | None = None,
) -> Detections | None:
    """The numbers and the chart from `match_totals` over the window, `start` up to `end`,
    and the window before; the involved lists and the drills from the matches it counted."""
    enabled = rules_state(meta, allowed)[0]
    totals = match_totals(meta, allowed, start, end, buckets)
    earlier = match_totals(meta, allowed, before, start, [before])
    now = [(m.rule, m.level, m.event_id, at, m.source, m.sha) for m, at in totals.rows]
    prior = [(m.rule, m.level, m.event_id, at, m.source, m.sha) for m, at in earlier.rows]
    matches = now + prior
    if not enabled and not matches:
        return None
    levels = {title: level for title, level, *_ in now}
    ranked = totals.busiest(SMALL_MULTIPLES)
    involved_rows = involved_events(run, readable, now, start)
    per_event = {str(e): (who, host) for e, who, host in involved_rows}
    # People by Identities key (`identity.people`), over the names these rows show.
    seen = page_map(ident or IdentityMap(), role, (who for _, who, _ in involved_rows))
    names_of: dict[str, set[str]] = defaultdict(set)
    hosts: Counter[str] = Counter()
    users: Counter[str] = Counter()
    # Per host or person: the rules that matched, and when the last match was. Rules are
    # told apart by title, as in "Matches by rule" beside it, so the two always agree.
    rules_of: dict[tuple[str, str], set[str]] = defaultdict(set)
    last_of: dict[tuple[str, str], datetime] = {}
    for title, _, eid, when, _, _ in now:
        who, host = per_event.get(eid, (None, None))
        person = next(iter(people([who], seen)), None)
        if person is not None:
            names_of[person].add(str(who))
        for kind, name, tally in (("host", host, hosts), ("user", person, users)):
            if not name:
                continue
            key = (kind, str(name))
            tally[key[1]] += 1
            rules_of[key].add(title)
            if when is not None and (key not in last_of or when > last_of[key]):
                last_of[key] = when

    def row(kind: str, name: str, n: int) -> Row:
        last = last_of.get((kind, name))
        return Row(
            shown(names_of[name]) if kind == "user" else name, n, kind=kind,
            last=last.isoformat() if last else None, rules=len(rules_of[(kind, name)]),
        )  # fmt: skip

    involved = [row("host", h, n) for h, n in hosts.most_common(TOP)]
    involved += [row("user", u, n) for u, n in users.most_common(TOP)]
    involved.sort(key=lambda r: (-r.count, r.kind, r.label))
    shas = {m[0]: m[5] for m in matches}
    conds = rule_conditions(meta, set(shas.values()))

    def on_sources(sha: str, ms: list[tuple[str, str, str, datetime, str, str]]) -> str:
        """A rule's condition on the sources it matched on: the rows behind a count are
        the rows it counted, never the rule re-run over every source (D221)."""
        cond = conds.get(sha, "")
        if not cond:
            return ""
        srcs = sorted({m[4] for m in ms if m[5] == sha})
        return f"({cond}) AND list_contains({drill.lits(srcs)}, source_id)"

    def where(ms: list[tuple[str, str, str, datetime, str, str]]) -> str:
        """The matched rules' conditions; event ids when they do not fit in Search."""
        joined = drill.any_of(on_sources(sha, ms) for sha in {m[5] for m in ms})
        if joined is not None:
            return joined
        newest = sorted(ms, key=lambda m: m[3], reverse=True)[:300]
        return f"list_contains({drill.lits(sorted({m[2] for m in newest}))}, event_id)"

    now_where, prior_where = where(now), where(prior)

    def matches_kpi(value: int, before_value: int, extra: int | None = None) -> Kpi:
        return Kpi(
            value,
            before_value,
            extra,
            drill=drill.events(now_where),
            drill_before=drill.events(prior_where) if prior_where != now_where else None,
        )

    def on_rule(title: str) -> str | None:
        cond = on_sources(shas.get(title, ""), now)
        return drill.events(cond) if cond else None

    # Distinct matched events first, rule matches (one per rule and event) second (D221).
    return Detections(
        matches=matches_kpi(totals.events, earlier.events, totals.matches),
        rules_matched=matches_kpi(totals.rules, earlier.rules, extra=enabled),
        hosts=Kpi(len(hosts), drill=drill.grouped(now_where, HOST, "host")),
        users=Kpi(len(users), drill=drill.people(now_where)),
        by_rule=[Series(t, c, level=levels.get(t), drill=on_rule(t)) for t, c in ranked],
        involved=involved[: TOP * 2],
        history=history_of(first, {m[4] for m in now}, start, before),
        by_top_level=totals.by_top_level,
        undated=totals.undated,
        capped=totals.capped,
        capped_before=earlier.capped,
    )
