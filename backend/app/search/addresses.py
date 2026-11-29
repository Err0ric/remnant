"""Who had an address at the time (ADR-0020 row 1, ADR-0029 / D107).

Network logs often name only an address. Logs the server already has tie addresses to
people and machines, as **spans** with a start and an end:

- vpn: a GlobalProtect login (its private address) gives the person and laptop; it ends
  at its logout or the next login on the address; cap 24 h.
- userid: a Palo Alto User-ID login gives the person; ends at its logout or the next
  mapping; cap 12 h.
- logon: a successful OCSF Authentication (Windows 4624 and others) gives the person and
  workstation; ends at the next logon on the address; cap 12 h.
- dhcp: a DHCP lease (Palo Alto system log, subtype dhcp) gives the machine and MAC. As
  in the library's `who_had_ip` (D272, D278), lines in its order (a start before an end in
  the same second): a lease runs from its start line until its machine's end line, the
  next start on the address, or 24 h, whichever is first. An end line while another
  machine's lease runs ends nothing; one with no lease running covers back to the later of
  the address's previous line and 24 h before it. So an hour resolves the same whatever
  the range, as long as the lines within 24 h of it are read (the point lookup reads 24 h
  each side).

A span that ran into its cap is marked `capped`: shown as "no logout seen (assumed until
...)", never as fact (D107 C1). DHCP names a machine, never a person (row 6). A machine
named by DHCP (or a logon) gets a person through a successful Microsoft 365 sign-in on
that machine in the 24 hours before, when only one person (one Identities key, without
aliases: `address_ctes`) signed in on it (row 5a, D107 C2): the match then shows both steps.

Precedence for the person: VPN, then User-ID, then logon, then a sign-in on the device;
for the machine: VPN laptop, then DHCP, then logon workstation (row 5). Microsoft 365
sign-ins never name an address: their address is the office's public egress.

Deterministic SQL over the caller's own events view, so a person sees only matches from
sources they may read (rule 13, D107 C4); matches are computed per query, so they age out
with the events they come from.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from app.core.errors import ParamInvalidError
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.persons import person_sql
from app.search.identity import key_sql

MAX_AGE_HOURS = 24  # the longest cap: how far before a range a span may start
CAPS = {"vpn": 24, "userid": 12, "logon": 12, "dhcp": 24}
SIGNIN_HOURS = 24  # a sign-in on a device names its person for this long (row 5a)

_ACTOR = "nullif(trim(actor_user_name), '')"
# Machine accounts (WS01$), service accounts, and role names name no person (`is_person`).
_WHO = person_sql(_ACTOR)
_HOST = (
    "coalesce(nullif(nullif(trim(src_endpoint_hostname), ''), '-'),"
    f" CASE WHEN ends_with({_ACTOR}, '$') THEN rtrim(regexp_replace({_ACTOR},"
    " '^[^\\\\]*\\\\', ''), '$') END)"
)
# Values that name no address: empty, a dash, loopback (a logon on the machine itself), and
# the unspecified address. Left out of every list and count of addresses (owner,
# 2026-11-27; D293) and of the address-to-person rule; events keep them.
NO_ADDRESS: Final[tuple[str, ...]] = ("", "-", "127.0.0.1", "::1", "0.0.0.0")  # noqa: S104  # values, not a bind
_BAD_IP = "(" + ", ".join(f"'{a}'" for a in NO_ADDRESS) + ")"


def address_sql(col: str) -> str:
    """`col` when it holds an address, else NULL (`NO_ADDRESS`). `col` is fixed text."""
    return f"CASE WHEN {col} NOT IN {_BAD_IP} THEN {col} END"


_TS = "coalesce(time, time_observed)"
# What a DHCP line says, read the same way by the library's who_had_ip, which embeds these
# verbatim (a test holds them equal): the address, machine, MAC, and whether it ended.
DHCP_IP = "regexp_extract(message, 'lease (?:started|ended) ip ([0-9a-fA-F.:]+)', 1)"
DHCP_HOST = "nullif(nullif(regexp_extract(message, 'hostname ([^,\\s]+)', 1), ''), '[Unavailable]')"
DHCP_MAC = "nullif(regexp_extract(message, 'mac ([0-9A-Fa-f:]{17})', 1), '')"
DHCP_ENDED = "message LIKE '%lease ended%'"
_CAP = "CASE kind " + " ".join(f"WHEN '{k}' THEN INTERVAL {h} HOUR" for k, h in CAPS.items())
_CAP += " END"
_DHCP_CAP = f"INTERVAL {CAPS['dhcp']} HOUR"

# Every event that starts (`fin` false) or ends (`fin` true) a span on an address, and
# every Microsoft 365 sign-in on a machine (`sign`, with `dev`): the raw observations, read
# from events. Columns: kind, ip, t, who, host, mac, fin, src, dev.
IDENT_RAW = f"""
  SELECT 'logon' AS kind, src_endpoint_ip AS ip, {_TS} AS t, {_WHO} AS who, {_HOST} AS host,
         CAST(NULL AS VARCHAR) AS mac, false AS fin, source_id AS src,
         CAST(NULL AS VARCHAR) AS dev
  FROM events
  WHERE class_uid = 3002 AND coalesce(status_id, 1) = 1 AND coalesce(activity_id, 1) IN (1, 3)
    AND src_endpoint_ip IS NOT NULL AND src_endpoint_ip NOT IN {_BAD_IP}
    AND template_id NOT IN ('paloalto_globalprotect', 'paloalto_userid')
    AND template_id NOT LIKE 'm365%'
  UNION ALL
  SELECT 'userid', src_endpoint_ip, {_TS}, {_WHO}, NULL, NULL,
         coalesce(activity_id, 1) = 2, source_id, NULL
  FROM events
  WHERE template_id = 'paloalto_userid' AND src_endpoint_ip IS NOT NULL
    AND src_endpoint_ip NOT IN {_BAD_IP}
  UNION ALL
  SELECT 'vpn', json_extract_string(unmapped, '$.private_ip'), {_TS}, {_WHO},
         nullif(trim(src_endpoint_hostname), ''), NULL, coalesce(activity_id, 1) = 2,
         source_id, NULL
  FROM events
  WHERE template_id = 'paloalto_globalprotect' AND coalesce(activity_id, 1) IN (1, 2)
    AND coalesce(json_extract_string(unmapped, '$.private_ip'), '') NOT IN {_BAD_IP}
  UNION ALL
  SELECT 'dhcp', {DHCP_IP}, {_TS}, NULL, {DHCP_HOST}, {DHCP_MAC}, {DHCP_ENDED}, source_id, NULL
  FROM events
  WHERE template_id = 'paloalto_system' AND json_extract_string(unmapped, '$.subtype') = 'dhcp'
    AND {DHCP_IP} <> ''
  UNION ALL
  SELECT 'sign', NULL, {_TS}, {_WHO}, NULL, NULL, false, source_id, lower(device_hostname)
  FROM events
  WHERE template_id = 'm365_signin' AND coalesce(status_id, 1) = 1
    AND nullif(trim(device_hostname), '') IS NOT NULL AND {_WHO} IS NOT NULL"""  # noqa: S608

# The same observations kept per closed day by the AI rollup (`ai_ident`, server queries
# only): the days in `$covered` are read from it, their events are never opened.
# The rule for who is a person is applied as they are read, so a day kept before the rule
# changed reads as one kept after (D292): `addr_np` holds the kept names that are no
# person's, tested once per name.
KEPT_NP = f"""addr_np AS (
  SELECT who AS w FROM (SELECT DISTINCT who FROM ai_ident)
  WHERE who IS NOT NULL AND {person_sql("who")} IS NULL
),
"""  # noqa: S608  # fixed SQL text
IDENT_KEPT = """
  UNION ALL
  SELECT kind, ip, t, CASE WHEN who IN (SELECT w FROM addr_np) THEN NULL ELSE who END AS who,
         host, mac, fin, src, dev
  FROM ai_ident
  WHERE (src || '|' || day) IN (SELECT unnest($covered))
    AND (kind <> 'sign' OR who NOT IN (SELECT w FROM addr_np))"""


def obs_sql(kept: bool = False) -> str:
    """CTEs from the observations to `addr_span`, `addr_user`, `addr_host`, and `dev_sign`.
    With `kept`, closed days come from the rollup's `ai_ident` (ADR-0035 row 8, F63)."""
    return f"""{KEPT_NP if kept else ""}addr_raw AS ({IDENT_RAW}{IDENT_KEPT if kept else ""}
),
addr_ev AS (
  SELECT kind, ip, t, who, host, mac, fin, src FROM addr_raw
  WHERE kind NOT IN ('sign', 'dhcp')
),
-- DHCP lines (D278) in who_had_ip's order. `nxt`: the next start on the address; `own`:
-- this machine's next end line; `prv`: the address's previous line.
addr_dl AS (
  SELECT ip, t, host, mac, fin, src, coalesce(mac, host, '') AS h, lag(t) OVER a AS prv,
         min(CASE WHEN NOT fin THEN t END)
           OVER (a ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING) AS nxt,
         min(CASE WHEN fin THEN t END) OVER (
           PARTITION BY ip, coalesce(mac, host, '') ORDER BY t, fin
           ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS own
  FROM addr_raw WHERE kind = 'dhcp'
  WINDOW a AS (PARTITION BY ip ORDER BY t, fin)
),
-- The lease running at each line: the last start's stop and machine.
addr_dr AS (
  SELECT *, last_value(CASE WHEN NOT fin THEN least(nxt, own, t + {_DHCP_CAP}) END IGNORE NULLS)
              OVER r AS run_stop,
            last_value(CASE WHEN NOT fin THEN h END IGNORE NULLS) OVER r AS run_h
  FROM addr_dl
  WINDOW r AS (PARTITION BY ip ORDER BY t, fin ROWS UNBOUNDED PRECEDING)
),
addr_span AS (
  SELECT kind, ip, t AS start, who, host, mac, src,
         least(coalesce(nxt, t + {_CAP}), t + {_CAP}) AS stop,
         nxt IS NULL OR nxt > t + {_CAP} AS capped
  FROM (
    SELECT *, lead(t) OVER (PARTITION BY kind, ip ORDER BY t, fin DESC) AS nxt FROM addr_ev
  ) WHERE NOT fin
  UNION ALL
  SELECT 'dhcp', ip, t, NULL, host, mac, src, run_stop,
         coalesce(least(nxt, own) > t + {_DHCP_CAP}, true)
  FROM addr_dr WHERE NOT fin
  UNION ALL
  SELECT 'dhcp', ip, greatest(prv, t - {_DHCP_CAP}), NULL, host, mac, src, t, false
  FROM addr_dr WHERE fin AND (run_stop IS NULL OR run_stop < t OR (run_stop = t AND run_h <> h))
),
addr_user AS (
  SELECT ip, start AS t, stop, who, kind, capped, src,
         CASE kind WHEN 'vpn' THEN 0 WHEN 'userid' THEN 1 ELSE 2 END AS rank
  FROM addr_span WHERE who IS NOT NULL
),
addr_host AS (
  SELECT ip, start AS t, stop, host, kind, capped, src,
         CASE kind WHEN 'vpn' THEN 0 WHEN 'dhcp' THEN 1 ELSE 2 END AS rank
  FROM addr_span WHERE host IS NOT NULL
),
dev_sign AS (
  SELECT dev, t, who, src,
         lag(who) OVER (PARTITION BY dev ORDER BY t) AS prev_who,
         lag(t) OVER (PARTITION BY dev ORDER BY t) AS prev_t
  FROM addr_raw WHERE kind = 'sign'
)"""  # noqa: S608  # fixed text


OBS_SQL = obs_sql()


def address_ctes(
    src: str, need: str = "true", obs: bool = True, kept: bool = False, org: str = "$id_org"
) -> str:
    """CTEs ending in `addr(ip, hr, rwho, rhost, ...)`: the person and machine behind
    each address of `src` (a CTE with columns `ip` and `t`) in each hour, for rows where
    `need` holds, with how each was matched (D107 C1): `rwho_how`, `rwho_at`,
    `rwho_capped`, `rwho_src`, `rhost_how`, `rhost_at`, `rhost_capped`, `rhost_src`, and
    `rwho_dev` when the person came through a sign-in on the machine.

    One person signed in on the machine names it; several people do not: people by
    Identities key with the organization domains `org` (a SQL list: the bound `$id_org`, a
    literal, or `{{org_domains}}` in Search), never by an alias, which a viewer's own rows
    may not show (T70, D219). The domains change only names in the caller's own rows.

    `obs=False` when OBS_SQL is already earlier in the same WITH. `src`, `need`, and `org`
    are fixed text from the caller, never user input."""
    head = f"{obs_sql(kept)},\n" if obs else ""
    return f"""{head}addr_need AS (
  SELECT DISTINCT ip, date_trunc('hour', t) AS hr FROM {src}
  WHERE ip IS NOT NULL AND ({need})
),
addr_u AS (
  SELECT n.ip, n.hr, arg_min(u.who, (u.rank, -epoch(u.t))) AS who,
         arg_min(u.kind, (u.rank, -epoch(u.t))) AS how,
         arg_min(u.t, (u.rank, -epoch(u.t))) AS at,
         arg_min(u.capped, (u.rank, -epoch(u.t))) AS capped,
         arg_min(u.src, (u.rank, -epoch(u.t))) AS src
  FROM addr_need n JOIN addr_user u
    ON n.ip = u.ip AND u.t < n.hr + INTERVAL 1 HOUR AND u.stop > n.hr
  GROUP BY 1, 2
),
addr_h AS (
  SELECT n.ip, n.hr, arg_min(h.host, (h.rank, -epoch(h.t))) AS host,
         arg_min(h.kind, (h.rank, -epoch(h.t))) AS how,
         arg_min(h.t, (h.rank, -epoch(h.t))) AS at,
         arg_min(h.capped, (h.rank, -epoch(h.t))) AS capped,
         arg_min(h.src, (h.rank, -epoch(h.t))) AS src
  FROM addr_need n JOIN addr_host h
    ON n.ip = h.ip AND h.t < n.hr + INTERVAL 1 HOUR AND h.stop > n.hr
  GROUP BY 1, 2
),
addr_d AS (
  SELECT h.ip, h.hr, arg_max(s.who, s.t) AS who, max(s.t) AS at, arg_max(s.src, s.t) AS src,
         count(DISTINCT {key_sql("s.who").replace("$id_org", org)}) AS people
  FROM addr_h h JOIN dev_sign s
    ON s.dev = lower(h.host) AND s.t < h.hr + INTERVAL 1 HOUR
   AND s.t >= h.hr + INTERVAL 1 HOUR - INTERVAL {SIGNIN_HOURS} HOUR
  GROUP BY 1, 2
),
addr AS (
  SELECT n.ip, n.hr,
         coalesce(u.who, CASE WHEN d.people = 1 THEN d.who END) AS rwho,
         h.host AS rhost,
         CASE WHEN u.who IS NOT NULL THEN u.how
              WHEN d.people = 1 THEN 'signin'
              WHEN d.people > 1 THEN 'several' END AS rwho_how,
         CASE WHEN u.who IS NOT NULL THEN u.at ELSE d.at END AS rwho_at,
         coalesce(u.capped, false) AND u.who IS NOT NULL AS rwho_capped,
         CASE WHEN u.who IS NOT NULL THEN u.src ELSE d.src END AS rwho_src,
         CASE WHEN u.who IS NULL AND d.people >= 1 THEN h.host END AS rwho_dev,
         h.how AS rhost_how, h.at AS rhost_at, coalesce(h.capped, false) AS rhost_capped,
         h.src AS rhost_src
  FROM addr_need n
  LEFT JOIN addr_u u ON u.ip = n.ip AND u.hr = n.hr
  LEFT JOIN addr_h h ON h.ip = n.ip AND h.hr = n.hr
  LEFT JOIN addr_d d ON d.ip = n.ip AND d.hr = n.hr
)"""  # noqa: S608  # fixed text from callers in this package


def join_addr(alias: str) -> str:
    """The join that adds `addr.rwho` and `addr.rhost` to rows of `alias`."""
    return f"LEFT JOIN addr ON {alias}.ip = addr.ip AND date_trunc('hour', {alias}.t) = addr.hr"


LOOKUP_SQL = f"""WITH {OBS_SQL}
SELECT kind, start, stop, capped, who, host, mac, src FROM addr_span
WHERE ip = $ip AND start <= $at AND stop > $at - INTERVAL 1 SECOND
ORDER BY start DESC
LIMIT 20"""  # noqa: S608  # fixed text; the address and time are parameters

SIGNIN_SQL = f"""WITH {OBS_SQL}
SELECT who, max(t) AS t, any_value(src) FROM dev_sign
WHERE dev = lower($host) AND t <= $at AND t >= $at - INTERVAL {SIGNIN_HOURS} HOUR
GROUP BY 1 ORDER BY 2 DESC LIMIT 5"""  # noqa: S608  # fixed text; parameters only


@dataclass(frozen=True, slots=True)
class Span:
    """One match that held the address at the time, as the lookup panel lists it."""

    kind: str  # vpn | userid | logon | dhcp | signin
    start: str
    end: str | None  # None: open (no end seen before the cap)
    capped: bool  # no end seen: assumed until `end` (the cap)
    person: str | None
    machine: str | None
    mac: str | None
    source: str


@dataclass(frozen=True, slots=True)
class AddressHolder:
    kind: str  # "user" or "host"
    name: str
    last_seen: str
    events: int


def _iso(v: object) -> str:
    t = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).isoformat()


def spans(engine: QueryEngine, scope: QueryScope, ip: str, at: datetime) -> list[Span]:
    """The spans that held `ip` at `at`, newest first, and for a machine one of them
    names, the sign-ins on it that can name its person (D107 C1, C2)."""
    try:
        clean = str(ipaddress.ip_address(ip.strip()))
    except ValueError as exc:
        raise ParamInvalidError("Give an IP address") from exc
    at = at.astimezone(UTC)
    # Lines up to 24 h after `at` too: an end line there can be what held it (D278).
    window = QueryScope(
        scope.sources, at - timedelta(hours=MAX_AGE_HOURS), at + timedelta(hours=MAX_AGE_HOURS)
    )
    out: list[Span] = []
    hosts: list[str] = []
    for kind, start, stop, capped, who, host, mac, src in engine.run(
        LOOKUP_SQL, window, {"ip": clean, "at": at}, timeout_s=20
    ).rows:
        out.append(
            Span(
                str(kind),
                _iso(start),
                _iso(stop) if stop is not None else None,
                bool(capped),
                who,
                host,
                mac,
                str(src),
            )
        )
        if host and str(host) not in hosts:
            hosts.append(str(host))
    for host in hosts[:3]:
        for who, t, src in engine.run(
            SIGNIN_SQL, window, {"host": host, "at": at}, timeout_s=20
        ).rows:
            out.append(Span("signin", _iso(t), None, False, str(who), host, None, str(src)))
    return out


def lookup(engine: QueryEngine, scope: QueryScope, ip: str, at: datetime) -> list[AddressHolder]:
    """Who and which machine had `ip` at `at`, from the spans (kept for older callers)."""
    found: dict[tuple[str, str], AddressHolder] = {}
    for s in spans(engine, scope, ip, at):
        for kind, name in (("user", s.person), ("host", s.machine)):
            if name and (kind, name) not in found and not (kind == "user" and s.kind == "dhcp"):
                found[(kind, name)] = AddressHolder(kind, name, s.start, 1)
    return list(found.values())
