"""AI detections (ADR-0055, D287): AI Watch checks on metadata, one function per rule.

Rules 1 to 4 read Microsoft 365 Copilot's audit records (D284): Microsoft's jailbreak and
cross-prompt injection marks, a sensitivity label chosen in Settings on what Copilot read,
and a plugin or agent that is not on the allowed list. Rules 5 to 7: an agent's MCP call
followed by failures, excessive tokens in one session, and contact with a paste site on a
day with AI use. Each reads names, counts,
flags, hosts, and times, never prompt or answer text, and no model is called. AI Watch's
hourly `detections` step (`app.ai.watch`) raises one `ai_watch` item per rule, person (or
device, when no person was seen), and hour of the hit.

Each check reads what arrived since the last one and, for the sessions and people with
something new, the whole of what its rule looks at: the session so far, up to 24 hours
back (rule 5) or 7 days back (rule 6, raised once per session), or each whole day the new
records fall in (rule 7, yesterday included), or each whole hour of a person's Copilot
records (rules 1 to 4, up to 7 days back, since Microsoft's records can arrive late). A
session or a day that crosses checks is judged whole; the item's key keeps a hit from
being raised twice.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.ai import flags
from app.ai.addresses import match_scope
from app.ai.catalog import DOMAIN
from app.ai.drill import lits
from app.ai.identity import IdentityMap
from app.ai.internal_tools import counted
from app.ai.session_summary import TOKEN_KIND, TOKEN_OK, TOKEN_ROWS, TOKEN_VALUE
from app.ai.sessions import _a, one_copy
from app.ai.test_records import NOT_TEST
from app.ai.usage import WHO_EXPR, _use_ctes
from app.core.errors import ParamInvalidError
from app.engine.duckdb import QueryEngine, QueryScope

JAILBREAK, XPIA, LABEL, CONNECTOR = (
    "copilot_jailbreak", "copilot_xpia", "copilot_label", "copilot_connector",
)  # fmt: skip
COPILOT_RULES = (JAILBREAK, XPIA, LABEL, CONNECTOR)
MCP_FAILURES, SESSION_TOKENS, PASTE_SITE = "mcp_failures", "session_tokens", "paste_site"
# The rules whose item keeps what it matched, for its drill: paste sites, label ids, plugin
# and agent ids (`alert_items.hosts`).
MATCHED_IDS = (PASTE_SITE, LABEL, CONNECTOR)
RULES = (*COPILOT_RULES, MCP_FAILURES, SESSION_TOKENS, PASTE_SITE)
# The rule's name, which its item's title starts with (app.ai.alert_codes codes the rest).
TITLE = {
    JAILBREAK: "Copilot jailbreak detected",
    XPIA: "Copilot read a resource flagged for cross-prompt injection",
    LABEL: "Copilot read a sensitivity-labeled file",
    CONNECTOR: "Copilot used a third-party or custom connector",
    MCP_FAILURES: "Agent MCP call followed by failures",
    SESSION_TOKENS: "Excessive tokens in one session",
    PASTE_SITE: "Contact with a paste site",
}
# Microsoft's own detections are High (ADR-0055 row 3); the rest Medium.
SEVERITY = {r: "high" if r in (JAILBREAK, XPIA) else "medium" for r in RULES}
# The AI usage service each rule's hits are use of, for its chip on Activity (ADR-0055 row
# 4); a paste site is not use of an AI service, so rule 7 has none.
SERVICE = {
    **dict.fromkeys(COPILOT_RULES, "microsoft_copilot"),
    MCP_FAILURES: "anthropic_api", SESSION_TOKENS: "anthropic_api",
}  # fmt: skip
# Microsoft's own plugin, allowed unless an admin removes it: Copilot's built-in web search.
# A plugin or agent is Microsoft's own (first party) when its id is on the allowed list.
FIRST_PARTY = ("BingWebSearch",)
COPILOT_BACK = timedelta(days=7)  # Microsoft 365 audit records can arrive days late
MAX_IDS = 200  # label and connector ids in the settings
SESSION_BACK = timedelta(hours=24)  # how far back a session is read (rule 5)
# Rule 6 reads a session's tokens from its start, up to this long back, and raises once per
# session: a long session never crosses the threshold again as a window slides.
TOKENS_BACK = timedelta(days=7)
OVERLAP = timedelta(minutes=10)  # records written late are read again; items dedupe
MAX_KEYS = 2_000  # sessions read again per check, newest news first; rule 7 pages by this
MAX_ROWS = 100_000  # the engine's largest LIMIT: rule 7's hours of one page of keys
TIMEOUT_S = 30.0
# Generic public paste hosts (ADR-0055 rule 7), editable in Settings > AI watch.
PASTE_SITES = (
    "0bin.net", "controlc.com", "dpaste.com", "dpaste.org", "hastebin.com", "ix.io",
    "justpaste.it", "paste.ee", "paste.rs", "pastebin.com", "privatebin.net", "rentry.co",
    "sprunge.us", "termbin.com",
)  # fmt: skip
MAX_PASTE_SITES = 200
_PASTE_ID = "paste_site_"  # the service id each paste-site domain is matched as
_BOUNDS = {"failures": (1, 100), "minutes": (1, 60), "tokens": (1_000, 10_000_000_000)}


@dataclass(frozen=True, slots=True)
class Settings:
    """Each rule's switch and settings (Settings > AI watch); on by default."""

    mcp_failures: bool = True
    failures: int = 3
    minutes: int = 5
    session_tokens: bool = True
    tokens: int = 2_000_000  # input and output, without cache reads and writes
    paste_site: bool = True
    paste_domains: tuple[str, ...] = PASTE_SITES
    copilot_jailbreak: bool = True
    copilot_xpia: bool = True
    copilot_label: bool = True
    labels: tuple[str, ...] = ()  # none chosen: rule 3 is off until an admin picks labels
    copilot_connector: bool = True
    connectors: tuple[str, ...] = FIRST_PARTY  # the allowed plugin and agent ids


def load(raw: str | None) -> Settings:
    """The stored settings; a value never saved takes its default."""
    saved = json.loads(raw) if raw else {}
    known = {f.name: saved[f.name] for f in fields(Settings) if f.name in saved}
    for name in _LISTS:
        if name in known:
            known[name] = tuple(known[name])
    return Settings(**known)


_LISTS = ("paste_domains", "labels", "connectors")


def plain(s: Settings) -> dict[str, Any]:
    return {**asdict(s), **{n: list(getattr(s, n)) for n in _LISTS}}


def _ids(values: Iterable[str], what: str) -> tuple[str, ...]:
    """Label or connector ids as the rules compare them: trimmed, distinct, sorted."""
    ids = sorted({v.strip() for v in values} - {""})
    bad = [v for v in ids if "," in v or len(v) > 128 or not v.isprintable()]
    if bad:
        raise ParamInvalidError(f"Not a {what} id: {bad[0][:80]}")
    if len(ids) > MAX_IDS:
        raise ParamInvalidError(f"At most {MAX_IDS} {what} ids")
    return tuple(ids)


def checked(s: Settings) -> Settings:
    """`s` with its numbers in range and its paste sites as plain domains, sorted."""
    for name, (lo, hi) in _BOUNDS.items():
        if not lo <= getattr(s, name) <= hi:
            raise ParamInvalidError(f"{name.capitalize()} must be from {lo:,} to {hi:,}")
    domains = sorted({d.strip().lower().rstrip(".") for d in s.paste_domains} - {""})
    bad = [d for d in domains if not DOMAIN.fullmatch(d)]
    if bad:
        raise ParamInvalidError(f"Not a domain name: {bad[0][:80]}")
    if len(domains) > MAX_PASTE_SITES:
        raise ParamInvalidError(f"At most {MAX_PASTE_SITES} paste sites")
    return replace(
        s, paste_domains=tuple(domains), labels=_ids(s.labels, "label"),
        connectors=_ids(s.connectors, "connector"),
    )  # fmt: skip


@dataclass(slots=True)
class Hit:
    """A rule's hits for one person (or device) in one hour, merged."""

    rule: str
    who: str  # the person, or the device when no person was seen
    by_machine: bool
    at: datetime  # when the rule first fired in the hour
    first: datetime  # the span of the rows behind it, for its Logs drill
    last: datetime
    count: int  # failures (rule 5), tokens (rule 6), or lookups and connections (rule 7)
    what: set[str] = field(default_factory=set)  # MCP servers (rule 5) or paste sites (7)
    sources: set[str] = field(default_factory=set)
    session: str | None = None  # rule 6: its item is keyed by the session, raised once
    seen: set[str] = field(default_factory=set)  # rule 7: the addresses and machines matched
    # The rows of AI usage Activity the hit is about, for its chip and its drill: the
    # sessions (rules 5 and 6) or the Copilot conversations.
    rows: set[str] = field(default_factory=set)

    def hour(self) -> str:
        return self.at.astimezone(UTC).strftime("%Y-%m-%dT%H")


def line(hit: Hit, s: Settings) -> str:
    """What fired, in words; it names no one (the title does, coded when stored)."""
    what = ", ".join(sorted(hit.what))
    if hit.rule == MCP_FAILURES:
        calls = "tool call" if hit.count == 1 else "tool calls"
        return (
            f"{hit.count} {calls} failed or interrupted within {s.minutes} minutes"
            f" after a call to MCP server {what}"
        )
    if hit.rule == SESSION_TOKENS:
        return f"{hit.count:,} input and output tokens in one session, without cache"
    n, times = hit.count, "interaction" if hit.count == 1 else "interactions"
    if hit.rule == JAILBREAK:
        return f"Microsoft marked {n} Copilot {times} as a jailbreak"
    if hit.rule == XPIA:
        return f"Microsoft marked a resource Copilot read as cross-prompt injection, in {n} {times}"
    if hit.rule == LABEL:
        return f"Copilot read files labeled {what}, in {n} {times}"
    if hit.rule == CONNECTOR:
        return (
            f"Copilot used {what}, not on the allowed list of Microsoft's own and approved"
            f" connectors, in {n} {times}"
        )
    return f"{n} {'lookup or connection' if n == 1 else 'lookups or connections'} to {what}" + (
        " on a day with AI use"
    )


def check(
    engine: QueryEngine,
    s: Settings,
    since: datetime,
    now: datetime,
    tz: str,
    catalog: list[tuple[str, str]],
    ai_ids: list[str],
    ident: IdentityMap,
) -> list[Hit]:
    """Every rule that is on, over what arrived after `since`; `tz` is the install's time
    zone (rule 7's days), `catalog` the AI catalog's (service id, domain) pairs, `ai_ids`
    the services that are AI use, and `ident` the Identities map in force: its domains and
    alias lists for the same-person test (`address_ctes`, D299)."""
    found: dict[tuple[str, str, str, str | None], Hit] = {}
    if (
        s.copilot_jailbreak
        or s.copilot_xpia
        or (s.copilot_label and s.labels)
        or (s.copilot_connector)
    ):
        _merge(found, copilot(engine, s, since, now), add=True)
    if s.mcp_failures:
        _merge(found, mcp_failures(engine, s, since, now), add=False)
    if s.session_tokens:
        _merge(found, session_tokens(engine, s, since, now), add=False)
    if s.paste_site and s.paste_domains:
        _merge(found, paste_site(engine, s, since, now, tz, catalog, ai_ids, ident), add=True)
    return sorted(found.values(), key=lambda h: h.at)


def _merge(
    found: dict[tuple[str, str, str, str | None], Hit], hits: Iterable[Hit], add: bool
) -> None:
    """One hit per rule, person, and hour (and session, for rule 6): counts add up (`add`)
    or the largest stays."""
    for h in hits:
        had = found.setdefault((h.rule, h.who, h.hour(), h.session), h)
        if had is h:
            continue
        had.at, had.first, had.last = (
            min(had.at, h.at),
            min(had.first, h.first),
            max(had.last, h.last),
        )
        had.count = had.count + h.count if add else max(had.count, h.count)
        had.what |= h.what
        had.sources |= h.sources
        had.seen |= h.seen
        had.rows |= h.rows


# Rules 1 to 4: every Copilot interaction that is a hit of a rule that is on (`$jb`, `$xp`,
# a label in `$labels`, a plugin or agent id not in `$allowed`), of each person and hour
# with one received after `$since`, so an hour that crosses checks is judged whole. Paged in
# a fixed order, so none is left unread before the cursor moves.
def copilot_sql(page: int) -> str:
    """The Copilot rules' query, `page` rows at a time (read when it runs)."""
    return f"""
WITH c AS (
  SELECT nullif(actor_user_name, '') AS who, time AS t, time_observed AS obs, source_id,
         event_id, ai_thread_id, nullif(src_endpoint_ip, '') AS ip,
         coalesce(ai_jailbreak, false) AS jb, coalesce(ai_xpia, false) AS xp,
         ai_label_ids, ai_plugin_ids
  FROM events
  WHERE template_id = 'm365_management_activity' AND message = 'CopilotInteraction'
    AND (($jb AND ai_jailbreak) OR ($xp AND ai_xpia)
      OR list_has_any(string_split(coalesce(ai_label_ids, ''), ','), CAST($labels AS VARCHAR[]))
      OR ($con AND ai_plugin_ids IS NOT NULL AND NOT list_has_all(
           CAST($allowed AS VARCHAR[]), string_split(ai_plugin_ids, ','))))
),
n AS (SELECT DISTINCT who, date_trunc('hour', t) AS h FROM c WHERE obs > $since)
SELECT c.who, c.t, c.source_id, c.ai_thread_id, c.ip, c.jb, c.xp,
       c.ai_label_ids, c.ai_plugin_ids
FROM c JOIN n ON c.who = n.who AND date_trunc('hour', c.t) = n.h
ORDER BY c.t, c.event_id
LIMIT {int(page)} OFFSET $offset"""  # noqa: S608  # fixed SQL text; values are parameters


def copilot(engine: QueryEngine, s: Settings, since: datetime, now: datetime) -> list[Hit]:
    """Rules 1 to 4, one hit per rule and Copilot interaction (merged per person and hour):
    Microsoft's jailbreak mark (1) or cross-prompt injection mark (2), a chosen sensitivity
    label on what Copilot read (3), or a plugin or agent id not on the allowed list (4)."""
    scope = QueryScope(None, now - COPILOT_BACK, now)
    labels, allowed = set(s.labels), set(s.connectors)
    params: dict[str, Any] = {
        "since": since, "jb": s.copilot_jailbreak, "xp": s.copilot_xpia,
        "labels": sorted(labels) if s.copilot_label else [], "con": s.copilot_connector,
        "allowed": sorted(allowed),
    }  # fmt: skip
    rows: list[Any] = []
    sql = copilot_sql(MAX_ROWS)
    while True:  # every page: no hit is left unread before the cursor moves
        page = engine.run(sql, scope, {**params, "offset": len(rows)},
                          timeout_s=TIMEOUT_S).rows  # fmt: skip
        rows += page
        if len(page) < MAX_ROWS:
            break
    out = []
    for who, t, src, thread, ip, jb, xp, label_ids, plugin_ids in rows:
        found = {
            JAILBREAK: (s.copilot_jailbreak and bool(jb), set[str]()),
            XPIA: (s.copilot_xpia and bool(xp), set[str]()),
            LABEL: (s.copilot_label, set(_split(label_ids)) & labels),
            CONNECTOR: (s.copilot_connector, set(_split(plugin_ids)) - allowed),
        }
        for rule, (on, what) in found.items():
            if on and (what or rule in (JAILBREAK, XPIA)):
                at = _utc(t)
                out.append(Hit(
                    rule, str(who), False, at, at, at, 1, what, {str(src)},
                    seen={str(ip)} if ip else set(), rows={str(thread)} if thread else set(),
                ))  # fmt: skip
    return out


_HOUR = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}")


def hit_where(rule: str, ids: list[str], hour: str | None) -> str | None:
    """The interactions a Copilot item's drill opens (rules 1 to 4): its rule's hits in its
    hour, so the drill's rows are the item's count. `ids` are the labels or the plugin and
    agent ids it matched (stored on the item), quoted; None when it cannot say."""
    cond = {JAILBREAK: "ai_jailbreak", XPIA: "ai_xpia"}.get(rule)
    if rule in (LABEL, CONNECTOR) and ids:
        col = "ai_label_ids" if rule == LABEL else "ai_plugin_ids"
        cond = f"list_has_any(string_split(coalesce({col}, ''), ','), {lits(ids)})"
    if cond is None or hour is None or not _HOUR.fullmatch(hour):
        return None
    start = datetime.strptime(hour, "%Y-%m-%dT%H").replace(tzinfo=UTC)
    return (
        f"{cond} AND time >= TIMESTAMPTZ '{start.isoformat()}'"
        f" AND time < TIMESTAMPTZ '{(start + timedelta(hours=1)).isoformat()}'"
    )


def _split(ids: object) -> list[str]:
    return [x for x in str(ids or "").split(",") if x]


def _new_sql(where: str) -> str:
    """Sessions with records received after `$since`, newest first."""
    return f"""
SELECT {_a("session_id")} AS sid, max(time_observed) AS seen
FROM events
WHERE {where} AND time_observed > $since AND {_a("session_id")} IS NOT NULL
GROUP BY 1 ORDER BY seen DESC LIMIT {MAX_KEYS}"""  # noqa: S608  # fixed SQL text


NEW_HOOK_SESSIONS = _new_sql(f"template_id = 'claude_hooks' AND {NOT_TEST}")
NEW_TOKEN_SESSIONS = _new_sql(TOKEN_ROWS)

_CALL, _FAIL = "claude_hooks.pre_tool_use", "claude_hooks.post_tool_use_failure"
# Rule 5: in one session, an MCP tool call followed within $minutes by $failures or more
# failed tool calls; the hooks cannot tell a refused call from an interrupted one. The
# agent is keyed as AI Watch's burst alert keys it (`app.ai.watch_base.BLOCKED_SQL`).
MCP_FAILURES_SQL = f"""
WITH {one_copy("one", f"{_a('session_id')} IN (SELECT unnest($sessions))")},
s AS (
  SELECT {_a("session_id")} AS sid, coalesce(time, time_observed) AS t, message,
         nullif({_a("mcp_server_name")}, '') AS mcp, source_id,
         nullif(actor_user_name, '') AS person, device_hostname AS machine
  FROM one
  WHERE message IN ('{_CALL}', '{_FAIL}') AND {counted(_a("tool_name"))}
),
hit AS (
  SELECT c.sid, c.mcp, list(f.t ORDER BY f.t) AS fails
  FROM s c JOIN s f ON f.sid = c.sid AND f.message = '{_FAIL}' AND f.t >= c.t
    AND f.t <= c.t + to_minutes(CAST($minutes AS BIGINT))
  WHERE c.message = '{_CALL}' AND c.mcp IS NOT NULL
  GROUP BY c.sid, c.mcp, c.t
  HAVING count(*) >= $failures
),
who AS (
  SELECT sid, coalesce(any_value(person), any_value(machine), '?') AS who,
         count(person) = 0 AS by_machine, min(t) AS first_t, max(t) AS last_t,
         list(DISTINCT source_id ORDER BY source_id) AS sources
  FROM s GROUP BY sid
)
SELECT who.who, who.by_machine, list_extract(hit.fails, CAST($failures AS BIGINT)) AS hit_at,
       len(hit.fails), who.first_t, who.last_t, hit.mcp, who.sources, sid
FROM hit JOIN who USING (sid)
ORDER BY hit_at"""  # noqa: S608  # fixed SQL text; values are parameters

# Rule 6: a session's input and output tokens, cache reads and writes left out, past
# $tokens; `at` is the record that crossed it.
SESSION_TOKENS_SQL = f"""
WITH t AS (
  SELECT {_a("session_id")} AS sid, coalesce(time, time_observed) AS t, {TOKEN_VALUE} AS v,
         {WHO_EXPR} AS person, device_hostname AS machine, source_id
  FROM events
  WHERE {TOKEN_ROWS} AND {_a("session_id")} IN (SELECT unnest($sessions))
    AND {TOKEN_KIND} IN ('input', 'output')
),
c AS (
  SELECT *, sum(v) OVER (PARTITION BY sid ORDER BY t, v ROWS UNBOUNDED PRECEDING) AS run
  FROM t WHERE {TOKEN_OK}
)
SELECT coalesce(any_value(person), any_value(machine), '?'), count(person) = 0,
       min(t) FILTER (WHERE run > $tokens) AS hit_at, CAST(max(run) AS BIGINT), min(t), max(t),
       NULL, list(DISTINCT source_id ORDER BY source_id), sid
FROM c GROUP BY sid
HAVING max(run) > $tokens
ORDER BY hit_at"""  # noqa: S608  # fixed SQL text; values are parameters


def _sessions(engine: QueryEngine, new_sql: str, since: datetime, scope: QueryScope) -> list[str]:
    rows = engine.run(new_sql, scope, {"since": since}, timeout_s=TIMEOUT_S).rows
    return [str(r[0]) for r in rows]


def _hits(rule: str, rows: Iterable[Any], keyed: bool = False) -> list[Hit]:
    """Hits from rule rows; `session`, the last column, is the session a hit is about (its
    row on Activity), and with `keyed` also the item's key (rule 6: once per session)."""
    out = []
    for who, by_machine, at, n, first, last, what, sources, session in rows:
        sid = None if session is None else str(session)
        out.append(
            Hit(rule, str(who), bool(by_machine), _utc(at), _utc(first), _utc(last), int(n),
                {str(what)} if what else set(), {str(x) for x in sources or []},
                sid if keyed else None, rows={sid} if sid else set())
        )  # fmt: skip
    return out


def mcp_failures(engine: QueryEngine, s: Settings, since: datetime, now: datetime) -> list[Hit]:
    scope = QueryScope(None, now - SESSION_BACK, now)
    sessions = _sessions(engine, NEW_HOOK_SESSIONS, since, scope)
    if not sessions:
        return []
    params = {"sessions": sessions, "failures": s.failures, "minutes": s.minutes}
    return _hits(
        MCP_FAILURES, engine.run(MCP_FAILURES_SQL, scope, params, timeout_s=TIMEOUT_S).rows
    )


def session_tokens(engine: QueryEngine, s: Settings, since: datetime, now: datetime) -> list[Hit]:
    sessions = _sessions(
        engine, NEW_TOKEN_SESSIONS, since, QueryScope(None, now - SESSION_BACK, now)
    )
    if not sessions:
        return []
    params = {"sessions": sessions, "tokens": s.tokens}
    scope = QueryScope(None, now - TOKENS_BACK, now)  # each session from its start
    rows = engine.run(SESSION_TOKENS_SQL, scope, params, timeout_s=TIMEOUT_S).rows
    return _hits(SESSION_TOKENS, rows, keyed=True)


# A person (or device) and the install-time-zone day of a use row, as one text key.
_KEY_DAY = "coalesce(who, machine) || '|' || CAST(CAST(timezone($tz, t) AS DATE) AS VARCHAR)"


def _paste_new_sql(pairs: list[tuple[str, str]]) -> str:
    """Each person (or device) and day, since `$first`, with a paste-site contact or AI use
    (`$ai`, not vendor tags) received after `$since`: a late record for yesterday judges
    yesterday again, and AI use after the day's contact judges the contact. Every key, in
    a fixed order: none is dropped, so the cursor never moves past one not judged."""
    return f"""
WITH {_use_ctes(pairs, False, " AND time_observed > $since")}
SELECT DISTINCT {_KEY_DAY} AS kd FROM r
WHERE coalesce(who, machine) IS NOT NULL AND t >= $first
  AND (starts_with(service_id, '{_PASTE_ID}') OR list_contains($ai, service_id))
ORDER BY kd
LIMIT {MAX_KEYS} OFFSET $offset"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


def _paste_sql(pairs: list[tuple[str, str]]) -> str:
    """Rule 7 over each whole day in `$keys` ("<person or device>|<day>"): each hour the key
    contacted a paste site, when it used an AI service (`$ai`) that same day, from the AI
    usage rows (`_use_ctes`, D283), so an address is read as the person who had it."""
    return f"""
WITH {_use_ctes(pairs, False)},
kr AS (
  SELECT coalesce(who, machine) AS k, {_KEY_DAY} AS kd, * FROM r
  WHERE coalesce(who, machine) IS NOT NULL AND list_contains($keys, {_KEY_DAY})
),
p AS (
  SELECT * FROM kr
  WHERE starts_with(service_id, '{_PASTE_ID}')
    AND kd IN (SELECT kd FROM kr WHERE list_contains($ai, service_id))
)
SELECT k, count(who) = 0, min(first_t), sum(n)::BIGINT, min(first_t), max(last_t),
       list(DISTINCT service_id ORDER BY service_id), list(DISTINCT source_id ORDER BY source_id),
       list(DISTINCT ip ORDER BY ip) FILTER (WHERE ip IS NOT NULL),
       list(DISTINCT machine ORDER BY machine) FILTER (WHERE machine IS NOT NULL)
FROM p GROUP BY k, t
ORDER BY 3
LIMIT {MAX_ROWS}"""  # noqa: S608  # fixed SQL text; domains checked against DOMAIN in _values


def _midnight(day: date, tz: str) -> datetime:
    return datetime.combine(day, time(0), ZoneInfo(tz))


def paste_site(
    engine: QueryEngine,
    s: Settings,
    since: datetime,
    now: datetime,
    tz: str,
    catalog: list[tuple[str, str]],
    ai_ids: list[str],
    ident: IdentityMap,
) -> list[Hit]:
    """Rule 7: every day (yesterday and today, in `tz`) that new records touch is judged
    whole, so contacts after the last check before midnight are not left out."""
    paste = {f"{_PASTE_ID}{i}": d for i, d in enumerate(s.paste_domains)}
    pairs = [*catalog, *((sid, d) for sid, d in paste.items())]
    first = _midnight(now.astimezone(ZoneInfo(tz)).date() - timedelta(days=1), tz)
    if not ai_ids:
        return []
    new_sql, sql, out = _paste_new_sql(pairs), _paste_sql(pairs), []
    # From before the day too, so an address is read as the person a sign-in or a lease gave
    # it to before midnight (`match_scope`); only the day's hours count.
    scope, lo = match_scope(QueryScope(None, first, now))
    offset = 0
    while True:  # page through every key with something new: none is left unjudged
        params: dict[str, Any] = {"since": since, "first": first, "tz": tz, "ai": ai_ids,
                                  "offset": offset, **ident.sql_values(), **lo}  # fmt: skip
        keys = [str(r[0]) for r in engine.run(new_sql, scope, params, timeout_s=TIMEOUT_S).rows]
        if keys:
            out += _paste_page(engine, sql, keys, ai_ids, tz, now, paste, ident)
        if len(keys) < MAX_KEYS:
            return out
        offset += MAX_KEYS


def _paste_page(
    engine: QueryEngine,
    sql: str,
    keys: list[str],
    ai_ids: list[str],
    tz: str,
    now: datetime,
    paste: dict[str, str],
    ident: IdentityMap,
) -> list[Hit]:
    start = _midnight(min(date.fromisoformat(k.rsplit("|", 1)[1]) for k in keys), tz)
    scope, lo = match_scope(QueryScope(None, start, now))
    params = {"keys": keys, "ai": ai_ids, "tz": tz, **ident.sql_values(), **lo}
    rows = engine.run(sql, scope, params, timeout_s=TIMEOUT_S).rows
    out = []
    for k, by_machine, at, n, first_t, last, sids, sources, ips, machines in rows:
        hit = _hits(PASTE_SITE, [(k, by_machine, at, n, first_t, last, None, sources, None)])[0]
        hit.what = {paste[str(x)] for x in sids or [] if str(x) in paste}
        hit.seen = {str(x) for x in [*(ips or []), *(machines or [])]}
        out.append(hit)
    return out


def _utc(v: object) -> datetime:
    d = flags.moment(v)
    if d is None:
        raise ValueError("a hit without a time")
    return d.astimezone(UTC)
