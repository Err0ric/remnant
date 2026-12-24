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

A span that ran into its cap is marked `capped`: shown as "no sign-out seen, assumed until
..." ("no end seen" for a DHCP lease), never as fact (D107 C1). DHCP names a machine,
never a person (row 6). Microsoft 365 sign-ins never name an address: their address is the
office's public egress.

The machine behind an address is found per hour: VPN laptop, then DHCP, then logon
workstation (row 5). The person is found per row, a row being one address with the times
of its first and last event (`f`, `l`): AI usage keeps one row per service, address, and
hour. A person is named only when one person held the address for the whole row (ADR-0048
C1, C2, T5); nothing picks one of two. The person kinds, strongest first: vpn, userid,
logon. The rules, as `obs_sql` and `address_ctes` hold them:

- O1: person observations and sign-ins on a machine are read as a closed day keeps them
  (D124): the first and last time of each mapping per hour (`REDUCE`). Live events and a
  build of today so far are reduced as they are read; a closed day's rows are the reduced
  ones already and are read as they are, so a day reads the same before and after it
  closes. DHCP lines are read as they are.
- O2: a person's hold runs from a login to the next later login or logout of its kind on
  the address, or its cap. Two logins in the same instant both hold the address.
- O3: between a mapping's first and last time in an hour nothing is kept (a hull). A
  person seen at both ends may hold any moment between them; a logout seen at both ends (a
  break) may have ended a hold between them; a machine seen at both ends may have had the
  address at any moment between them.
- O4: an observation that names no person (a machine account, a service account: D292)
  neither starts nor ends nor breaks a person's hold (D296, ADR-0048 row A1): a workstation's
  own account logs on many times an hour, whoever sits at it. Its logout counts as
  little: only a person's logout ends or breaks a hold. It still says which machine
  has the address: a machine's span runs from an observation that names it to the next
  later observation of its kind on the address, or its cap.
- V0: no person's span or hull overlaps the row: no match from spans; V5 applies.
- V1: the strongest kind among the spans and hulls found decides.
- V2: attributed when everyone of that kind is one person (one Identities key: the
  organization domains, then the aliases, D299), that person's spans of the kind hold the
  row from `f` to `l` with no gap between them, and no break of the kind overlaps it. A
  weaker kind that disagrees does not demote it.
- V3: also attributed when every span and hull of every kind names that one person, no
  break of any kind overlaps the row, and the spans together hold it from `f` to `l`.
- V4: otherwise possible: the people of the strongest kind when they are two or more
  (else of every kind), up to 3 names and their number, with the reason `handover` (two or
  more people) or `partial` (one person who did not hold the whole row).
- V5: the row's machine is the one whose span held the address at `f` and at `l` when no
  other machine of its kind (the strongest kind found over the row) had it or may have had
  it (a hull) between them: an address that goes to another machine and back within an
  hour is neither machine's. Seen again inside the row or later in the hour, it is still
  that machine. It gets a person from the successful Microsoft 365 sign-ins on it in the
  24 hours before `l` (row 5a, D107 C2): one person, signed in at or before `f`:
  attributed (`signin`, from the newest sign-in read at or before `f`); one person, signed
  in only after `f`: possible (`partial`); two or more: possible (`several`).

An attributed match gives the logged name and start of the span that holds `f`, and whether
the end of the span that holds `l` is assumed. Equal candidates are told apart by name, so
live events, kept days, and every reader pick the same one.

Deterministic SQL over the caller's own events view, so a person sees only matches from
sources they may read (rule 13, D107 C4); matches are computed per query, so they age out
with the events they come from. Every query that matches reads its observations from
`LOOK_BACK` (the longest cap) before its range and counts use only in the range
(`match_scope`), so a hold that started before the range names its person on every page.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Final

from app.ai.identity import person_key
from app.core.errors import ParamInvalidError
from app.engine.duckdb import QueryEngine, QueryScope
from app.engine.persons import person_sql

MAX_AGE_HOURS = 24  # the longest cap: how far before a range a span may start
LOOK_BACK = timedelta(hours=MAX_AGE_HOURS)
CAPS = {"vpn": 24, "userid": 12, "logon": 12, "dhcp": 24}
SIGNIN_HOURS = 24  # a sign-in on a device names its person for this long (row 5a)
# Search SQL's Identities placeholders (D205), which a search binds when it runs, cut to
# the caller's scope (T70, D219): the organization domains, and a use row's person, as the
# pages count people (`identity.people`).
ORG = "{{org_domains}}"
PERSON = "{{person:who}}"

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


def match_scope(scope: QueryScope) -> tuple[QueryScope, dict[str, datetime]]:
    """The scope a query that names the person behind an address runs on, and its `start`:
    the range and the `LOOK_BACK` before it, where a hold that reaches the range can start,
    with `$start` (the range's start) keeping its use rows in the range. One rule for
    every page, so one use row names the same person everywhere."""
    if scope.start is None:
        return scope, {"start": datetime(1970, 1, 1, tzinfo=UTC)}
    return replace(scope, start=scope.start - LOOK_BACK), {"start": scope.start}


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
# The kinds that name a person, strongest first (rule V1), and those that name a machine.
_KINDS = "['vpn', 'userid', 'logon']"
_RANK = "CASE kind WHEN 'vpn' THEN 0 WHEN 'userid' THEN 1 ELSE 2 END"
_HOST_RANK = "CASE kind WHEN 'vpn' THEN 0 WHEN 'dhcp' THEN 1 ELSE 2 END"


def _hour(col: str) -> str:
    """The clock hour (UTC) of a time as a plain timestamp: the key hours are grouped and
    joined by. Read from the microseconds: `date_trunc` on a TIMESTAMPTZ goes through the
    time zone library and costs several times as much on every observation."""
    return f"date_trunc('hour', make_timestamp(epoch_us({col})))"


# Rule O1, the reduction a closed day is kept with (D124, `rollup.IDENT_SQL`): of each
# mapping (kind, address, name, machine, MAC, start or end, source, signed-in machine) the
# first and the last time in each hour. `FIRST_LAST` reads the kept rows back out of it.
REDUCE = f"""SELECT kind, ip, who, host, mac, fin, src, dev, min(t) AS lo, max(t) AS hi
  FROM {{src}}
  GROUP BY kind, ip, who, host, mac, fin, src, dev, {_hour("t")}"""  # noqa: S608  # fixed text
FIRST_LAST = (
    "SELECT kind, ip, unnest(if(lo < hi, [lo, hi], [lo])) AS t, who, host, mac, fin, src, dev FROM"
)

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
# only): the days in `$covered` are read from it once (`addr_kept`), their events are never
# opened. `c`: the row is a closed day's, kept reduced (O1) and read as it is; a build of
# today so far (its label holds an "@", `AiRollup`) is reduced again with the events after
# it. The rule for who is a person is applied as they are read, so a day kept before the
# rule changed reads as one kept after (D292): `addr_np` holds the kept names that are no
# person's, tested once per name.
KEPT_NP = f"""addr_kept AS (
  SELECT kind, ip, t, who, host, mac, fin, src, dev, day NOT LIKE '%@%' AS c FROM ai_ident
  WHERE (src || '|' || day) IN (SELECT unnest($covered))
),
addr_np AS (
  SELECT who AS w FROM (SELECT DISTINCT who FROM addr_kept)
  WHERE who IS NOT NULL AND {person_sql("who")} IS NULL
),
"""  # noqa: S608  # fixed SQL text
IDENT_KEPT = """
  UNION ALL
  SELECT kind, ip, t, CASE WHEN who IN (SELECT w FROM addr_np) THEN NULL ELSE who END AS who,
         host, mac, fin, src, dev, c
  FROM addr_kept WHERE kind <> 'sign' OR who NOT IN (SELECT w FROM addr_np)"""


def _tight(sql: str) -> str:
    """The text without its indentation: a search that embeds the lookup must fit the
    20,000 characters a saved or typed search may have."""
    return re.sub(r"\n +", "\n", sql)


def obs_sql(kept: bool = False, exact: bool = False, only: str = "") -> str:
    """CTEs from the observations to `addr_span`, `addr_user`, `addr_fin`, and `dev_sign`
    (rules O1 to O4 in the module text). With `kept`, closed days come from the rollup's
    `ai_ident` (ADR-0035 row 8, F63). With `exact`, every observation is read and there
    are no hulls: for the point lookup, which reads events only and lists the spans that
    held an address at one moment. `only` (fixed text) names an earlier CTE with the column
    `ip`: observations on other addresses are left out before any span is built (a span
    depends only on its own address's observations)."""
    # addr_span holds two kinds of rows. A person's hold (`m` false, O2 and O4): `cont`
    # says a login ends it, so the next hold starts where this one stops. A machine's (`m`
    # true): from an observation that names a machine to the next of its kind, and the
    # DHCP leases. addr_fin: the breaks (O3), the first and last time in an hour of a
    # person's logout mapping, where they differ.
    # DHCP lines (D278) are read in who_had_ip's order. addr_dl: `nxt` is the next start on
    # the address, `own` this machine's next end line, `prv` the address's previous line.
    # addr_dr: the lease running at each line, as the last start's stop and machine.
    later = "(PARTITION BY kind, ip ORDER BY t GROUPS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING)"
    stop = "least(coalesce(nxt, cap), cap)"
    capped = "nxt IS NULL OR nxt > cap"
    raw = IDENT_RAW
    if kept:
        raw = f"SELECT *, false AS c FROM ({IDENT_RAW}\n){IDENT_KEPT}"  # noqa: S608
    if only:
        raw = f"SELECT * FROM ({raw}\n) WHERE kind = 'sign' OR ip IN (SELECT ip FROM {only})"  # noqa: S608
    cols = "kind, ip, t, who, host, mac, fin, src, dev"
    if exact:
        seen = f"addr_seen AS (SELECT DISTINCT {cols} FROM addr_raw WHERE kind <> 'dhcp')"  # noqa: S608
    else:
        live, closed = "addr_raw WHERE kind <> 'dhcp'", ""
        if kept:  # a closed day's rows are the reduced ones already (O1)
            closed = f" UNION ALL SELECT {cols} FROM {live} AND c"  # noqa: S608
            live += " AND NOT c"
        seen = f"addr_g AS ({REDUCE.format(src=live)}\n),\n"
        seen += f"addr_seen AS ({FIRST_LAST} addr_g{closed})"
    fin = f"""
addr_fin AS (
  SELECT ip, {_hour("t")} AS hr, min(t) AS lo, max(t) AS hi, {_RANK} AS rank
  FROM addr_ev WHERE fin AND who IS NOT NULL
  GROUP BY kind, ip, who, host, mac, src, 2 HAVING min(t) < max(t)
),"""  # noqa: S608  # fixed text
    return _tight(f"""{KEPT_NP if kept else ""}addr_raw AS ({raw}
),
{seen},
addr_ev AS (SELECT * FROM addr_seen WHERE kind <> 'sign'),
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
addr_dr AS (
  SELECT *, last_value(CASE WHEN NOT fin THEN least(nxt, own, t + {_DHCP_CAP}) END IGNORE NULLS)
              OVER r AS run_stop,
            last_value(CASE WHEN NOT fin THEN h END IGNORE NULLS) OVER r AS run_h
  FROM addr_dl
  WINDOW r AS (PARTITION BY ip ORDER BY t, fin ROWS UNBOUNDED PRECEDING)
),
addr_span AS (
  SELECT kind, ip, t AS start, who, host, mac, src, {stop} AS stop,
         {capped} AS capped,
         coalesce(nxp = nxt AND nxt <= cap, false) AS cont, false AS m
  FROM (
    SELECT kind, ip, t, who, host, mac, src, fin, t + {_CAP} AS cap,
           first_value(t) OVER later AS nxt,
           first_value(CASE WHEN NOT fin THEN t END IGNORE NULLS) OVER later AS nxp
    FROM addr_ev WHERE who IS NOT NULL WINDOW later AS {later}
  ) WHERE NOT fin
  UNION ALL
  SELECT kind, ip, t, who, host, NULL, src, {stop}, {capped}, false, true
  FROM (
    SELECT kind, ip, t, who, host, src, fin, t + {_CAP} AS cap,
           first_value(t) OVER later AS nxt
    FROM addr_ev WHERE kind <> 'userid' WINDOW later AS {later}
  ) WHERE NOT fin AND host IS NOT NULL
  UNION ALL
  SELECT 'dhcp', ip, t, NULL, host, mac, src, run_stop,
         coalesce(least(nxt, own) > t + {_DHCP_CAP}, true), false, true
  FROM addr_dr WHERE NOT fin
  UNION ALL
  SELECT 'dhcp', ip, greatest(prv, t - {_DHCP_CAP}), NULL, host, mac, src, t, false, false, true
  FROM addr_dr WHERE fin AND (run_stop IS NULL OR run_stop < t OR (run_stop = t AND run_h <> h))
),
addr_user AS (
  SELECT ip, start AS t, stop, who, kind, capped, src FROM addr_span WHERE NOT m
),{"" if exact else fin}
dev_sign AS (SELECT dev, t, who, src FROM addr_seen WHERE kind = 'sign')""")  # noqa: S608


OBS_SQL = obs_sql()


def address_ctes(
    src: str,
    need: str = "true",
    obs: bool = True,
    kept: bool = False,
    org: str = "$id_org",
    first: str = "first_t",
    last: str = "last_t",
    own: str = "NULL",
    detail: bool = False,
) -> str:
    """CTEs for the machine and the person behind each address of `src`, a CTE with the
    columns `ip`, `t`, and the times of the row's first and last event (`first`, `last`:
    both in the clock hour of `t`; the same column for a row that is one event), for rows
    where `need` holds.

    `addr(ip, hr, rhost, rhost_how, rhost_at, rhost_capped, rhost_src)`: the machine, per
    address and hour (strongest kind, then newest, then by name: the same pick on every
    path). `addr_w(ip, f, l, level, who, how, mat, mcapped, mnames, mcount, mwhy, mdev)`:
    the person, per address and row, by rules V0 to V5. `level` is attributed or possible
    (no row: not matched). Attributed: `who`, `how` (vpn, userid, logon, signin), the
    match's start, and whether its end is assumed. Possible: up to 3 names, how many
    people, and why (handover, partial, several). `mdev`: the machine a sign-in match went
    through. A row with its own person (`own` is not NULL) gets a machine and no `addr_w` row.

    People are compared by the full Identities key (`identity.person_key`, ADR-0018 rows 1
    and 3, D299): the organization domains `org` (a SQL list: the bound `$id_org` or a
    literal), then the alias lists `$id_from` and `$id_to`, which every server path binds
    from one function (`IdentityStore.match_aliases`: the whole map's). They only decide
    whether names found on the caller's own rows are one person, so the whole map gives
    what `page_map` gives on those names (D223); every name a row gives is a name as
    logged. In Search SQL (`org` is `ORG`) the key is `PERSON`, which binds the lists cut
    to the caller's scope when the search runs (D219): the text names no Identities value.

    With `detail` (AI usage Activity's labels, ADR-0048 L2 and L4), `addr_w` also has the
    source of the span that holds `f` (or of the sign-in) and the end of the span that
    holds `l` (`msrc`, `mstop`); every other text leaves them out, so the library's
    built-in search keeps its length.

    `obs=False` when OBS_SQL is already earlier in the same WITH. `src`, `need`, `org`,
    `first`, `last`, and `own` are fixed text from the caller, never user input."""
    head = f"{obs_sql(kept, only='addr_need')},\n" if obs else ""
    # The detail columns at each step, picked as `aw` (the span that holds `f`) and `zc`
    # (the span that holds `l`) are; none without `detail`.
    c = v = cols = one = sign = w = ""
    if detail:
        c = (",\n arg_max(src, (lo, who, src)) FILTER (NOT h AND lo <= f) AS asrc,"
             " arg_max(hi, (lo, who, src)) FILTER (NOT h AND hi > l) AS zs")  # fmt: skip
        v = ", arg_min(asrc, rank) AS asrc, arg_min(zs, rank) AS zs"
        cols, one, sign = ", asrc, zs", ", src, hi", ", a.src, NULL"
        w = ", if(ok, asrc, NULL) AS msrc, if(ok, zs, NULL) AS mstop"
    key = PERSON if org == ORG else person_key("who").replace("$id_org", org)

    def top(col: str) -> str:  # a column of the strongest kind that names a person
        return f"arg_min({col}, rank) FILTER (ns IS NOT NULL)"

    # Hours are joined by equality: addr_x has one row per span and clock hour it touches
    # (`h0`: the hour it starts in), for the hours to resolve. Its filter is written as IN
    # under an OR so the join is always built on the hours to resolve, the small side,
    # whatever the planner takes the number of spans to be (measured: built on the spans
    # it cost six times as much). addr_ht: the machine spans of each hour. addr_t: the
    # people's spans and hulls of each hour, and the breaks. addr_k: each logged name's
    # key, as the key's first name in name order (`nm`).
    # addr_j: what overlaps each row, and how many (`k`). One span or hull (most rows)
    # decides the row by itself. For more, addr_c has per row and kind the people (`ns`), a
    # break, the first run of spans that follow each other (`c0` to `c1`), and of the spans
    # that hold `f` and `l`, the name and start (`aw`, `alo`) and whether the end is
    # assumed (`zc`); addr_v then takes those of the strongest kind that names a person
    # (`s...`), everyone of any kind, and each kind's run.
    # addr_u: the rows addr_v has no person for. addr_m: their machine (V5), from the
    # machine spans and, for their hours only, the machine hulls (O3: the first and last
    # start of a mapping in the hour). addr_s: the sign-ins on those machines that can
    # decide a row in the hour: of each name, the newest before the hour and each one in
    # it. addr_d: those in the 24 hours before `l`.
    hull = "GROUP BY ip, hr, kind, who, host, mac, src HAVING min(start) < max(start)"
    return _tight(f"""addr_need AS (
  SELECT ip, {_hour("t")} AS hr, {first} AS f, {last} AS l, bool_or({own} IS NULL) AS p
  FROM {src} WHERE ip IS NOT NULL AND ({need}) GROUP BY ALL
),
{head}addr_x AS (
  SELECT * FROM (
    SELECT *, {_hour("start")} AS h0,
           unnest(range(h0, make_timestamp(epoch_us(stop)), INTERVAL 1 HOUR)) AS hr
    FROM addr_span WHERE NOT m OR host IS NOT NULL
  ) WHERE ip IS NULL OR (ip, hr) IN (SELECT (ip, hr) FROM addr_need)
),
addr_ht AS (
  SELECT ip, hr, start AS t, stop, host, kind, capped, src, {_HOST_RANK} AS rank, false AS hull
  FROM addr_x WHERE m
),
addr AS (
  SELECT ip, hr, m.host AS rhost, m.kind AS rhost_how, m.t AS rhost_at,
         m.capped AS rhost_capped, m.src AS rhost_src
  FROM (
    SELECT ip, hr, arg_min(h, (h.rank, -epoch(h.t), h.host, h.src)) AS m
    FROM addr_ht h GROUP BY ALL
  )
),
addr_k AS (
  SELECT who, min(who) OVER (PARTITION BY k) AS nm
  FROM (SELECT who, {key} AS k
        FROM (SELECT who FROM addr_user UNION SELECT who FROM dev_sign))
),
addr_t AS (
  SELECT c.*, nm
  FROM (
    SELECT ip, hr, start AS lo, stop AS hi, who, src, {_RANK} AS rank, capped, cont, false AS h
    FROM addr_x WHERE NOT m
    UNION ALL
    SELECT ip, hr, min(start), max(start), who, any_value(src), {_RANK}, false, false, true
    FROM addr_x WHERE NOT m AND hr = h0 {hull}
    UNION ALL
    SELECT ip, hr, lo, hi, NULL, NULL, rank, false, false, true FROM addr_fin
  ) c LEFT JOIN addr_k USING (who)
),
addr_j AS (
  SELECT n.ip, f, l, lo, hi, who, c.src, rank, capped, cont, h, nm,
         count(*) OVER (PARTITION BY n.ip, f, l) AS k
  FROM addr_need n JOIN addr_t c ON c.ip = n.ip AND c.hr = n.hr AND lo <= l AND hi > f
  WHERE p
),
addr_c AS (
  SELECT ip, f, l, rank, list(DISTINCT nm) FILTER (who IS NOT NULL) AS ns,
         bool_or(who IS NULL) AS brk, min(lo) FILTER (NOT h) AS c0,
         coalesce(min(hi) FILTER (NOT h AND NOT cont), max(hi) FILTER (NOT h)) AS c1,
         arg_max(who, (lo, who)) FILTER (NOT h AND lo <= f) AS aw,
         max(lo) FILTER (NOT h AND lo <= f) AS alo,
         arg_max(capped, (lo, who, src)) FILTER (NOT h AND hi > l) AS zc{c}
  FROM addr_j WHERE k > 1 GROUP BY ALL
),
addr_v AS (
  SELECT ip, f, l, coalesce(
      (len(sn) = 1 AND NOT sb AND s0 <= f AND s1 > l)
      OR (len(every) = 1 AND NOT brk AND len(list_filter(runs, x -> x.a <= f AND x.b > f)) > 0
          AND len(list_filter(runs, x -> x.b <= l AND len(list_filter(
                runs, y -> y.a <= x.b AND y.b > x.b)) = 0)) = 0), false) AS ok,
    aw, ar, alo, zc, CASE WHEN len(sn) > 1 THEN list_sort(sn) ELSE every END AS ns{cols}
  FROM (
    SELECT ip, f, l, {top("ns")} AS sn, {top("brk")} AS sb, {top("c0")} AS s0,
           {top("c1")} AS s1,
           list_sort(list_distinct(flatten(list(ns) FILTER (ns IS NOT NULL)))) AS every,
           bool_or(brk) AS brk, list({{'a': c0, 'b': c1}}) FILTER (c0 IS NOT NULL) AS runs,
           arg_min(aw, rank) AS aw, arg_min(alo, rank) AS alo, arg_min(zc, rank) AS zc,
           min(rank) FILTER (aw IS NOT NULL) AS ar{v}
    FROM addr_c GROUP BY ALL HAVING sn IS NOT NULL
  )
  UNION ALL
  SELECT ip, f, l, NOT h AND lo <= f AND hi > l, who, rank, lo, capped, [nm]{one}
  FROM addr_j WHERE k = 1 AND who IS NOT NULL
),
addr_u AS (SELECT * FROM addr_need ANTI JOIN addr_v USING (ip, f, l) WHERE p),
addr_m AS (
  SELECT ip, hr, f, l, arg_min(c, rank).dev AS dev
  FROM (
    SELECT n.ip, n.hr, f, l, rank, min(host) AS dev, count(DISTINCT lower(host)) AS machines,
           bool_or(NOT hull AND h.t <= f AND h.stop > f)
           AND bool_or(NOT hull AND h.t <= l AND h.stop > l) AS held
    FROM addr_u n JOIN (
      SELECT * FROM addr_ht
      UNION ALL
      SELECT ip, hr, min(start), max(start), host, kind, false, any_value(src), {_HOST_RANK}, true
      FROM addr_x SEMI JOIN addr_u USING (ip, hr) WHERE m AND hr = h0 {hull}
    ) h ON h.ip = n.ip AND h.hr = n.hr AND h.t <= l AND h.stop > f
    GROUP BY ALL
  ) c GROUP BY ALL HAVING arg_min(machines, rank) = 1 AND arg_min(held, rank)
),
addr_s AS (
  SELECT m.ip, m.hr, m.dev, who, max(s.t) AS t, max_by(s.src, s.t) AS src
  FROM (SELECT DISTINCT ip, hr, dev FROM addr_m) m
  JOIN (SELECT *, make_timestamp(epoch_us(t)) AS u FROM dev_sign) s
    ON s.dev = lower(m.dev) AND u < m.hr + INTERVAL 1 HOUR
   AND u > m.hr - INTERVAL {SIGNIN_HOURS} HOUR
  GROUP BY m.ip, m.hr, m.dev, who, greatest(u, m.hr)
),
addr_d AS (
  SELECT n.ip, f, l, n.dev, list_sort(list(DISTINCT nm)) AS ns,
         max_by(s, (s.t, s.who)) FILTER (s.t <= f) AS a
  FROM addr_m n JOIN addr_s s ON s.ip = n.ip AND s.hr = n.hr AND s.dev = n.dev
   AND s.t <= l AND s.t > l - INTERVAL {SIGNIN_HOURS} HOUR
  JOIN addr_k USING (who)
  GROUP BY ALL
),
addr_w AS (
  SELECT ip, f, l, if(ok, 'attributed', 'possible') AS level, if(ok, w, NULL) AS who,
         if(ok, how, NULL) AS how, if(ok, mat, NULL) AS mat, if(ok, mc, NULL) AS mcapped,
         if(ok, NULL, ns[:3]) AS mnames, if(ok, NULL, len(ns)) AS mcount,
         if(ok, NULL, why) AS mwhy, dev AS mdev{w}
  FROM (
    SELECT ip, f, l, ok, aw AS w, {_KINDS}[ar + 1] AS how, alo AS mat, zc AS mc, ns,
           if(len(ns) > 1, 'handover', 'partial') AS why, NULL AS dev{cols}
    FROM addr_v
    UNION ALL
    SELECT ip, f, l, len(ns) = 1 AND a IS NOT NULL, a.who, 'signin', a.t, false, ns,
           if(len(ns) > 1, 'several', 'partial'), dev{sign}
    FROM addr_d
  )
)""")  # noqa: S608  # fixed text from callers in this package


def join_addr(alias: str, first: str = "first_t", last: str = "last_t") -> str:
    """The joins that add the machine (`addr.rhost`, by hour) and the person (`addr_w`, by
    row: its `who` is set only at level attributed) to rows of `alias`."""
    return (
        f"LEFT JOIN addr ON {alias}.ip = addr.ip AND {_hour(alias + '.t')} = addr.hr"
        f" LEFT JOIN addr_w ON {alias}.ip = addr_w.ip AND {alias}.{first} = addr_w.f"
        f" AND {alias}.{last} = addr_w.l"
    )


EXACT_SQL = obs_sql(exact=True)
# The spans that held `$ip` at any moment from `$since` to `$at`; the point lookup passes
# `$since` = `$at` (`spans`).
LOOKUP_SQL = f"""WITH {EXACT_SQL}
SELECT kind, start, stop, capped, who, host, mac, src FROM addr_span
WHERE ip = $ip AND start <= $at AND stop > least($since, $at - INTERVAL 1 SECOND)
  AND (NOT m OR who IS NULL)
ORDER BY start DESC
LIMIT 20"""  # noqa: S608  # fixed text; the address and time are parameters

SIGNIN_SQL = f"""WITH {EXACT_SQL}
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


def spans(
    engine: QueryEngine, scope: QueryScope, ip: str, at: datetime, since: datetime | None = None
) -> list[Span]:
    """The spans that held `ip` at `at`, or at any moment from `since` to `at` (an AI usage
    row's hour, its first event to its last: the spans its match read, `address_ctes`,
    ADR-0048 B8), newest first, and for a machine one of them names, the sign-ins on it
    that can name its person (D107 C1, C2)."""
    try:
        clean = str(ipaddress.ip_address(ip.strip()))
    except ValueError as exc:
        raise ParamInvalidError("Give an IP address") from exc
    at = at.astimezone(UTC)
    since = (since or at).astimezone(UTC)
    if not timedelta(0) <= at - since <= timedelta(hours=1):
        raise ParamInvalidError("Give a start in the hour before the time")
    # Lines up to 24 h after `at` too: an end line there can be what held it (D278).
    window = QueryScope(scope.sources, since - LOOK_BACK, at + LOOK_BACK)
    out: list[Span] = []
    hosts: list[str] = []
    for kind, start, stop, capped, who, host, mac, src in engine.run(
        LOOKUP_SQL, window, {"ip": clean, "at": at, "since": since}, timeout_s=20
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
