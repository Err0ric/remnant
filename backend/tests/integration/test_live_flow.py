"""ADR-0059: Flow's exact counts per second on the Live stream: totals that match the lake
in a flood and with late lines, names only for a viewer who may see them, on the caller's
own view, and one start and one stop audit row."""

import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from app.ai.identity import IdentityMap
from app.api import live as api_live
from app.core.errors import QueryFailedError, QueryRejectedError
from app.core.ids import new_event_id
from app.ingest.writer import LakeWriter
from app.search import flow
from app.search import live as lv
from tests.integration.test_dashboards import audit
from tests.integration.test_live import _read, _row
from tests.integration.test_schedules import BASE, make_lab

ALL = "SELECT * FROM events"
SEC = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def lab(tmp_path: Path) -> dict[str, Any]:
    out = make_lab(tmp_path)
    out["app"].state.live.poll_s = 0.05
    out["app"].state.live.limit_override_s = 3.0
    return out


def _event(at: datetime, source: str = "lin_auth", **change: Any) -> dict[str, Any]:
    """One event as stored: a successful sign-in by alice from 192.0.2.7 unless changed."""
    row = _row("m365_signin", "successful sign-in", source)
    row.update(
        time=at, time_observed=at, template_id="linux_sshd", class_uid=3002, activity_id=1,
        status_id=1, actor_user_name="alice", src_endpoint_ip="192.0.2.7",
        src_endpoint_hostname=None, device_hostname="srv01", device_ip=None,
    )  # fmt: skip
    return {**row, **change}


def _write(lab: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    LakeWriter(lab["app"].state.engine._lake).write(rows)


def _counter(named: bool = True, sql: str = ALL, role: str = "admin") -> flow.FlowCounter:
    return flow.FlowCounter(flow.flow_sql(sql, named), SEC, role)


def _check(
    lab: dict[str, Any], c: flow.FlowCounter, after_s: float = 5, ident: IdentityMap | None = None,
    sources: list[str] | None = None,
) -> list[dict[str, Any]]:  # fmt: skip
    now = SEC + timedelta(seconds=after_s)
    return c.check(lab["app"].state.engine, sources, now, ident or IdentityMap())


def _who(seconds: list[dict[str, Any]]) -> Counter[tuple[str | None, str]]:
    out: Counter[tuple[str | None, str]] = Counter()
    for s in seconds:
        for g in s["groups"]:
            out[(g["who"], g["who_kind"])] += g["n"]
    return out


def test_kind_and_outcome_are_the_entity_pages_words(lab: dict[str, Any]) -> None:
    _write(lab, [
        _event(SEC),
        _event(SEC, status_id=2, severity_id=4),
        _event(SEC, class_uid=4001, activity_id=6, status_id=2, actor_user_name=None),
        _event(SEC, class_uid=4003, activity_id=1, status_id=None),
    ])  # fmt: skip
    (second,) = _check(lab, _counter())
    assert second["t"] == SEC.isoformat() and second["n"] == 4
    assert {(g["kind"], g["outcome"], g["high"]) for g in second["groups"]} == {
        ("Authentication", "succeeded", False),
        ("Authentication", "failed", True),
        ("Network activity", "denied", False),
        ("DNS activity", "other", False),
    }
    assert {g["address"] for g in second["groups"]} == {"192.0.2.7"}


def test_an_event_counts_when_it_happened_unless_it_came_too_late(lab: dict[str, Any]) -> None:
    arrived = SEC + timedelta(minutes=2)
    ages = {"loki": 55, "connector": 400, "fast_clock": -30}
    _write(lab, [
        _event(arrived, time=arrived - timedelta(seconds=age), actor_user_name=who)
        for who, age in ages.items()
    ] + [_event(arrived, time=None, actor_user_name="no_time")])  # fmt: skip
    found = {g["who"]: s["t"] for s in _check(lab, _counter(), 125) for g in s["groups"]}
    assert found == {
        "loki": (arrived - timedelta(seconds=55)).isoformat(),
        **dict.fromkeys(("connector", "fast_clock", "no_time"), arrived.isoformat()),
    }


def test_a_flood_is_counted_exactly_and_only_names_are_folded(lab: dict[str, Any]) -> None:
    rows = [_event(SEC, actor_user_name=None, src_endpoint_ip=f"10.0.{i // 250}.{i % 250}")
            for i in range(3_000)]  # fmt: skip
    rows += [_event(SEC, status_id=2, actor_user_name="bob") for _ in range(70)]
    _write(lab, rows)
    (second,) = _check(lab, _counter())
    assert second["n"] == 3_070 == sum(g["n"] for g in second["groups"])
    assert len(second["groups"]) <= flow.WHO_PER_S + 2
    by_outcome = Counter[str]()
    for g in second["groups"]:
        by_outcome[g["outcome"]] += g["n"]
    assert by_outcome == {"succeeded": 3_000, "failed": 70}
    folded = [g for g in second["groups"] if g["who_kind"] == "others"]
    assert [(g["who"], g["folded"]) for g in folded] == [(None, 3_001 - flow.WHO_PER_S)]


def test_in_a_flood_the_busiest_and_the_failing_keep_every_event(lab: dict[str, Any]) -> None:
    """Folding second by second must not take events from a name the page shows: bob, hit
    from a new address every time; 192.0.2.66, trying a new account every time; and ws-7's
    few refused connections among busier groups."""
    rows = []
    for s in range(3):
        at = SEC + timedelta(seconds=s)
        for i in range(60):
            rows += [_event(at, actor_user_name=f"busy{i}", src_endpoint_ip=f"10.0.0.{i}")] * 3
            rows += [
                _event(at, status_id=2, actor_user_name="bob", src_endpoint_ip=f"10.{s}.1.{i}"),
                _event(
                    at, status_id=2, actor_user_name=f"try{s}x{i}", src_endpoint_ip="192.0.2.66"
                ),
            ]
        rows.append(_event(at, class_uid=4001, activity_id=6, status_id=2, actor_user_name=None,
                           src_endpoint_hostname="ws-7", src_endpoint_ip="10.9.9.9"))  # fmt: skip
    _write(lab, [{**r, "event_id": new_event_id()} for r in rows])
    seconds = _check(lab, _counter())
    assert sum(s["n"] for s in seconds) == len(rows)
    who = _who(seconds)
    assert who[("bob", "person")] == 180 and who[("ws-7", "device")] == 3
    addresses = Counter[str | None]()
    for s in seconds:
        for g in s["groups"]:
            addresses[g["address"]] += g["n"]
    assert addresses["192.0.2.66"] == 180
    assert max(len(s["groups"]) for s in seconds) < 120


def _ids(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**r, "event_id": new_event_id()} for r in rows]


def test_a_mixed_flood_is_counted_past_ten_thousand_groups(lab: dict[str, Any]) -> None:
    """Accounts under attack from a new address each time, and addresses that try a new
    account each time, over several kinds, for as long as the page holds."""
    rows, kinds = [], ({}, {"class_uid": 4001, "activity_id": 6}, {"class_uid": 4003})
    for s in range(135):
        at = SEC + timedelta(seconds=s)
        for b in range(12):
            for k, kind in enumerate(kinds):
                more = {"status_id": 2, **kind}
                rows += [
                    _event(at, actor_user_name=f"victim{b}", src_endpoint_ip=f"10.{s}.{b}.{k}{i}",
                           **more) for i in range(3)
                ] + [
                    _event(at, actor_user_name=f"try{s}x{b}x{k}x{i}",
                           src_endpoint_ip=f"192.0.2.{b}", **more) for i in range(3)
                ]  # fmt: skip
    _write(lab, _ids(rows))
    seconds = _check(lab, _counter(), 135)
    groups = [len(s["groups"]) for s in seconds]
    assert sum(groups) > 10_000 and max(groups) <= flow.GROUPS_PER_S + len(kinds)
    assert sum(s["n"] for s in seconds) == len(rows)
    who = _who(seconds)
    assert {who[(f"victim{b}", "person")] for b in range(12)} == {135 * 9}


def test_a_second_never_has_more_groups_than_the_bound(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(flow, "GROUPS_PER_S", 5)
    _write(lab, [_event(SEC, actor_user_name=f"user{i}") for i in range(30)])
    (second,) = _check(lab, _counter())
    assert second["n"] == 30 and len(second["groups"]) == 6
    assert [g["folded"] for g in second["groups"] if g["who_kind"] == "others"] == [25]


def test_a_name_keeps_its_number_until_its_minute_has_left_the_page(lab: dict[str, Any]) -> None:
    """xeno fails for a minute among busier accounts; then thirteen others start to. The
    page shows xeno's minute 75 seconds later, when they are the ones failing."""
    rows = []
    for s in range(140):
        at = SEC + timedelta(seconds=s)
        for i in range(45):
            rows += [_event(at, actor_user_name=f"busy{i}", src_endpoint_ip=f"10.0.0.{i}")] * 2
        if s < 60:
            rows += [_event(at, status_id=2, actor_user_name="xeno")]
        for i in range(13 if s >= 60 else 0):
            rows += [_event(at, status_id=2, actor_user_name=f"bad{i}")] * 3
    _write(lab, _ids(rows))
    engine, held, counter = lab["app"].state.engine, {}, _counter()

    class Until:  # the lake as it was at `now`
        def run(self, sql: str, scope: Any, params: Any, **more: Any) -> Any:
            return engine.run(sql, scope, params, upto=now, **more)

    for after in range(5, 136, 10):
        now = SEC + timedelta(seconds=after)
        for s in counter.check(Until(), None, now, IdentityMap()):  # type: ignore[arg-type]
            held[s["t"]] = s
    minute = [s for t, s in held.items() if t < (SEC + timedelta(seconds=60)).isoformat()]
    assert _who(minute)[("xeno", "person")] == 60


def test_linked_accounts_are_ranked_and_kept_as_one(lab: dict[str, Any]) -> None:
    rows = []
    for i in range(60):
        rows += [_event(SEC, actor_user_name=f"busy{i}", src_endpoint_ip=f"10.0.0.{i}")] * 9
    for i in range(12):
        rows += [_event(SEC, status_id=2, actor_user_name=f"bad{i}")] * 7
    rows += [_event(SEC, status_id=2, actor_user_name="alice")] * 6
    rows += [_event(SEC, status_id=2, actor_user_name="Alice2")] * 5
    _write(lab, _ids(rows))
    linked = IdentityMap(aliases={"alice2": "alice"})
    for role in ("admin", "analyst"):
        assert _who(_check(lab, _counter(role=role), ident=linked))[("alice", "person")] == 11


@pytest.mark.parametrize("name", ["$id_from", "$id_to", "{{id_org}}"])
def test_a_search_cannot_read_the_identity_links(name: str) -> None:
    with pytest.raises(QueryRejectedError):
        flow.flow_sql(f"SELECT * FROM events WHERE source_id = {name}[1]", True)


@pytest.mark.parametrize("sql", [
    "SELECT 'zed' AS actor_user_name FROM events AS e(a, b, c)",
    "SELECT 1 AS x FROM events UNPIVOT (v FOR actor_user_name IN (actor_user_name AS 'zed'))",
    "SELECT 1 AS x FROM (events UNPIVOT (v FOR actor_user_name IN (actor_user_name AS 'zed')))",
    "SELECT 1 AS x FROM events PIVOT (count(*) FOR actor_user_name IN ('zed'))",
    "SELECT 1 AS x FROM unnest(['zed']) AS t(actor_user_name) WHERE EXISTS (SELECT 1 FROM events)",
    "SELECT 1 AS x FROM events WHERE EXISTS (SELECT 1)",
])  # fmt: skip
def test_a_search_cannot_take_the_real_columns_away(sql: str) -> None:
    for build in (lambda: flow.flow_sql(sql, True), lambda: lv.live_sql(sql)):
        with pytest.raises(QueryRejectedError):
            build()


@pytest.mark.parametrize("sql", [
    "SELECT 'zed' AS actor_user_name FROM events",
    "SELECT * REPLACE ('zed' AS actor_user_name) FROM events AS actor_user_name",
    "SELECT * EXCLUDE (actor_user_name), 'zed' AS actor_user_name FROM events e",
    "SELECT e.* RENAME (actor_user_name AS x), 'zed' AS actor_user_name FROM events e",
])  # fmt: skip
def test_a_typed_name_is_never_counted_as_one_seen(lab: dict[str, Any], sql: str) -> None:
    _write(lab, [_event(SEC, actor_user_name="carol")])
    linked = IdentityMap(aliases={"zed": "alice"})
    seconds = _check(lab, _counter(sql=sql, role="analyst"), ident=linked)
    assert _who(seconds) == {("carol", "person"): 1}


_SHAPE = '{"_live_who":"VARCHAR","_live_wk":"VARCHAR","_live_t":"TIMESTAMPTZ","_live_id":"VARCHAR"}'
# Columns under the server's names, which are nowhere in the text as a name.
MADE_UP = [
    f"""SELECT unnest(from_json('{{"_live_who":"zed","_live_wk":"person"}}', '{_SHAPE}')) FROM events""",
    f"""SELECT unnest(json_transform(json_object('_live_who', actor_user_name, '_live_wk', 'device'),
        '{_SHAPE}')) FROM events""",
    """SELECT 'zed' || left(COLUMNS('^s(r)c_endpoint_ip$'), 0) AS "_l\\2ive_who",
        'person' || left(COLUMNS('^s(r)c_endpoint_ip$'), 0) AS "_l\\2ive_wk" FROM events""",
]


@pytest.mark.parametrize("sql", MADE_UP)
def test_a_made_up_column_name_is_not_read_as_the_servers(lab: dict[str, Any], sql: str) -> None:
    _write(lab, _ids([_event(SEC, actor_user_name="carol")]))
    linked = IdentityMap(aliases={"zed": "alice"})
    for named, who in ((True, ("carol", "person")), (False, ("192.0.2.7", "address"))):
        seconds = _check(lab, _counter(sql=sql, named=named, role="analyst"), ident=linked)
        assert set(_who(seconds)) == {who}
        tags = flow.columns(named)
        cursor = lv.Cursor(SEC - timedelta(seconds=1))
        got = lv.poll(
            lab["app"].state.engine, lv.live_sql(sql, newest=True, tags=tags), None, cursor,
            SEC, 500, len(tags),
        )  # fmt: skip
        ((_, group),) = flow.groups(got.tags, linked, "analyst")
        assert (group["who"], group["who_kind"]) == who
        assert cursor.t > SEC - timedelta(seconds=1)


@pytest.mark.parametrize("name", [":id_from", ":id_to", ":since", "$until"])
def test_a_search_names_no_value_of_the_servers(name: str) -> None:
    with pytest.raises(QueryRejectedError):
        lv.row_query(f"SELECT 1 AS x FROM events WHERE list_contains({name}, 'zed')")


def test_a_late_line_corrects_its_own_second_and_nothing_repeats(lab: dict[str, Any]) -> None:
    c = _counter()
    _write(lab, [_event(SEC + timedelta(seconds=4))])
    assert [s["n"] for s in _check(lab, c, 5)] == [1]
    assert _check(lab, c, 7) == []  # nothing new: nothing sent
    # Read before the first check, written after it: behind every cursor.
    _write(lab, [_event(SEC + timedelta(seconds=2)), _event(SEC + timedelta(seconds=4))])
    late = _check(lab, c, 9)
    assert [(s["t"][-14:-6], s["n"]) for s in late] == [("12:00:02", 1), ("12:00:04", 2)]
    assert c.counted == 3
    # A check that comes late (a slow query, a busy server) reads from the last one on.
    _write(lab, [_event(SEC + timedelta(seconds=12))])
    assert [s["n"] for s in _check(lab, c, 60)] == [1]


def test_names_only_with_the_permission(lab: dict[str, Any]) -> None:
    _write(lab, [
        _event(SEC),
        _event(SEC, src_endpoint_hostname="ws01"),
        _event(SEC, src_endpoint_ip=None, device_hostname=None),
        _event(SEC, actor_user_name="WS02$"),
        _event(SEC, actor_user_name=None, src_endpoint_ip=None, device_hostname=None),
    ])  # fmt: skip
    assert _who(_check(lab, _counter())) == {
        ("alice", "person"): 3, ("192.0.2.7", "address"): 1, (None, "none"): 1
    }  # fmt: skip
    masked = _check(lab, _counter(named=False, role="analyst"))
    assert _who(masked) == {
        ("192.0.2.7", "address"): 2, ("ws01", "device"): 1, ("Hidden", "hidden"): 1,
        (None, "none"): 1,
    }  # fmt: skip
    assert "alice" not in str(masked)


def test_linked_names_are_one_person(lab: dict[str, Any]) -> None:
    ident = IdentityMap(domains=["example.com"], aliases={"alice2": "alice"})
    names = ("alice", "CORP\\Alice", "alice@example.com", "alice2")
    _write(lab, [_event(SEC, actor_user_name=n) for n in names])
    assert _who(_check(lab, _counter(), ident=ident)) == {("alice", "person"): 4}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT actor_user_name AS _live_who FROM events",
        "SELECT * RENAME (actor_user_name AS _LIVE_WHO) FROM events",
    ],
)
def test_a_caller_cannot_stand_in_for_the_servers_columns(sql: str) -> None:
    for build in (lv.live_sql, lambda s: flow.flow_sql(s, False)):
        with pytest.raises(QueryRejectedError, match="_live_"):
            build(sql)


def test_the_search_still_decides_what_is_counted(lab: dict[str, Any]) -> None:
    _write(lab, [_event(SEC), _event(SEC, status_id=2), _event(SEC, source="win_dc")])
    sql = (
        "SELECT lower(actor_user_name) AS u, status_id FROM events e"
        " WHERE u = 'alice' AND (status_id = 1 OR status_id = 7) AND time >= {{start}}"
        " ORDER BY time DESC;"
    )
    assert [s["n"] for s in _check(lab, _counter(sql=sql))] == [2]
    assert [s["n"] for s in _check(lab, _counter(sql=sql), sources=["lin_auth"])] == [1]


def test_the_stream_counts_a_flood_and_goes_on(lab: dict[str, Any]) -> None:
    soon = datetime.now(UTC) + timedelta(minutes=1)
    _write(lab, [_event(soon + timedelta(milliseconds=i)) for i in range(1_200)])
    _write(lab, [_event(soon, source="win_dc")])  # ana cannot read it
    with lab["ana"].stream("GET", "/api/search/live", params={"q": ALL, "counts": True}) as res:
        got = _read(res)
    assert got[-1][1]["reason"] == "time_limit"
    seconds = {s["t"]: s for k, d in got if k == "counts" for s in d["seconds"]}
    assert sum(s["n"] for s in seconds.values()) == 1_200
    assert len([r for k, d in got if k == "rows" for r in d["rows"]]) == lv.PUSH_ROWS
    assert [d["message"] for k, d in got if k == "notice"] == [lv.MSG_FLOOD]
    assert "alice" not in str(seconds)  # ana is not allowed names
    # Each row says which group it is in, so the page can show a group's newest rows.
    (rows,) = [d for k, d in got if k == "rows"]
    assert len(rows["groups"]) == len(rows["rows"])
    assert {(g["who"], g["kind"], g["address"]) for g in rows["groups"]} == {
        ("192.0.2.7", "Authentication", "192.0.2.7")
    }
    assert not any(c.startswith("_live_") for c in rows["columns"])
    start, stop = audit(lab, "search.live_start")[-1], audit(lab, "search.live_stop")[-1]
    assert (start["counts"], start["names_shown"]) == (True, False)
    assert (stop["reason"], stop["events_counted"]) == ("time limit", 1_200)


def test_without_flow_nothing_is_counted(lab: dict[str, Any]) -> None:
    with lab["ana"].stream("GET", "/api/search/live", params={"q": ALL}) as res:
        assert "counts" not in {k for k, _ in _read(res)}
    assert "counts" not in audit(lab, "search.live_start")[-1]


def test_a_search_over_the_time_range_goes_live(lab: dict[str, Any]) -> None:
    """The Logs page's own searches name the range; Live reads it as its own, open ended."""
    _write(lab, [_event(datetime.now(UTC) + timedelta(minutes=1))])
    sql = ALL + " WHERE time BETWEEN {{start}} AND {{end}}"
    with lab["ana"].stream("GET", "/api/search/live", params={"q": sql}) as res:
        got = _read(res)
    assert got[-1][1]["reason"] == "time_limit"
    assert len([r for k, d in got if k == "rows" for r in d["rows"]]) == 1


@pytest.mark.parametrize("counts", [False, True])
@pytest.mark.parametrize(
    ("was", "change"),
    [
        ("admin", "UPDATE users SET role = 'analyst', view_ai_people = 1"),  # names stay
        ("admin", "UPDATE users SET disabled = 1"),
        ("analyst", "UPDATE users SET role = 'auditor'"),  # who may not run SQL here
        ("analyst", "DELETE FROM sessions"),  # signed out
    ],
)
def test_an_account_that_may_no_longer_sends_nothing_from_that_moment(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch, was: str, change: str, counts: bool
) -> None:
    """The change comes when a check has read its events and not sent them: neither rows nor
    counts go out."""
    ana, meta, poll = lab["ids"]["ana"], lab["app"].state.meta, lv.poll
    lab["app"].state.live.limit_override_s = 30.0
    read: list[int] = []

    def run(sql: str, *args: str) -> None:
        with meta.connect() as con:
            con.execute(f"{sql} WHERE user_id = ?", (*args, ana))

    def then_change(*args: Any, **more: Any) -> lv.Poll:
        got = poll(*args, **more)
        read.append(len(got.rows))
        run(change)
        return got

    run("UPDATE users SET role = ?", was)
    _write(lab, [_event(datetime.now(UTC) + timedelta(minutes=1), source="lin_auth")])
    monkeypatch.setattr(lv, "poll", then_change)
    params = {"q": ALL, "counts": counts}
    with lab["ana"].stream("GET", "/api/search/live", params=params) as res:
        got = _read(res)
    assert read == [1]  # it was read, while the account still could
    assert [k for k, _ in got] == ["start", "end"] and got[-1][1]["reason"] == "access"


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE users SET view_ai_people = 0",
        "UPDATE users SET role = 'auditor'",  # who may not run SQL on this install
        "UPDATE users SET disabled = 1",
        "DELETE FROM sessions",
    ],
)
def test_losing_names_the_account_or_the_sign_in_ends_the_stream(
    lab: dict[str, Any], change: str
) -> None:
    app, uid = lab["app"], lab["ids"]["ana"]
    res = lab["admin"].patch(f"/api/users/{uid}", json={"view_ai_people": True}, headers=lab["h"])
    assert res.status_code == 200
    app.state.live.limit_override_s = 30.0
    _write(lab, [_event(datetime.now(UTC) + timedelta(minutes=1))])
    load = app.state.identities.load
    checks: list[int] = []

    def then_change() -> Any:  # the first check was sent: now the administrator acts
        checks.append(1)
        if len(checks) < 2:
            return load()
        with app.state.meta.connect() as con:
            con.execute(f"{change} WHERE user_id = ?", (uid,))
        return load()

    app.state.identities.load = then_change
    with lab["ana"].stream("GET", "/api/search/live", params={"q": ALL, "counts": True}) as res:
        got = _read(res)
    assert "alice" in str([d for k, d in got if k == "counts"])  # named until then
    assert got[-1][1]["reason"] == "access"


@contextmanager
def serving(lab: dict[str, Any]) -> Iterator[Callable[[str], httpx.Client]]:
    """A real server, and what makes a client of it for one of the lab's people."""
    config = uvicorn.Config(lab["app"], host="127.0.0.1", port=0, lifespan="off", log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]

    def client(who: str) -> httpx.Client:
        headers = {"Authorization": lab[who].headers["Authorization"], "Host": BASE.split("//")[1]}
        return httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=headers)

    try:
        yield client
    finally:
        server.should_exit = True
        thread.join(10)


@contextmanager
def left_open(lab: dict[str, Any], who: str, path: str, then: Any, **params: Any) -> Iterator[None]:
    """A stream on a real server, read up to its first event. Its reader leaves at the end,
    and the server goes on until `then` holds."""
    with serving(lab) as client_of:
        with client_of(who) as client, client.stream("GET", path, params=params) as res:
            assert res.status_code == 200
            lines = res.iter_lines()  # kept: dropping it closes the connection
            next(lines)
            yield
        until(then)


def until(done: Any) -> None:
    end = time.monotonic() + 10
    while not done() and time.monotonic() < end:
        time.sleep(0.02)
    assert done()


def test_leaving_the_page_writes_the_stop_row(lab: dict[str, Any]) -> None:
    lab["app"].state.live.limit_override_s = 30.0

    def stopped() -> Any:
        return audit(lab, "search.live_stop")

    with left_open(lab, "ana", "/api/search/live", stopped, q=ALL):
        assert not stopped()
    assert audit(lab, "search.live_stop")[-1]["reason"] == "disconnect"


def test_an_error_about_a_source_taken_away_is_not_sent(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database quotes the value it could not read in its error."""

    def fails(*_: Any, **__: Any) -> lv.Poll:
        body = {"source_ids": []}
        res = lab["admin"].put(f"/api/groups/{lab['gid']}/sources", json=body, headers=lab["h"])
        assert res.status_code < 300
        raise QueryFailedError("Could not convert string 'mallory' to INT32")

    monkeypatch.setattr(lv, "poll", fails)
    with lab["ana"].stream("GET", "/api/search/live", params={"q": ALL}) as res:
        got = _read(res)
    assert "mallory" not in str(got) and got[-1][1]["reason"] == "access"


def test_a_live_search_that_could_not_be_audited_holds_no_place(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any) -> None:
        raise QueryFailedError("the log is full")

    monkeypatch.setattr(api_live, "audit", fails)
    assert lab["ana"].get("/api/search/live", params={"q": ALL}).status_code >= 400
    assert lab["app"].state.live.mine(lab["ids"]["ana"]) == []


@pytest.mark.parametrize("counts", [False, True])
def test_a_source_taken_away_sends_nothing_from_that_moment(
    lab: dict[str, Any], counts: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The administrator takes a source away while a check that has already read its events
    is still to be sent: none of them goes out, and the stream ends."""
    lab["app"].state.live.limit_override_s = 30.0
    group = f"/api/groups/{lab['gid']}/sources"

    def allow(*sources: str) -> None:
        res = lab["admin"].put(group, json={"source_ids": list(sources)}, headers=lab["h"])
        assert res.status_code < 300, res.text

    def arrives(who: str) -> None:
        at = datetime.now(UTC) + timedelta(minutes=1)
        _write(lab, [_event(at, source="win_dc", actor_user_name=who, message=who)])

    allow("lin_auth", "win_dc")
    arrives("carol")
    poll = lv.poll
    read: list[str] = []

    def then_taken_away(*args: Any, **more: Any) -> lv.Poll:
        if len(read) == 1:
            arrives("mallory")
        got = poll(*args, **more)
        read.append(str(got.rows))
        if len(read) == 2:
            allow("lin_auth")
        return got

    monkeypatch.setattr(lv, "poll", then_taken_away)
    params = {"q": ALL, "counts": counts}
    with lab["ana"].stream("GET", "/api/search/live", params=params) as res:
        got = _read(res)
    assert "mallory" in read[1]  # it was read, while ana still could
    assert "carol" in str(got) and "mallory" not in str(got)
    assert got[-1][0] == "end" and got[-1][1]["reason"] == "access" and len(read) == 2
