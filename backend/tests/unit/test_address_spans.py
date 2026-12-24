"""Who had an address as spans (ADR-0029 / D107): ends, labelled caps, precedence, DHCP
as machines only, and the chain from a machine to its person through a sign-in. A person
is named only when one person held the address for the whole row (ADR-0048 C1, C2, T5)."""

import json
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pytest

from app.ai.addresses import (
    DHCP_ENDED,
    DHCP_HOST,
    DHCP_IP,
    DHCP_MAC,
    LOOKUP_SQL,
    OBS_SQL,
    address_ctes,
    join_addr,
    obs_sql,
)
from app.ai.identity import IdentityMap
from app.ai.rollup import IDENT_SQL
from app.engine import persons
from app.engine.guard import guard_sql
from app.search.library import LIBRARY_DIR, load_dir

T0 = datetime(2026, 10, 9, 8, 0, tzinfo=UTC)
TABLES = frozenset({"events", "ai_ident"})
COLS = (
    "template_id VARCHAR, class_uid INTEGER, status_id INTEGER, activity_id INTEGER,"
    " src_endpoint_ip VARCHAR, src_endpoint_hostname VARCHAR, device_hostname VARCHAR,"
    " actor_user_name VARCHAR, message VARCHAR, unmapped VARCHAR, source_id VARCHAR,"
    " time TIMESTAMPTZ, time_observed TIMESTAMPTZ"
)


def ev(minutes: float, template: str, **f: Any) -> dict[str, Any]:
    t = T0 + timedelta(minutes=minutes)
    return {
        "template_id": template,
        "class_uid": f.get("class_uid", 3002),
        "status_id": f.get("status_id", 1),
        "activity_id": f.get("activity_id", 1),
        "src_endpoint_ip": f.get("ip"),
        "src_endpoint_hostname": f.get("host"),
        "device_hostname": f.get("device"),
        "actor_user_name": f.get("user"),
        "message": f.get("message"),
        "unmapped": json.dumps(f.get("unmapped", {})),
        "source_id": f.get("source", template),
        "time": t,
        "time_observed": t,
    }


def vpn(m: float, ip: str, user: str, laptop: str, logout: bool = False) -> dict[str, Any]:
    return ev(
        m, "paloalto_globalprotect", user=user, host=laptop, activity_id=2 if logout else 1,
        unmapped={"private_ip": ip},
    )  # fmt: skip


def dhcp(
    m: float, ip: str, host: str, ended: bool = False, mac: str = "00:00:5e:00:53:0a"
) -> dict[str, Any]:
    word = "ended" if ended else "started"
    return ev(
        m, "paloalto_system", class_uid=0, unmapped={"subtype": "dhcp"},
        message=f"DHCP lease {word} ip {ip} --> mac {mac} - hostname {host}, "
        "interface ethernet1/2",
    )  # fmt: skip


def signin(m: float, user: str, device: str, ok: bool = True) -> dict[str, Any]:
    return ev(
        m, "m365_signin", user=user, device=device, ip="203.0.113.10", status_id=1 if ok else 2
    )


def _table(events: list[dict[str, Any]]) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(persons.macro_sql())  # as every query connection has it
    con.execute(f"CREATE TABLE events ({COLS})")
    if events:
        marks = ", ".join("?" * len(events[0]))
        con.executemany(f"INSERT INTO events VALUES ({marks})", [list(e.values()) for e in events])
    return con


KEYS = (
    "who", "host", "who_how", "who_capped", "host_how", "host_capped", "dev",
    "level", "names", "count", "why", "at",
)  # fmt: skip
VERDICT_SQL = f"""need AS (
  SELECT $ip::VARCHAR AS ip, $f::TIMESTAMPTZ AS t, $f::TIMESTAMPTZ AS first_t,
         $l::TIMESTAMPTZ AS last_t
),
{{ctes}}
SELECT addr_w.who, rhost, how, coalesce(mcapped, false), rhost_how, rhost_capped, mdev,
       coalesce(level, 'none'), mnames, mcount, mwhy, mat
FROM need {join_addr("need")}"""


def bound(aliases: dict[str, str] | None = None) -> dict[str, list[str]]:
    """The alias lists the server binds for the same-person test, as every reader binds
    them (`IdentityMap.alias_values`): the caller's map, here `aliases` (key to person)."""
    return IdentityMap(aliases=dict(aliases or {})).alias_values()


def verdict(
    con: duckdb.DuckDBPyConnection,
    obs: str | None,
    ip: str,
    first: float,
    last: float,
    org: str,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The person and machine behind `ip` for a row whose first and last events are at
    these minutes, read through the observations `obs` (None: the lookup's own, which reads
    only the addresses it must resolve), as the engine runs it: the text the guard writes."""
    times = {"f": T0 + timedelta(minutes=first), "l": T0 + timedelta(minutes=last)}
    ctes = address_ctes("need", obs=obs is None, org=org)
    sql = guard_sql(f"WITH {obs + ',' if obs else ''}\n" + VERDICT_SQL.format(ctes=ctes), TABLES)
    row = con.execute(sql, {"ip": ip, **times, **bound(aliases)}).fetchone()
    assert row is not None
    return dict(zip(KEYS, row, strict=True))


def resolve(
    events: list[dict[str, Any]],
    ip: str,
    minutes: float,
    org: str = "['']",
    last: float | None = None,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A row on `ip` from `minutes` to `last` (one event when `last` is not given)."""
    last = minutes if last is None else last
    return verdict(_table(events), OBS_SQL, ip, minutes, last, org, aliases)


def test_a_vpn_session_ends_at_logout_and_the_next_holder_takes_over() -> None:
    evs = [
        vpn(0, "10.30.0.5", "alice", "LAPTOP-A"),
        vpn(120, "10.30.0.5", "alice", "LAPTOP-A", logout=True),
        vpn(300, "10.30.0.5", "bob", "LAPTOP-B"),
    ]
    assert resolve(evs, "10.30.0.5", 60)["who"] == "alice"
    # After her logout, and before bob: nobody (the old rule kept alice for 12 hours).
    assert resolve(evs, "10.30.0.5", 190)["who"] is None
    after = resolve(evs, "10.30.0.5", 330)
    assert (after["who"], after["who_how"], after["who_capped"]) == ("bob", "vpn", True)


def test_a_session_with_no_end_is_capped_and_says_so() -> None:
    evs = [vpn(0, "10.30.0.7", "carol", "LAPTOP-C")]
    inside = resolve(evs, "10.30.0.7", 23 * 60)
    assert (inside["who"], inside["who_capped"]) == ("carol", True)  # assumed, labelled
    assert resolve(evs, "10.30.0.7", 25 * 60)["who"] is None  # past the 24 h cap


def test_dhcp_names_a_machine_never_a_person() -> None:
    evs = [dhcp(0, "10.20.1.5", "WS-0042")]
    r = resolve(evs, "10.20.1.5", 30)
    assert (r["who"], r["host"], r["host_how"]) == (None, "WS-0042", "dhcp")


def test_a_sign_in_on_the_dhcp_machine_names_its_person_in_two_steps() -> None:
    evs = [dhcp(0, "10.20.1.5", "WS-0042"), signin(10, "alice@example.com", "WS-0042")]
    r = resolve(evs, "10.20.1.5", 30)
    assert (r["who"], r["who_how"], r["host"], r["dev"]) == (
        "alice@example.com", "signin", "WS-0042", "WS-0042",
    )  # fmt: skip


def test_two_people_on_one_machine_name_nobody() -> None:
    evs = [
        dhcp(0, "10.20.1.5", "WS-0042"),
        signin(5, "alice@example.com", "WS-0042"),
        signin(20, "bob@example.com", "WS-0042"),
    ]
    r = resolve(evs, "10.20.1.5", 30)
    assert (r["who"], r["level"], r["why"]) == (None, "possible", "several")
    assert (r["names"], r["count"]) == (["alice@example.com", "bob@example.com"], 2)


def test_one_person_under_two_forms_of_a_name_is_named_by_identities_key() -> None:
    """ "alice" and "Alice@Example.com" are one key once example.com is an
    organization domain (D107 C2, D219); the name shown is the newest seen, as before.
    Without the domain they are two people, and nobody is named."""
    evs = [
        dhcp(0, "10.20.1.5", "WS-0042"),
        signin(5, "alice", "WS-0042"),
        signin(20, "Alice@Example.com", "WS-0042"),
    ]
    two = resolve(evs, "10.20.1.5", 30)
    assert (two["who"], two["level"], two["count"]) == (None, "possible", 2)
    r = resolve(evs, "10.20.1.5", 30, "['example.com']")
    assert (r["who"], r["who_how"]) == ("Alice@Example.com", "signin")


def test_a_failed_sign_in_or_a_sign_in_address_names_nobody() -> None:
    evs = [dhcp(0, "10.20.1.5", "WS-0042"), signin(10, "mallory@example.com", "WS-0042", ok=False)]
    assert resolve(evs, "10.20.1.5", 30)["who"] is None
    # The sign-in's own address is the office's public egress: never resolved to a person.
    assert resolve([signin(10, "alice@example.com", "WS-0042")], "203.0.113.10", 30)["who"] is None


@pytest.mark.parametrize(
    ("events", "who", "how"),
    [
        # VPN wins over a logon at the same time; a logon wins over nothing.
        (
            [vpn(0, "10.30.0.9", "dana", "LAPTOP-D"),
             ev(5, "windows_nxlog_json", ip="10.30.0.9", user="svc_backup", host="SRV1")],
            "dana", "vpn",
        ),
        ([ev(5, "windows_nxlog_json", ip="10.30.0.9", user="erin", host="WS-7")], "erin", "logon"),
    ],
)  # fmt: skip
def test_precedence(events: list[dict[str, Any]], who: str, how: str) -> None:
    r = resolve(events, "10.30.0.9", 30)
    assert (r["who"], r["who_how"]) == (who, how)


# Owner, 2026-11-17 (D278): the built-in reads "lease ended" lines with the rules of the
# library's who_had_ip. Machines on 10.20.1.6: A (MAC ...a1) and B (MAC ...b1).
A_MAC, B_MAC = "00:00:5e:00:53:a1", "00:00:5e:00:53:b1"


def test_a_lease_that_started_before_the_window_resolves_from_its_end_line() -> None:
    evs = [dhcp(300, "10.20.1.6", "HOST-A", ended=True, mac=A_MAC)]
    r = resolve(evs, "10.20.1.6", 120)
    assert (r["host"], r["host_how"], r["host_capped"]) == ("HOST-A", "dhcp", False)
    assert resolve(evs, "10.20.1.6", 360)["host"] is None  # after its end line


def test_a_lease_ends_at_its_end_line() -> None:
    evs = [dhcp(0, "10.20.1.6", "HOST-A", mac=A_MAC), dhcp(60, "10.20.1.6", "HOST-A", True, A_MAC)]
    assert resolve(evs, "10.20.1.6", 30)["host"] == "HOST-A"
    assert resolve(evs, "10.20.1.6", 150)["host"] is None  # was HOST-A for 24 hours


def test_a_late_end_line_neither_extends_its_lease_nor_ends_the_next() -> None:
    evs = [
        dhcp(0, "10.20.1.6", "HOST-A", mac=A_MAC),
        dhcp(60, "10.20.1.6", "HOST-B", mac=B_MAC),
        dhcp(130, "10.20.1.6", "HOST-A", ended=True, mac=A_MAC),
    ]
    assert resolve(evs, "10.20.1.6", 30)["host"] == "HOST-A"
    late = resolve(evs, "10.20.1.6", 200)  # A's lease ended at B's start
    assert (late["host"], late["host_capped"]) == ("HOST-B", True)


def test_an_empty_hostname_names_no_machine() -> None:
    assert resolve([dhcp(0, "10.20.1.6", "", mac=A_MAC)], "10.20.1.6", 30)["host"] is None


def test_the_library_lookup_reads_dhcp_lines_with_the_same_expressions() -> None:
    """One source for what a DHCP line says: who_had_ip embeds these verbatim."""
    (q,) = [q for p in load_dir(LIBRARY_DIR) for q in p.queries if q.id == "who_had_ip"]
    sql = " ".join(q.sql.split())
    for frag in (DHCP_IP, DHCP_HOST, DHCP_MAC, DHCP_ENDED):
        assert " ".join(frag.split()) in sql


def lookup(events: list[dict[str, Any]], ip: str, minutes: float) -> list[str]:
    """The machines the point lookup (`spans()`) names: it reads the lines 24 h each side."""
    at = T0 + timedelta(minutes=minutes)
    near = [e for e in events if abs(e["time"] - at) <= timedelta(hours=24)]
    rows = _table(near).execute(LOOKUP_SQL, {"ip": ip, "at": at, "since": at}).fetchall()
    return [r[5] for r in rows if r[0] == "dhcp"]


def test_an_hour_resolves_the_same_whatever_the_range_or_the_lookup() -> None:
    """A 28-hour lease: 2 hours before its end line, it is HOST-A when the range holds its
    start line, when the range starts after it, and in the point lookup."""
    start = dhcp(0, "10.20.1.6", "HOST-A", mac=A_MAC)
    end = dhcp(28 * 60, "10.20.1.6", "HOST-A", ended=True, mac=A_MAC)
    assert resolve([start, end], "10.20.1.6", 26 * 60)["host"] == "HOST-A"
    assert resolve([end], "10.20.1.6", 26 * 60)["host"] == "HOST-A"
    assert lookup([start, end], "10.20.1.6", 26 * 60) == ["HOST-A"]


def test_a_start_and_end_in_the_same_second_hold_it_for_no_time() -> None:
    evs = [dhcp(0, "10.20.1.6", "HOST-A", mac=A_MAC), dhcp(0, "10.20.1.6", "HOST-A", True, A_MAC)]
    assert resolve(evs, "10.20.1.6", 300)["host"] is None  # was HOST-A for 24 hours


def test_a_lease_seen_only_by_its_end_line_reaches_back_to_the_previous_line() -> None:
    evs = [
        dhcp(120, "10.20.1.6", "HOST-B", ended=True, mac=B_MAC),
        dhcp(300, "10.20.1.6", "HOST-A", ended=True, mac=A_MAC),
    ]
    assert resolve(evs, "10.20.1.6", 30)["host"] == "HOST-B"  # not HOST-A: B's end came first
    assert resolve(evs, "10.20.1.6", 200)["host"] == "HOST-A"


def test_a_lease_seen_only_by_its_end_line_reaches_back_at_most_24_hours() -> None:
    evs = [dhcp(30 * 60, "10.20.1.6", "HOST-A", ended=True, mac=A_MAC)]
    assert resolve(evs, "10.20.1.6", 5 * 60)["host"] is None  # 25 hours before
    assert resolve(evs, "10.20.1.6", 7 * 60)["host"] == "HOST-A"  # 23 hours before


def test_observations_kept_before_the_account_rule_read_as_live_ones() -> None:
    """A closed day's observations are kept as its build's rule left them. Kept with every
    name (before D292), a service account's sign-in on a machine and its logon on an
    address read as the live rows do: they name no one, so the one person who signed in
    on the machine is still named, by her own sign-in (its time is the match's), and the
    logon neither names the account nor ends the person's hold on the address (owner,
    2026-12-05): a row after it is still hers."""
    from app.ai import addresses

    evs = [
        dhcp(0, "10.20.1.5", "WS-0042"),
        signin(10, "alice@example.com", "WS-0042"),
        signin(12, "svc_sync@example.com", "WS-0042"),
        ev(0, "windows_nxlog_json", ip="10.20.1.9", user="erin"),
        ev(30, "windows_nxlog_json", ip="10.20.1.9", user="svc_backup"),
    ]
    days = sorted({e["source_id"] + "|d" for e in evs})

    def read(con: duckdb.DuckDBPyConnection, kept: bool) -> list[Any]:
        obs = addresses.obs_sql(kept=kept).replace("$covered", str(days))
        got = [verdict(con, obs, ip, 40, 40, "['']") for ip in ("10.20.1.5", "10.20.1.9")]
        return [
            (r["who"], r["who_how"], r["at"], r["who_capped"], r["host"], r["dev"]) for r in got
        ]

    live = read(_table(evs), kept=False)
    assert live[0][:3] == ("alice@example.com", "signin", T0 + timedelta(minutes=10))
    assert live[1][:3] == ("erin", "logon", T0)  # held through the account's logon
    con = _table(evs)
    old = addresses.IDENT_RAW.replace(addresses._WHO, addresses._ACTOR)
    con.execute(f"CREATE TABLE ai_ident AS SELECT *, 'd' AS day FROM ({old})")
    con.execute("DELETE FROM events")
    assert read(con, kept=True) == live


# --- ADR-0048 C1, C2, T5: a person is named only when one person held the address for the
# whole row. Times are clock times on the test day (T0 is 08:00); a row lies within one
# clock hour, as the use rows do.


def at(clock: str) -> float:
    """Minutes after T0 of a clock time such as "09:10" or "09:10:30"."""
    h, m, *sec = (int(x) for x in clock.split(":"))
    return (h - 8) * 60 + m + (sec[0] / 60 if sec else 0)


IP = "10.20.1.5"


def logon(clock: str, user: str, source: str = "windows_nxlog_json") -> dict[str, Any]:
    return ev(at(clock), "windows_nxlog_json", ip=IP, user=user, source=source)


def userid(clock: str, user: str, logout: bool = False) -> dict[str, Any]:
    return ev(at(clock), "paloalto_userid", ip=IP, user=user, activity_id=2 if logout else 1)


def tunnel(clock: str, user: str, logout: bool = False) -> dict[str, Any]:
    return vpn(at(clock), IP, user, "LAPTOP-A", logout)


def lease(clock: str, host: str = "WS-0042", mac: str = A_MAC) -> dict[str, Any]:
    return dhcp(at(clock), IP, host, mac=mac)


def sign(clock: str, user: str, device: str = "WS-0042") -> dict[str, Any]:
    return signin(at(clock), user, device)


HANDOVER = [logon("09:00", "alice"), logon("09:30", "bob")]
LOGGED_OUT = [tunnel("09:00", "alice"), tunnel("09:20", "alice", logout=True)]
TWO_FORMS = [logon("09:00", "EXAMPLE\\alice"), logon("09:30", "alice@example.com")]
BACK_AND_FORTH = [
    logon("09:00", "alice"), logon("09:10", "bob"), logon("09:20", "alice"),
    logon("09:30", "bob"), logon("09:40", "alice"),
]  # fmt: skip
SAME_SECOND = [logon("09:00", "alice"), logon("09:00", "bob")]
ORG = "['example.com']"
ALICE, BOB = "alice@example.com", "bob@example.com"
# An address that goes to WS-0077 at 09:05 and is back on WS-0042 at 09:10.
MOVED_LEASES = [
    sign("08:00", BOB), sign("08:00", ALICE, "WS-0077"), lease("09:00"),
    lease("09:05", "WS-0077", B_MAC), lease("09:10"), lease("09:30"),
]  # fmt: skip
# (name, events, first, last, organization domains, expected). Expected keys are those of
# `verdict`; `who` is None unless the level is attributed.
ROWS: list[tuple[str, list[dict[str, Any]], str, str, str, dict[str, Any]]] = [
    ("before the handover", HANDOVER, "09:10", "09:20", "['']",
     {"level": "attributed", "who": "alice", "who_how": "logon", "at": "09:00"}),
    ("after the handover", HANDOVER, "09:40", "09:50", "['']",
     {"level": "attributed", "who": "bob", "who_how": "logon", "at": "09:30"}),
    ("across the handover: both, never the later one", HANDOVER, "09:10", "09:50", "['']",
     {"level": "possible", "who": None, "names": ["alice", "bob"], "count": 2,
      "why": "handover"}),
    ("the row starts before the first login", [logon("09:05", "alice")], "09:00", "09:10", "['']",
     {"level": "possible", "who": None, "names": ["alice"], "count": 1, "why": "partial"}),
    ("the row ends after the logout", LOGGED_OUT, "09:10", "09:50", "['']",
     {"level": "possible", "who": None, "names": ["alice"], "count": 1, "why": "partial"}),
    ("a row after the logout", LOGGED_OUT, "09:30", "09:50", "['']",
     {"level": "none", "who": None, "names": None}),
    ("logged out and in again inside the row: not held for all of it",
     [*LOGGED_OUT, tunnel("09:40", "alice")], "09:10", "09:50", "['']",
     {"level": "possible", "who": None, "names": ["alice"], "count": 1, "why": "partial"}),
    ("one person logging on twice is one hold",
     [logon("09:00", "alice"), logon("09:30", "alice")], "09:10", "09:50", "['']",
     {"level": "attributed", "who": "alice", "who_how": "logon", "at": "09:00"}),
    ("two forms of one name with the organization domain", TWO_FORMS, "09:10", "09:50", ORG,
     {"level": "attributed", "who": "EXAMPLE\\alice", "who_how": "logon"}),
    ("two forms of one name without it are two people", TWO_FORMS, "09:10", "09:50", "['']",
     {"level": "possible", "who": None, "count": 2, "why": "handover"}),
    ("a weaker kind that disagrees does not demote the stronger",
     [tunnel("09:00", "alice"), userid("09:30", "bob")], "09:10", "09:50", "['']",
     {"level": "attributed", "who": "alice", "who_how": "vpn", "at": "09:00"}),
    ("the stronger kind ends and another person holds the rest",
     [*LOGGED_OUT, userid("09:15", "bob")], "09:10", "09:50", "['']",
     {"level": "possible", "who": None, "names": ["alice", "bob"], "count": 2,
      "why": "handover"}),
    ("the stronger kind ends and the same person holds the rest by a weaker one",
     [*LOGGED_OUT, userid("09:15", "EXAMPLE\\alice")], "09:10", "09:50", ORG,
     {"level": "attributed", "who": "alice", "who_how": "vpn", "at": "09:00"}),
    ("the same person by a weaker kind, with a gap between the two holds",
     [*LOGGED_OUT, userid("09:25", "EXAMPLE\\alice")], "09:10", "09:50", ORG,
     {"level": "possible", "who": None, "count": 1, "why": "partial"}),
    ("two people back and forth at one kind", BACK_AND_FORTH, "09:22", "09:28", "['']",
     {"level": "possible", "who": None, "names": ["alice", "bob"], "count": 2,
      "why": "handover"}),
    ("two logins in the same second", SAME_SECOND, "09:10", "09:20", "['']",
     {"level": "possible", "who": None, "names": ["alice", "bob"], "count": 2}),
    ("two logins in the same second, the other way round", SAME_SECOND[::-1], "09:10", "09:20",
     "['']", {"level": "possible", "who": None, "names": ["alice", "bob"], "count": 2}),
    ("no logout seen: assumed, and said so", [tunnel("09:00", "alice")], "20:00", "20:10", "['']",
     {"level": "attributed", "who": "alice", "who_how": "vpn", "who_capped": True}),
    ("the cap ends the hold inside the row",
     [tunnel("09:05", "alice")], "33:00", "33:10", "['']",
     {"level": "possible", "who": None, "names": ["alice"], "why": "partial"}),
    ("four people: three names and the count",
     [logon("09:00", "dave"), logon("09:10", "carol"), logon("09:20", "bob"),
      logon("09:30", "alice")], "09:05", "09:50", "['']",
     {"level": "possible", "who": None, "names": ["alice", "bob", "carol"], "count": 4}),
    ("a sign-in on the machine before the row",
     [lease("07:00"), sign("08:00", ALICE)], "09:10", "09:20", "['']",
     {"level": "attributed", "who": ALICE, "who_how": "signin", "at": "08:00",
      "dev": "WS-0042", "host": "WS-0042"}),
    ("several sign-ins of one person: the hour's first is the one a closed day keeps",
     [lease("07:00"), *(sign(t, ALICE) for t in ("09:02", "09:05", "09:08", "09:30"))],
     "09:10", "09:20", "['']",
     {"level": "attributed", "who": ALICE, "who_how": "signin", "at": "09:02"}),
    ("a sign-in on the machine only inside the row",
     [lease("07:00"), sign("09:15", ALICE)], "09:10", "09:20", "['']",
     {"level": "possible", "who": None, "names": [ALICE], "count": 1, "why": "partial"}),
    ("two people signed in on the machine",
     [lease("07:00"), sign("08:00", ALICE), sign("08:30", BOB)], "09:10", "09:20", "['']",
     {"level": "possible", "who": None, "names": [ALICE, BOB], "count": 2, "why": "several"}),
    ("the machine's lease changes inside the row",
     [lease("07:00"), sign("08:00", ALICE), lease("09:15", "WS-0077", B_MAC)], "09:10", "09:20",
     "['']", {"level": "none", "who": None}),
    ("the same machine's lease is seen again later in the hour",
     [lease("07:00"), sign("08:00", ALICE), lease("09:40")], "09:10", "09:20", "['']",
     {"level": "attributed", "who": ALICE, "who_how": "signin", "dev": "WS-0042"}),
    ("the same machine's lease is seen again inside the row",
     [lease("07:00"), sign("08:00", ALICE), lease("09:15")], "09:10", "09:20", "['']",
     {"level": "attributed", "who": ALICE, "who_how": "signin", "dev": "WS-0042"}),
    ("a lease renewed every half hour",
     [lease("07:00"), sign("08:00", ALICE), lease("09:00"), lease("09:30"), lease("10:00")],
     "09:10", "09:50", "['']", {"level": "attributed", "who": ALICE, "who_how": "signin"}),
    ("the machine account logs on again later in the hour",
     [logon("07:00", "WS-0042$"), sign("08:00", ALICE), logon("09:40", "WS-0042$")],
     "09:10", "09:20", "['']",
     {"level": "attributed", "who": ALICE, "who_how": "signin", "dev": "WS-0042"}),
    ("a span names the person before any sign-in on the machine is read",
     [lease("07:00"), sign("08:00", BOB), logon("09:00", "alice")], "09:10", "09:20", "['']",
     {"level": "attributed", "who": "alice", "who_how": "logon"}),
    # Owner, 2026-12-05: an account that is no person neither starts nor ends a hold.
    ("the machine account logs on between the person's logon and the row",
     [logon("08:02", "alice"), logon("09:07", "WS-0042$"), logon("09:40", "alice")],
     "09:11", "09:14", "['']",
     {"level": "attributed", "who": "alice", "who_how": "logon", "at": "08:02"}),
    ("the machine account logs on many times an hour, inside the row too",
     [logon("08:02", "alice"),
      *(logon(t, "WS-0042$") for t in ("09:00", "09:07", "09:20", "09:33", "09:50"))],
     "09:10", "09:50", "['']",
     {"level": "attributed", "who": "alice", "who_how": "logon", "at": "08:02"}),
    ("a service account logs on after the person",
     [logon("09:00", "alice"), logon("09:15", "svc_backup")], "09:30", "09:40", "['']",
     {"level": "attributed", "who": "alice", "who_how": "logon", "at": "09:00"}),
    ("a machine account between two people is no third person",
     [logon("09:00", "alice"), logon("09:15", "WS-0042$"), logon("09:30", "bob")],
     "09:10", "09:20", "['']", {"level": "attributed", "who": "alice", "at": "09:00"}),
    ("only a machine account: a machine and no person",
     [logon("09:00", "WS-0042$")], "09:10", "09:20", "['']",
     {"level": "none", "who": None, "host": "WS-0042"}),
    ("a logout still ends the hold, whatever the machine account does",
     [userid("09:00", "alice"), logon("09:10", "WS-0042$"), userid("09:20", "alice", logout=True),
      logon("09:25", "WS-0042$")], "09:30", "09:40", "['']", {"level": "none", "who": None}),
    ("a logout inside the row, with the machine account around it",
     [userid("09:00", "alice"), logon("09:10", "WS-0042$"), userid("09:20", "alice", logout=True),
      logon("09:25", "WS-0042$")], "09:15", "09:40", "['']",
     {"level": "possible", "who": None, "names": ["alice"], "count": 1, "why": "partial"}),
    # D296, A1: a logout counts only when it is a person's. The account's own logout
    # neither ends the person's hold nor, seen twice in an hour, breaks it.
    ("a machine account's logout does not end the person's hold",
     [userid("09:00", "EXAMPLE\\alice"), userid("09:05", "EXAMPLE\\ws-0042$"),
      userid("09:20", "EXAMPLE\\ws-0042$", logout=True)], "09:10", "09:30", "['']",
     {"level": "attributed", "who": "EXAMPLE\\alice", "who_how": "userid", "at": "09:00"}),
    ("a service account's logout does not end the person's hold",
     [userid("09:00", "alice"), userid("09:05", "svc_backup"),
      userid("09:20", "svc_backup", logout=True)], "09:10", "09:30", "['']",
     {"level": "attributed", "who": "alice", "who_how": "userid", "at": "09:00"}),
    ("a machine account's logouts at both ends of the hour are no break",
     [userid("09:00", "alice"), userid("09:05", "WS-0042$", logout=True),
      userid("09:45", "WS-0042$", logout=True)], "09:10", "09:30", "['']",
     {"level": "attributed", "who": "alice", "who_how": "userid", "at": "09:00"}),
    ("the person's own logout still ends the hold, with the account logged on",
     [userid("09:00", "alice"), userid("09:05", "WS-0042$"),
      userid("09:20", "alice", logout=True)], "09:10", "09:30", "['']",
     {"level": "possible", "who": None, "names": ["alice"], "count": 1, "why": "partial"}),
    # Owner, 2026-12-05: an address that goes from one machine to another and back within
    # an hour. A closed day keeps the first and last time of WS-0042 (09:00, 09:30) and not
    # 09:10, so between them the address may be either machine's: neither one's person.
    ("the address moves to another machine and back within the hour (logons)",
     [sign("08:00", BOB), sign("08:00", ALICE, "WS-0077"), logon("09:00", "WS-0042$"),
      logon("09:05", "WS-0077$"), logon("09:10", "WS-0042$"), logon("09:30", "WS-0042$")],
     "09:15", "09:20", "['']", {"level": "none", "who": None}),
    ("after the address is back for good, the machine's person is named again", MOVED_LEASES,
     "09:40", "09:50", "['']",
     {"level": "attributed", "who": BOB, "who_how": "signin", "dev": "WS-0042"}),
]  # fmt: skip


def expected(want: dict[str, Any], got: dict[str, Any]) -> None:
    for key, value in want.items():
        if key == "at":
            value = T0 + timedelta(minutes=at(value))
        assert got[key] == value, (key, got)
    if want["level"] != "attributed":
        assert got["who"] is None and got["who_how"] is None, got
    if want["level"] != "possible":
        assert got["names"] is None and got["why"] is None, got


@pytest.mark.parametrize(("name", "events", "first", "last", "org", "want"), ROWS,
                         ids=[r[0] for r in ROWS])  # fmt: skip
def test_rows_around_a_handover(
    name: str, events: list[dict[str, Any]], first: str, last: str, org: str, want: dict[str, Any]
) -> None:
    expected(want, resolve(events, IP, at(first), org, at(last)))


def kept_table(events: list[dict[str, Any]]) -> tuple[duckdb.DuckDBPyConnection, str]:
    """The events as a closed day keeps them (`IDENT_SQL`), with the events gone, and the
    observations read from it."""
    con = _table(events)
    con.execute(f"CREATE TABLE ai_ident AS SELECT *, 'd' AS day FROM ({IDENT_SQL})")
    con.execute("DELETE FROM events")
    days = sorted({e["source_id"] + "|d" for e in events})
    return con, obs_sql(kept=True).replace("$covered", str(days))


@pytest.mark.parametrize(("name", "events", "first", "last", "org", "want"), ROWS,
                         ids=[r[0] for r in ROWS])  # fmt: skip
def test_kept_days_read_as_live_days_for_every_handover_case(
    name: str, events: list[dict[str, Any]], first: str, last: str, org: str, want: dict[str, Any]
) -> None:
    """A day reads the same before and after it closes: the rollup keeps the first and last
    observation of each mapping per hour (D124), and live events are reduced the same way."""
    con, obs = kept_table(events)
    got = verdict(con, obs, IP, at(first), at(last), org)
    assert got == resolve(events, IP, at(first), org, at(last))
    expected(want, got)


@pytest.mark.parametrize(("name", "events", "first", "last", "org", "want"), ROWS,
                         ids=[r[0] for r in ROWS])  # fmt: skip
def test_the_lookup_reads_only_the_addresses_it_resolves_and_finds_the_same(
    name: str, events: list[dict[str, Any]], first: str, last: str, org: str, want: dict[str, Any]
) -> None:
    """The lookup leaves out the observations on addresses it was not asked about before
    it builds a span; a login of someone else on another address changes nothing."""
    other = ev(at(first), "windows_nxlog_json", ip="10.20.1.77", user="mallory")
    got = verdict(_table([*events, other]), None, IP, at(first), at(last), org)
    assert got == resolve(events, IP, at(first), org, at(last))


# --- Names linked in Identities (ADR-0048 C2, ADR-0018 rows 1 and 3; owner, 2026-12-06): the
# same-person test compares the full key, the organization domains and then the aliases,
# with the alias lists the server binds for the comparison only.
JDOE = "EXAMPLE\\JDoe"  # linked to alice by an administrator: key jdoe, person alice
LINK = {"jdoe": "alice"}
LINKED = [logon("09:00", "alice"), logon("09:30", JDOE)]
LINKED_SIGNINS = [lease("07:00"), sign("08:00", "jdoe@example.com"), sign("08:30", ALICE)]


def every_way(
    events: list[dict[str, Any]], first: str, last: str, org: str, aliases: dict[str, str] | None
) -> dict[str, Any]:
    """One row's verdict, the same from live events, a kept day, and the lookup that reads
    only the row's address."""
    got = resolve(events, IP, at(first), org, at(last), aliases)
    con, obs = kept_table(events)
    assert verdict(con, obs, IP, at(first), at(last), org, aliases) == got
    other = ev(at(first), "windows_nxlog_json", ip="10.20.1.77", user="mallory")
    assert verdict(_table([*events, other]), None, IP, at(first), at(last), org, aliases) == got
    return got


LINKED_ROWS: list[tuple[str, list[dict[str, Any]], str, str, str, dict[str, Any]]] = [
    ("a handover between the two names", LINKED, "09:10", "09:50", "['']",
     {"level": "attributed", "who": "alice", "who_how": "logon", "at": "09:00"}),
    ("the stronger kind ends and the linked name holds the rest by a weaker one",
     [*LOGGED_OUT, userid("09:15", JDOE)], "09:10", "09:50", "['']",
     {"level": "attributed", "who": "alice", "who_how": "vpn", "at": "09:00"}),
    ("an organization address, then the alias",
     [logon("09:00", JDOE), logon("09:30", ALICE)], "09:10", "09:50", ORG,
     {"level": "attributed", "who": JDOE, "who_how": "logon", "at": "09:00"}),
    ("sign-ins of both names on the row's machine", LINKED_SIGNINS, "09:10", "09:20", ORG,
     {"level": "attributed", "who": ALICE, "who_how": "signin", "at": "08:30"}),
    ("a third person still makes it possible, with one name for the linked two",
     [logon("09:00", "alice"), logon("09:20", JDOE), logon("09:40", "bob")], "09:10", "09:50",
     "['']", {"level": "possible", "who": None, "names": [JDOE, "bob"], "count": 2,
              "why": "handover"}),
]  # fmt: skip


@pytest.mark.parametrize(("name", "events", "first", "last", "org", "want"), LINKED_ROWS,
                         ids=[r[0] for r in LINKED_ROWS])  # fmt: skip
def test_two_names_linked_in_identities_are_one_person_across_a_handover(
    name: str, events: list[dict[str, Any]], first: str, last: str, org: str, want: dict[str, Any]
) -> None:
    expected(want, every_way(events, first, last, org, LINK))


@pytest.mark.parametrize("aliases", [None, {"jdoe": "bob"}, {"alice": "carol"}])
def test_without_the_alias_in_the_callers_map_they_stay_two(
    aliases: dict[str, str] | None,
) -> None:
    """D219: the lists bound are the caller's map. One without the link (none at all, or
    links of these names to other people) keeps the two names two people."""
    got = every_way(LINKED, "09:10", "09:50", "['']", aliases)
    expected({"level": "possible", "who": None, "names": [JDOE, "alice"], "count": 2,
              "why": "handover"}, got)  # fmt: skip
    got = every_way(LINKED_SIGNINS, "09:10", "09:20", ORG, aliases)
    expected({"level": "possible", "who": None, "names": [ALICE, "jdoe@example.com"],
              "count": 2, "why": "several"}, got)  # fmt: skip
    # The organization domain alone does not join them either.
    expected({"level": "possible", "count": 2}, every_way(LINKED, "09:10", "09:50", ORG, None))


def test_no_alias_value_reaches_the_answer() -> None:
    """The alias lists decide only who is one person: every name a row gives is a name as
    logged on the caller's rows, never an alias's key or the person it points to, whatever
    the row's verdict."""
    jordan = "Jordan.Doe@example.com"
    link = {"jdoe": "jordan.doe"}  # neither key is a name as logged
    events = [logon("09:05", JDOE), logon("09:30", jordan), logon("09:45", "bob")]
    logged = {JDOE, jordan, "bob"}
    for first, last, level in (
        ("09:10", "09:40", "attributed"), ("09:02", "09:10", "possible"),
        ("09:10", "09:50", "possible"), ("09:35", "09:40", "attributed"),
    ):  # fmt: skip
        got = every_way(events, first, last, ORG, link)
        assert got["level"] == level, (first, last, got)
        names = {got["who"], *(got["names"] or [])} - {None}
        assert names and names <= logged, (first, last, got)
    assert every_way(events, "09:10", "09:40", ORG, None)["level"] == "possible"


def test_an_address_that_moves_between_leases_never_names_the_other_machines_person() -> None:
    """Owner, 2026-12-05. The row is after the address came back to WS-0042 (bob's), whose
    lease is seen at 09:00, 09:10, and 09:30. Live events hold every DHCP line, so the row
    is bob's. A closed day keeps the first and last line of a lease per hour: by them
    alone WS-0077 (alice's) had the address from 09:05 until 09:30. The machine's hull
    says WS-0042 may have had it in between, so the kept day names nobody: never alice."""
    live = resolve(MOVED_LEASES, IP, at("09:15"), last=at("09:20"))
    assert (live["who"], live["dev"]) == (BOB, "WS-0042")
    con, obs = kept_table(MOVED_LEASES)
    kept = verdict(con, obs, IP, at("09:15"), at("09:20"), "['']")
    assert (kept["level"], kept["who"], kept["names"]) == ("none", None, None)


def test_what_the_rollup_did_not_keep_is_never_read_as_one_hold() -> None:
    """Between a mapping's first and last observation of an hour nothing is kept, so a
    person seen at both ends may hold any moment between them, and a logout seen at both
    ends may have ended a hold between them."""
    busy = [*BACK_AND_FORTH, logon("09:25", "bob")]  # bob's 09:25 is not kept
    assert resolve(busy, IP, at("09:26"), last=at("09:28"))["level"] == "possible"
    ends = [userid("09:00", "alice"), userid("09:05", "alice", logout=True),
            userid("09:06", "alice"), userid("09:45", "alice", logout=True),
            userid("09:46", "alice")]  # fmt: skip
    inside = resolve(ends, IP, at("09:10"), last=at("09:20"))
    assert (inside["level"], inside["names"], inside["why"]) == ("possible", ["alice"], "partial")
    assert resolve(ends, IP, at("09:50"), last=at("09:55"))["who"] == "alice"


def test_the_point_lookup_reads_every_observation() -> None:
    """The lookup lists the spans that held an address at one moment, from events: it reads
    the observations a closed day does not keep, so it names who held it then."""
    when = T0 + timedelta(minutes=at("09:25"))
    rows = (
        _table(BACK_AND_FORTH).execute(LOOKUP_SQL, {"ip": IP, "at": when, "since": when}).fetchall()
    )
    assert [(r[4], r[1]) for r in rows] == [("alice", T0 + timedelta(minutes=at("09:20")))]
    both = _table(SAME_SECOND).execute(LOOKUP_SQL, {"ip": IP, "at": when, "since": when}).fetchall()
    assert sorted(r[4] for r in both) == ["alice", "bob"]  # neither is picked (O2)
    # The workstation's own account does not end her hold; it is listed as the machine.
    desk = [
        ev(at("08:02"), "windows_nxlog_json", ip=IP, user="alice", host="WS-0042"),
        logon("09:07", "WS-0042$"),
    ]
    rows = _table(desk).execute(LOOKUP_SQL, {"ip": IP, "at": when, "since": when}).fetchall()
    assert [(r[4], r[5]) for r in rows] == [(None, "WS-0042"), ("alice", "WS-0042")]
    for copies in (2, 3):  # one login logged several times is one hold, one line
        same = _table([logon("09:00", "alice")] * copies)
        rows = same.execute(LOOKUP_SQL, {"ip": IP, "at": when, "since": when}).fetchall()
        assert [r[4] for r in rows] == ["alice"], copies


def test_two_machines_in_the_same_second_give_the_same_machine_on_every_path() -> None:
    """Two logins on one address in the same instant from two machines: both people are
    possible, and the row's machine is the first by name whether the observations are read
    whole (the AI flow), only for the row's address (AI usage), or from a kept day."""
    pair = [vpn(at("08:40"), IP, "bob", "LAPTOP-B"), vpn(at("08:40"), IP, "carol", "LAPTOP-C")]
    for events in (pair, pair[::-1]):
        kept_con, kept_obs = kept_table(events)
        got = [
            resolve(events, IP, at("10:10"), last=at("10:20")),
            verdict(_table(events), None, IP, at("10:10"), at("10:20"), "['']"),
            verdict(kept_con, kept_obs, IP, at("10:10"), at("10:20"), "['']"),
        ]
        assert [g["host"] for g in got] == ["LAPTOP-B"] * 3
        assert all(g["names"] == ["bob", "carol"] and g["level"] == "possible" for g in got)


REDUCED = "SELECT kind, ip, t, who, host, mac, fin, src FROM addr_ev ORDER BY ALL"
BUSY = [
    *BACK_AND_FORTH, *LOGGED_OUT, userid("09:05", "carol"), userid("09:06", "carol"),
    userid("09:50", "carol"), userid("10:02", "carol"), lease("07:00"), sign("08:00", ALICE),
    sign("08:10", ALICE), sign("08:20", ALICE), logon("09:15", "WS-0042$"),
]  # fmt: skip


def test_reducing_observations_twice_changes_nothing() -> None:
    """The observations of a kept day are the reduced ones already: reducing them again as
    they are read gives the same rows as reducing the day's events."""
    live = _table(BUSY).execute(f"WITH {OBS_SQL} {REDUCED}").fetchall()
    con, obs = kept_table(BUSY)
    assert con.execute(f"WITH {obs} {REDUCED}").fetchall() == live
    assert len(live) == 10  # alice 2 of 3, bob 2, the tunnel 2, carol 3 of 4, the machine 1


# The rollup's identity query as it was before the reduction moved to `addresses` (O1):
# what a closed day holds must not change, or every kept day would have to be built again.
IDENT_SQL_BEFORE = """WITH r AS ({raw}
)
SELECT DISTINCT kind, ip, t, who, host, mac, fin, src, dev FROM (
  SELECT kind, ip, who, host, mac, fin, src, dev, unnest([min(t), max(t)]) AS t
  FROM r
  GROUP BY kind, ip, who, host, mac, fin, src, dev, date_trunc('hour', t)
)"""


def test_the_rollup_writes_the_same_identity_rows_as_before() -> None:
    from app.ai.addresses import IDENT_RAW

    con = _table(BUSY)
    before = con.execute(IDENT_SQL_BEFORE.format(raw=IDENT_RAW) + " ORDER BY ALL").fetchall()
    assert con.execute(f"SELECT * FROM ({IDENT_SQL}) ORDER BY ALL").fetchall() == before
    assert len(before) == 13  # with the lease, and the first and last of three sign-ins


# --- Many rows at once: the office-shaped sets and the property checks.
NEED = frozenset({*TABLES, "need_rows"})
MANY_SQL = f"""need AS (SELECT ip, first_t AS t, first_t, last_t FROM need_rows),
{{ctes}}
SELECT need.ip, first_t, coalesce(level, 'none'), addr_w.who, how, mnames, mat, rhost
FROM need {join_addr("need")} ORDER BY 1, 2, last_t"""


def verdicts(
    con: duckdb.DuckDBPyConnection, obs: str | None, rows: list[tuple[str, float, float]]
) -> list[tuple[Any, ...]]:
    """`verdict` for many rows (address, first and last minute): the address, first time,
    level, person, kind, possible names, the match's start, and the hour's machine."""
    cols = "ip VARCHAR, first_t TIMESTAMPTZ, last_t TIMESTAMPTZ"
    con.execute(f"CREATE OR REPLACE TABLE need_rows ({cols})")
    con.executemany(
        "INSERT INTO need_rows VALUES (?, ?, ?)",
        [(ip, T0 + timedelta(minutes=f), T0 + timedelta(minutes=last)) for ip, f, last in rows],
    )
    ctes = address_ctes("need", obs=obs is None, org="['']")
    sql = guard_sql(f"WITH {obs + ',' if obs else ''}\n" + MANY_SQL.format(ctes=ctes), NEED)
    return con.execute(sql, bound()).fetchall()


PEOPLE = ("alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi", "ivan", "judy")


def test_a_domain_where_machine_accounts_log_on_all_day_names_every_row() -> None:
    """The shape of a Windows domain (owner, 2026-12-05): 220 workstations, each with one
    person who logs on at 08:02 and unlocks every 50 minutes, and a machine account that
    logs on every 20 minutes. Every row of the morning is its person's; with the machine
    account ending a hold, most were nobody's."""
    evs, rows, whose = [], [], {}
    for n in range(220):
        ip = f"10.21.{n // 200}.{n % 200 + 10}"
        whose[ip] = PEOPLE[n % len(PEOPLE)]
        evs += [ev(m, "windows_nxlog_json", ip=ip, user=whose[ip]) for m in range(2, 240, 50)]
        evs += [
            ev(m + n % 20, "windows_nxlog_json", ip=ip, user=f"WS-{n:04d}$")
            for m in range(-60, 240, 20)
        ]
        rows += [(ip, h * 60 + 11.5, h * 60 + 44.5) for h in range(4)]
    kept_con, kept_obs = kept_table(evs)
    for con, obs in ((_table(evs), OBS_SQL), (_table(evs), None), (kept_con, kept_obs)):
        got = verdicts(con, obs, rows)
        assert len(got) == 880
        assert all(g[2:5] == ("attributed", whose[g[0]], "logon") for g in got)
        assert {g[7] for g in got if g[0] == "10.21.0.17"} == {"WS-0007"}


def _one_holder(lines: list[tuple[int, str | None]], first: float, last: float) -> str | None:
    """The person who held the address from `first` to `last` by every User-ID line (a
    name: a login; None: a logout), read with no reduction; None when nobody did."""
    before = [who for m, who in sorted(lines) if m <= first]
    inside = {who for m, who in lines if first < m <= last}
    if not before or before[-1] is None or inside - {before[-1]}:
        return None
    return before[-1]


@pytest.mark.parametrize("seed", range(40))
def test_a_person_is_named_only_when_every_observation_says_they_held_the_row(seed: int) -> None:
    """Random User-ID logins and logouts of two people on one address over three hours,
    with a machine account logging on around them. Whoever a row names held the address
    for the whole row by every line, reduced or not (ADR-0048 C1); the machine account
    changes no row; and live events, a kept day, and the lookup that reads only the row's
    address agree."""
    rng = random.Random(seed)
    minutes = rng.sample(range(60, 240), 14)
    lines = [(m, rng.choice(["alice", "alice", "bob", None])) for m in minutes[:10]]
    evs = [
        ev(m, "paloalto_userid", ip=IP, user=who or "alice", activity_id=1 if who else 2)
        for m, who in lines
    ]
    machine = [ev(m, "windows_nxlog_json", ip=IP, user="WS-0042$") for m in minutes[10:]]
    rows = []
    for _ in range(8):
        a, b = sorted(rng.sample(range(60), 2))
        hour = rng.randrange(1, 4) * 60
        rows.append((IP, hour + a + 0.5, hour + b + 0.5))
    got = verdicts(_table(evs + machine), OBS_SQL, rows)
    for (_, first, last), g in zip(sorted(rows), got, strict=True):
        if g[3] is not None:
            assert g[3] == _one_holder(lines, first, last), (first, last, g, sorted(lines))
    assert [g[:7] for g in got] == [g[:7] for g in verdicts(_table(evs), OBS_SQL, rows)]
    assert verdicts(_table(evs + machine), None, rows) == got
    assert verdicts(*kept_table(evs + machine), rows) == got


# --- AI usage Activity's labels (ADR-0048 L2, L4): the match's source and end, `detail`.
DETAIL_SQL = f"""need AS (
  SELECT $ip::VARCHAR AS ip, $f::TIMESTAMPTZ AS t, $f::TIMESTAMPTZ AS first_t,
         $l::TIMESTAMPTZ AS last_t
),
{{ctes}}
SELECT coalesce(level, 'none'), how, mat, msrc, mcapped, mstop
FROM need {join_addr("need")}"""


def _logon(m: float, user: str, source: str) -> dict[str, Any]:
    return ev(m, "windows_nxlog_json", ip="10.20.1.5", user=user, source=source)


@pytest.mark.parametrize(
    ("events", "first", "last", "want"),
    [
        # One span holds the row: its source, and its cap as its end.
        ([vpn(0, "10.20.1.5", "alice", "LAPTOP-A")], 30, 30,
         ("attributed", "vpn", 0, "paloalto_globalprotect", True, 24 * 60)),
        # Two holds of one person, from two sources: the source of the hold at the first
        # event, the end of the hold at the last.
        ([_logon(0, "alice", "dc1"), _logon(30, "alice", "dc2")], 10, 50,
         ("attributed", "logon", 0, "dc1", True, 30 + 12 * 60)),
        # A sign-in on the row's machine: the sign-in's source, and no end.
        ([dhcp(0, "10.20.1.5", "WS-0042"), signin(5, "alice@example.com", "WS-0042")], 30, 30,
         ("attributed", "signin", 5, "m365_signin", False, None)),
        # Possible: no match, so neither.
        ([_logon(0, "alice", "dc1"), _logon(30, "bob", "dc1")], 10, 50,
         ("possible", None, None, None, None, None)),
    ],
)  # fmt: skip
def test_the_detail_columns_give_the_source_and_end_of_the_match(
    events: list[dict[str, Any]], first: float, last: float, want: tuple[Any, ...]
) -> None:
    times = {"f": T0 + timedelta(minutes=first), "l": T0 + timedelta(minutes=last)}
    ctes = address_ctes("need", org="['']", detail=True)
    sql = guard_sql("WITH\n" + DETAIL_SQL.format(ctes=ctes), TABLES)
    row = _table(events).execute(sql, {"ip": "10.20.1.5", **times, **bound()}).fetchone()
    assert row is not None
    level, how, at, src, capped, stop = row

    def minutes(t: datetime | None) -> float | None:
        return None if t is None else (t - T0) / timedelta(minutes=1)

    assert (level, how, minutes(at), src, capped, minutes(stop)) == want
    # Without `detail` the text is the one every other reader runs.
    assert "msrc" not in address_ctes("need") and "asrc" not in address_ctes("need")
