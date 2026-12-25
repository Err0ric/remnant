"""ADR-0059 rows 11 to 13: the Live page's shared check. One check per source access, never a
name for a viewer who may not see it, numbers that match the lake live and in replay, and a
viewer who is never left waiting."""

import asyncio
import contextlib
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import ClientDisconnect
from textual.widgets import Select

from app.ai.identity import IdentityMap
from app.api import live_tab as api_live_tab
from app.api.live_tab import PageStream
from app.cli.client import Api, Credentials
from app.cli.tui import Tui
from app.core.errors import ConflictError, ParamInvalidError, QueryFailedError
from app.engine.views import permitted_sources
from app.search import flow, live_tab
from tests.integration.test_dashboards import audit
from tests.integration.test_live import _read
from tests.integration.test_live_flow import BASE, _event, _ids, _write, left_open, serving, until
from tests.integration.test_schedules import make_lab

NOW = datetime(2026, 12, 1, 12, 0, 5, tzinfo=UTC)
END = datetime(2026, 12, 1, 11, 58, 50, tzinfo=UTC)  # the playhead, on a bar
ADMIN = live_tab.Key(None, True, "admin")
UNNAMED = live_tab.Key(("lin_auth",), False, "other")


@pytest.fixture
def lab(tmp_path: Path, pin_now: Callable[[datetime], None]) -> dict[str, Any]:
    out = make_lab(tmp_path)
    out["app"].state.live_boards.poll_s = 0.05
    pin_now(NOW)
    return out


def _fail(at: datetime, n: int, **change: Any) -> list[dict[str, Any]]:
    return [_event(at, status_id=2, **change) for _ in range(n)]


def _summary(lab: dict[str, Any], key: live_tab.Key = ADMIN,
             people: IdentityMap | None = None) -> dict[str, Any]:  # fmt: skip
    return live_tab.summary(lab["app"].state.engine, key, NOW, people or IdentityMap())


def _get(lab: dict[str, Any], who: str, path: str, **params: Any) -> Any:
    return lab[who].get(f"/api/live/{path}", params=params)


def test_the_strip_counts_every_event_in_its_ten_seconds(lab: dict[str, Any]) -> None:
    _write(lab, [
        _event(END - timedelta(minutes=30)),  # the first second of the strip
        _event(END - timedelta(minutes=30, seconds=1)),  # before it
        *_fail(END - timedelta(seconds=1), 3),
        _event(END - timedelta(seconds=10)),
        _event(END),  # after the playhead
    ])  # fmt: skip
    got = _summary(lab)
    assert (got["end"], got["bar_s"], len(got["bars"])) == (END.isoformat(), 10, 180)
    assert got["bars"][0] == [1, 0] and got["bars"][-1] == [4, 3]
    assert sum(n for n, _ in got["bars"]) == 5


def test_standing_out_is_far_above_their_own_usual(lab: dict[str, Any]) -> None:
    last = END - timedelta(seconds=30)
    rows = _fail(last, 9, actor_user_name="bob")
    rows += _fail(last, 4, actor_user_name="carol")  # too few to say
    for m in range(30):  # dave fails twice every minute: 9 now is not five times that
        rows += _fail(last - timedelta(minutes=m), 2, actor_user_name="dave")
    rows += _fail(last, 7, actor_user_name="dave")
    _write(lab, rows)
    (one,) = _summary(lab)["standing_out"]
    assert one == {
        "kind": "Authentication", "who": "bob", "who_kind": "person", "n": 9, "usual": 0,
    }  # fmt: skip


def test_linked_accounts_stand_out_and_count_as_one_person(lab: dict[str, Any]) -> None:
    last = END - timedelta(seconds=30)
    _write(lab, _fail(last, 4, actor_user_name="bob") + _fail(last, 3, actor_user_name="bob2"))
    got = _summary(lab, people=IdentityMap(aliases={"bob2": "bob"}))
    assert [(r["who"], r["n"]) for r in got["standing_out"]] == [("bob", 7)]
    assert got["active"] == 1


def test_a_usual_under_another_of_their_names_is_theirs(lab: dict[str, Any]) -> None:
    last = END - timedelta(seconds=30)
    rows = _fail(last, 10, actor_user_name="bob") + _fail(last, 10, actor_user_name="carol")
    for m in range(1, 30):
        at = last - timedelta(minutes=m)
        rows += _fail(at, 10, actor_user_name="bob2")
        rows += _fail(at, 10, actor_user_name="EXAMPLE\\Carol")
    _write(lab, _ids(rows))
    linked = IdentityMap(aliases={"bob2": "bob"})
    for role in ("admin", "other"):
        key = live_tab.Key(None, True, role)
        assert _summary(lab, key, people=linked)["standing_out"] == []


def test_a_scan_from_more_addresses_than_an_answer_holds_is_counted(lab: dict[str, Any]) -> None:
    at = END - timedelta(seconds=30)
    _write(lab, _ids([
        _event(at, actor_user_name=None, src_endpoint_ip=f"10.{i // 62500}.{i // 250 % 250}.{i % 250}")
        for i in range(10_500)
    ]))  # fmt: skip
    got = _summary(lab)
    assert got["active"] == 10_500 and sum(n for n, _ in got["bars"]) == 10_500


def test_a_failed_summary_loses_no_counts(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(lab, [_event(END - timedelta(seconds=5)) for _ in range(7)])
    state, real = lab["app"].state, live_tab.summary
    begin = NOW - flow.BEHIND - flow.WINDOW
    counter = flow.FlowCounter(flow.flow_sql(live_tab.EVERY_ROW, True), begin, "admin")
    board = live_tab.Board(ADMIN, counter)

    def fail(*_: Any) -> None:
        raise QueryFailedError("busy")

    monkeypatch.setattr(live_tab, "summary", fail)
    with pytest.raises(QueryFailedError):
        board.check(state.engine, state.identities)
    monkeypatch.setattr(live_tab, "summary", real)
    board.check(state.engine, state.identities)
    _, seconds, summary = board.since(0)
    assert sum(s["n"] for s in seconds) == 7 and summary is not None


def test_no_name_reaches_a_board_without_names(lab: dict[str, Any]) -> None:
    last = END - timedelta(seconds=30)
    _write(lab, _fail(last, 9, actor_user_name="bob")
           + _fail(last, 9, actor_user_name="carol", src_endpoint_ip=None, device_hostname=None))  # fmt: skip
    got = _summary(lab, UNNAMED)
    assert [r["who"] for r in got["standing_out"]] == ["192.0.2.7"]
    again = live_tab.replay(lab["app"].state.engine, UNNAMED, last, END, NOW, IdentityMap())
    assert got["names_hidden"] and not _summary(lab)["names_hidden"]
    assert "bob" not in str((got, again)) and "carol" not in str((got, again))


def test_replay_gives_the_numbers_the_live_check_gave(lab: dict[str, Any]) -> None:
    engine, at = lab["app"].state.engine, END - timedelta(seconds=30)
    _write(lab, [_event(at, actor_user_name=None, src_endpoint_ip=f"10.0.{i // 250}.{i % 250}")
                 for i in range(1_500)] + _fail(at + timedelta(seconds=2), 3))  # fmt: skip
    counter = flow.FlowCounter(flow.flow_sql(live_tab.EVERY_ROW, True), at, "admin")
    live = counter.check(engine, None, NOW, IdentityMap())
    again = live_tab.replay(engine, ADMIN, at, END, NOW, IdentityMap())
    assert again == live and sum(s["n"] for s in again) == 1_503
    first = live_tab.replay(engine, ADMIN, at, at + timedelta(seconds=1), NOW, IdentityMap())
    assert [s["n"] for s in first] == [1_500]


@pytest.mark.parametrize("start, end", [(-200, 0), (0, 0), (-3600, -3590), (0, 60)])
def test_replay_reads_three_minutes_of_the_last_thirty(
    lab: dict[str, Any], start: int, end: int
) -> None:
    with pytest.raises(ParamInvalidError):
        live_tab.replay(
            lab["app"].state.engine, ADMIN, NOW + timedelta(seconds=start),
            NOW + timedelta(seconds=end), NOW, IdentityMap(),
        )  # fmt: skip


def test_viewers_with_one_access_share_one_check(lab: dict[str, Any]) -> None:
    app = lab["app"]
    ran: list[live_tab.Key] = []
    boards = live_tab.Boards(app.state.engine, app.state.identities, 0.01)

    async def go() -> None:
        first, second = boards.join(ADMIN), boards.join(live_tab.key_for(None, True, "admin"))
        other = boards.join(UNNAMED)
        assert first is second and other is not first and len(boards.open) == 2
        async with asyncio.timeout(20), first.ticked:
            await first.ticked.wait()
        boards.leave(first)
        await asyncio.sleep(0.05)
        assert ADMIN in boards.open  # one is still watching
        boards.leave(second)
        boards.leave(other)
        async with asyncio.timeout(20):
            while boards.open:
                await asyncio.sleep(0.01)
        ran.extend([first.key, other.key])

    asyncio.run(go())
    assert len(ran) == 2


@pytest.mark.parametrize("error", [QueryFailedError("no answer"), RuntimeError("private text")])
def test_a_check_that_keeps_failing_tells_the_viewers(
    lab: dict[str, Any], error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any) -> None:
        raise error

    monkeypatch.setattr(live_tab.Board, "check", fail)
    with lab["admin"].stream("GET", "/api/live/stream") as res:
        got = _read(res)
    assert [k for k, _ in got] == ["start", "end"] and got[-1][1]["reason"] == "error"
    assert "private text" not in str(got)
    assert lab["app"].state.live_boards.open == {}


def test_a_stopping_server_lets_go_of_its_viewers(lab: dict[str, Any]) -> None:
    boards: live_tab.Boards = lab["app"].state.live_boards
    boards.poll_s = 60.0  # they are told at once, not at the next check
    check = live_tab.Board.check

    def then_stop(board: live_tab.Board, *args: Any) -> None:
        check(board, *args)
        asyncio.run_coroutine_threadsafe(boards.stop(), loops[0]).result(10)

    loops: list[asyncio.AbstractEventLoop] = []
    join = boards.join

    def joined(key: live_tab.Key) -> live_tab.Board:
        loops.append(asyncio.get_running_loop())
        return join(key)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(live_tab.Board, "check", then_stop)
        m.setattr(boards, "join", joined)
        with lab["admin"].stream("GET", "/api/live/stream") as res:
            got = _read(res)
    assert got[-1] == ("end", {"reason": "restart", "message": "The server is restarting"})


@pytest.mark.parametrize("change", ["DELETE FROM sessions", "UPDATE users SET view_ai_people = 0"])
def test_the_stream_counts_then_ends_when_access_changes(lab: dict[str, Any], change: str) -> None:
    app, uid = lab["app"], lab["ids"]["ana"]
    res = lab["admin"].patch(f"/api/users/{uid}", json={"view_ai_people": True}, headers=lab["h"])
    assert res.status_code == 200
    _write(lab, _fail(END - timedelta(seconds=5), 6) + _fail(END, 1, source="win_dc"))
    check = live_tab.Board.check
    ticks: list[int] = []

    def then_change(board: live_tab.Board, *args: Any) -> None:
        check(board, *args)
        ticks.append(1)
        if len(ticks) == 3:
            with app.state.meta.connect() as con:
                con.execute(f"{change} WHERE user_id = ?", (uid,))

    with pytest.MonkeyPatch.context() as m:
        m.setattr(live_tab.Board, "check", then_change)
        with lab["ana"].stream("GET", "/api/live/stream") as stream:
            got = _read(stream)
    kinds = [k for k, _ in got]
    assert kinds == ["start", "counts", "summary", "end"]  # unchanged seconds are not sent again
    assert got[0][1]["behind_s"] == 75 and got[-1][1]["reason"] == "access"
    assert sum(s["n"] for s in got[1][1]["seconds"]) == 6  # never the source ana cannot read
    start, stop = audit(lab, "live.start"), audit(lab, "live.stop")
    assert start[-1]["sources_in_scope"] == ["lin_auth"] and start[-1]["names_shown"] is True
    assert stop[-1]["reason"] == "access changed"


def test_a_source_taken_away_sends_nothing_from_that_moment(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The administrator takes a source away while a check that has already counted its
    events is still to be sent: none of them goes out, and the stream ends."""
    group = f"/api/groups/{lab['gid']}/sources"

    def allow(*sources: str) -> None:
        res = lab["admin"].put(group, json={"source_ids": list(sources)}, headers=lab["h"])
        assert res.status_code < 300, res.text

    def arrives(address: str) -> None:
        at = END - timedelta(seconds=5)
        _write(lab, [_event(at, source="win_dc", src_endpoint_ip=address, device_hostname=None)])

    allow("lin_auth", "win_dc")
    arrives("192.0.2.10")
    check = live_tab.Board.check
    counted: list[str] = []

    def then_taken_away(board: live_tab.Board, *args: Any) -> None:
        if len(counted) == 1:
            arrives("192.0.2.66")
        check(board, *args)
        counted.append(str(board.seconds))
        if len(counted) == 2:
            allow("lin_auth")

    monkeypatch.setattr(live_tab.Board, "check", then_taken_away)
    with lab["ana"].stream("GET", "/api/live/stream") as res:
        got = _read(res)
    assert "192.0.2.66" in counted[1]  # it was counted, while ana still could see it
    assert "192.0.2.10" in str(got) and "192.0.2.66" not in str(got)
    assert got[-1][0] == "end" and got[-1][1]["reason"] == "access"
    assert not lab["app"].state.live.pages(lab["ids"]["ana"])


def test_a_person_has_so_many_live_pages_and_a_place_is_free_once_one_is_left(
    lab: dict[str, Any],
) -> None:
    places = lab["app"].state.live
    ana, bob = lab["ids"]["ana"], lab["ids"]["bob"]
    assert places.per_user == 5
    places.per_user = 2
    path = "/api/live/stream"
    with serving(lab) as client_of, client_of("ana") as one, client_of("bob") as other:
        with one.stream("GET", path) as first:
            lines = [first.iter_lines()]  # kept: dropping one closes its connection
            next(lines[0])
            with client_of("ana") as two, two.stream("GET", path) as second:
                lines.append(second.iter_lines())
                next(lines[1])
                res = one.get(path)
                assert res.status_code == 409
                assert "You have 2 live views open (2 Live pages)" in res.json()["detail"]
                assert "Close one, then retry" in res.json()["detail"]
                with other.stream("GET", path) as theirs:  # each person has their own
                    assert theirs.status_code == 200
                    assert (places.pages(ana), places.pages(bob)) == (2, 1)
            until(lambda: places.pages(ana) == 1)
            with one.stream("GET", path) as again:
                assert again.status_code == 200
        until(lambda: not places.pages(ana))
    # The refused page is not in the audit log as one that was opened.
    assert len(audit(lab, "live.start")) == len(audit(lab, "live.stop")) == 4


def test_live_pages_and_live_searches_share_the_places(lab: dict[str, Any]) -> None:
    """Five in all, whichever they are (owner, 2026-12-23), and still at most 2 searches."""
    places, ana, now = lab["app"].state.live, lab["ids"]["ana"], datetime.now(UTC)
    params = {"q": "SELECT * FROM events"}

    def said(path: str, **more: Any) -> str:
        res = lab["ana"].get(path, **more)
        assert res.status_code == 409, res.text
        return str(res.json()["detail"])

    for _ in range(4):
        places.enter_page(ana)
    search = places.open(ana, "browser", now)
    full = "You have 5 live views open (4 Live pages and 1 live search), the most one person"
    assert said("/api/live/stream").startswith(full)
    assert said("/api/search/live", params=params).startswith(full)
    places.leave_page(ana)
    places.open(ana, "cli", now)  # one page fewer: room for the second search
    assert "(3 Live pages and 2 live searches)" in said("/api/live/stream")
    places.leave_page(ana)
    assert "2 live searches open: " in said("/api/search/live", params=params)
    places.close(search.stream_id)
    places.open(ana, "browser", now)
    places.enter_page(lab["ids"]["bob"])  # each person has their own


def test_a_search_that_starts_again_takes_its_own_place(lab: dict[str, Any]) -> None:
    """Flow or Table, Resume, another query or source: the window has left the old search,
    which still held its place until its check was over (reviews of 937)."""
    places, ana, now = lab["app"].state.live, lab["ids"]["ana"], datetime.now(UTC)
    for _ in range(4):
        places.enter_page(ana)
    old = places.open(ana, "browser", now, "w1")
    new = places.open(ana, "browser", now, "w1")
    assert old.stop.is_set() and places.mine(ana) == [new]
    places.close(old.stream_id)  # its own end, later, takes nothing from the new one
    assert places.mine(ana) == [new]
    places.open(lab["ids"]["bob"], "cli", now, "w1")  # never another person's
    with pytest.raises(ConflictError):
        places.open(ana, "browser", now, "w2")  # another window is one more
    assert not new.stop.is_set() and places.mine(ana) == [new]
    places.limit_override_s = 0.0
    params = {"q": "SELECT * FROM events", "window": "w1"}
    assert lab["ana"].get("/api/search/live", params=params).status_code == 200
    assert new.stop.is_set()


def test_the_command_line_starts_again_in_its_own_place(lab: dict[str, Any]) -> None:
    places, ana = lab["app"].state.live, lab["ids"]["ana"]
    for _ in range(4):
        places.enter_page(ana)
    with serving(lab) as client_of:
        api = Api(Credentials(BASE, None), lambda _: client_of("ana"))
        first = api.live("SELECT * FROM events", "tui")
        assert next(first)[0] == "start"
        second = api.live("SELECT * FROM events", "tui")  # another source, before the first ends
        assert next(second)[0] == "start"
        assert len(places.mine(ana)) == 1
        first.close()  # type: ignore[attr-defined]  # a generator
        second.close()  # type: ignore[attr-defined]


def test_the_tui_follows_the_source_picked_last(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first source's lines come late: it must not then take the place of the second."""
    places, ana = lab["app"].state.live, lab["ids"]["ana"]
    places.poll_s = 0.05
    late, opened = threading.Event(), []
    with serving(lab) as client_of:
        api = Api(Credentials(BASE, None), lambda _: client_of("ana"))
        query, live = api.query, api.live

        def slow(sql: str, **more: Any) -> Any:
            if "win_dc" in sql:
                late.wait(10)
            return query(sql, **more)

        def follow(sql: str, *args: Any, **more: Any) -> Any:
            opened.append(sql)
            return live(sql, *args, **more)

        monkeypatch.setattr(api, "query", slow)
        monkeypatch.setattr(api, "live", follow)

        async def go() -> None:
            app = Tui(api)
            async with app.run_test(size=(140, 40)) as pilot:
                await app.workers.wait_for_complete()
                pick = app.query_one("#tail-source", Select)
                pick.set_options([(s, s) for s in ("win_dc", "lin_auth")])
                pick.value = "win_dc"
                await pilot.pause(0.2)
                pick.value = "lin_auth"
                for _ in range(100):
                    await pilot.pause(0.05)
                    if places.mine(ana):
                        break
                late.set()
                await pilot.pause(0.5)
                left = [x.stop.is_set() for x in places.mine(ana)]
                app._gen += 1  # as quitting does: the stream ends at its next line
                await app.workers.wait_for_complete()
                assert len(opened) == 1 and "lin_auth" in opened[0]
                assert left == [False]

        asyncio.run(go())


def test_the_refusal_reads_right_for_one(lab: dict[str, Any]) -> None:
    places, ana = lab["app"].state.live, lab["ids"]["ana"]
    places.per_user = 1
    places.enter_page(ana)
    with pytest.raises(ConflictError, match=r"You have 1 live view open \(1 Live page\)"):
        places.enter_page(ana)


@pytest.mark.parametrize("spec", ["2.3", "2.4"])  # uvicorn says 2.3: told by `receive`
def test_a_page_left_before_its_first_byte_gives_its_place_back(
    lab: dict[str, Any], spec: str
) -> None:
    places = lab["app"].state.live

    async def left() -> dict[str, str]:
        return {"type": "http.disconnect"}

    async def send(_: Any) -> None:
        if spec == "2.4":
            raise OSError("gone")
        await asyncio.sleep(60)

    async def body() -> Any:
        yield b""

    places.enter_page("ana")
    page = PageStream(body(), lambda: places.leave_page("ana"))
    with contextlib.suppress(ClientDisconnect):
        asyncio.run(
            asyncio.wait_for(page({"type": "http", "asgi": {"spec_version": spec}}, left, send), 10)
        )
    assert not places.pages("ana")


def test_a_page_that_could_not_be_audited_holds_no_place(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any) -> None:
        raise QueryFailedError("the log is full")

    monkeypatch.setattr(api_live_tab, "audit", fails)
    assert lab["ana"].get("/api/live/stream").status_code >= 400
    assert not lab["app"].state.live.pages(lab["ids"]["ana"])


def _page(lab: dict[str, Any], who: str, name: str = "p") -> live_tab.Page:
    """An open Live page of theirs, as its stream registers it."""
    state = lab["app"].state
    with state.meta.connect() as con:
        (uid,) = con.execute("SELECT user_id FROM users WHERE username = ?", (who,)).fetchone()
    user = state.auth.users.get(uid)
    key = api_live_tab._key_of(user, permitted_sources(state.meta, user))
    state.live_boards.pages[name] = page = live_tab.Page(user.user_id, key)
    return page


def _rows(lab: dict[str, Any], who: str, page: str = "p", **more: Any) -> Any:
    pages = lab["app"].state.live_boards.pages
    if page not in pages and (page := f"{page} {who}") not in pages:
        _page(lab, who, page)
    span = {"start": (END - timedelta(minutes=1)).isoformat(), "end": END.isoformat()}
    return _get(lab, who, "rows", page=page, **{**span, **more})


def test_the_rows_of_a_pick_are_the_events_it_counts(lab: dict[str, Any]) -> None:
    at = END - timedelta(seconds=30)
    _write(lab, [
        *_fail(at, 2, actor_user_name="EXAMPLE\\Bob"), _event(at, actor_user_name="alice"),
        _event(at, actor_user_name=None, class_uid=None), _event(at, source="win_dc"),
        *_fail(END, 1, actor_user_name="bob"),
    ])  # fmt: skip
    for pick, n in [
        ({}, 5),
        ({"bad": True}, 2),
        ({"source": "win_dc"}, 1),
        ({"column": "who", "value": ["person bob"]}, 2),
        ({"column": "who", "value": ["person bob"], "rest": True}, 3),
        ({"column": "who", "rest": True}, 5),
        ({"column": "kind", "value": ["Authentication"]}, 4),
        ({"column": "kind", "value": ["Other"]}, 1),
        ({"column": "source", "value": ["lin_auth"]}, 4),
        ({"column": "source", "value": ["lin_auth"], "bad": True}, 2),
        ({"column": "address", "value": ["192.0.2.7"], "source": "win_dc"}, 1),
        ({"column": "source", "value": ["x' OR 1=1 --"]}, 0),
    ]:
        res = _rows(lab, "admin", **pick)
        assert res.status_code == 200, res.text
        assert res.json()["row_count"] == n, pick
    assert _rows(lab, "admin", column="kind", value=["Class 1) OR (1"]).status_code == 400
    assert _rows(lab, "ana", column="source", value=["win_dc"]).json()["row_count"] == 0


def test_a_row_comes_with_the_second_the_picture_draws_it_in(lab: dict[str, Any]) -> None:
    at = END - timedelta(seconds=30)
    _write(lab, _ids([
        _event(at, time=at - timedelta(seconds=400)),  # late: drawn when it arrived
        *_fail(at + timedelta(seconds=5), 1, time=at),
        _event(at - timedelta(seconds=9)),
    ]))  # fmt: skip
    got = _rows(lab, "admin").json()
    placed = [(datetime.fromisoformat(p["t"]), p["kind"], p["outcome"]) for p in got["placed"]]
    ok = placed[-1][2]
    assert ok not in ("failed", "denied")
    assert sorted(placed, key=lambda p: p[0], reverse=True) == placed
    assert [t for t, *_ in placed] == [at, at, at - timedelta(seconds=9)]
    assert sorted(str(o) for *_, o in placed) == sorted(["failed", str(ok), str(ok)])
    seconds = live_tab.replay(
        lab["app"].state.engine, ADMIN, END - timedelta(minutes=1), END, NOW, IdentityMap()
    )
    assert {s["t"]: s["n"] for s in seconds} == {
        datetime.fromisoformat(p["t"]).isoformat(): p["of"] for p in got["placed"]
    }
    assert not [c for c in got["columns"] if c.startswith("_live")]
    assert len(got["columns"]) == len(got["rows"][0])


def test_a_flood_lists_some_of_each_second_and_every_failure_first(lab: dict[str, Any]) -> None:
    at = END - timedelta(seconds=30)
    _write(lab, _ids([
        *_fail(at, 3), _event(at, severity_id=5), *[_event(at) for _ in range(400)],
        *[_event(at + timedelta(seconds=1)) for _ in range(300)],
        _event(at + timedelta(seconds=2)),
    ]))  # fmt: skip
    got = _rows(lab, "admin").json()
    each: dict[str, list[dict[str, Any]]] = {}
    for p in got["placed"]:
        each.setdefault(p["t"], []).append(p)
    assert [(len(ps), {p["of"] for p in ps}) for ps in each.values()] == [
        (1, {1}), (20, {300}), (20, {404}),
    ]  # fmt: skip
    first = list(each.values())[-1]
    assert sum(p["outcome"] == "failed" for p in first) == 3
    assert 5 in [r[got["columns"].index("severity_id")] for r in got["rows"]]


def test_a_viewer_without_names_cannot_pick_a_person(lab: dict[str, Any]) -> None:
    _write(lab, _fail(END - timedelta(seconds=30), 2, actor_user_name="bob"))
    assert _rows(lab, "ana", column="who", value=["person bob"]).json()["row_count"] == 0
    assert "actor_user_name" in _rows(lab, "admin").json()["columns"]
    for pick in ({}, {"column": "who", "value": ["address 192.0.2.7"]}):
        got = _rows(lab, "ana", **pick).json()
        assert got["row_count"] == 2 and "{{person" not in got["drill"]
        assert "actor_user_name" not in got["columns"] and "bob" not in str(got["rows"])
        assert "actor_user_name" not in got["drill"].split("FROM")[0]


def test_open_in_logs_finds_the_rows_that_were_listed(lab: dict[str, Any]) -> None:
    """Also those that came late, which the picture places when they arrived, and those
    that arrived after the minute they happened in."""
    at = END - timedelta(seconds=30)
    _write(lab, _ids([
        *[_event(at, time=at - timedelta(seconds=400)) for _ in range(3)],
        _event(END + timedelta(seconds=20), time=at),
        _event(at),
    ]))  # fmt: skip
    got = _rows(lab, "admin", column="source", value=["lin_auth"]).json()
    start, end = END - timedelta(minutes=1), END
    body = {
        "sql": api_live_tab._fill(got["drill"], start, end),
        "start": (start - timedelta(days=1)).isoformat(),
        "end": (end + timedelta(days=1)).isoformat(),
    }
    res = lab["admin"].post("/api/query", json=body, headers=lab["h"])
    assert res.status_code == 200, res.text
    assert got["row_count"] == res.json()["row_count"] == 5


def test_each_viewer_is_listed_only_their_own_sources(lab: dict[str, Any]) -> None:
    """Two people with Live open at once, on one check where their access is the same: each
    list is read as its own viewer, and nobody reads through another's page."""
    at = END - timedelta(seconds=30)
    _write(lab, [_event(at, message="linux line"),
                 _event(at, source="win_dc", message="windows line")])  # fmt: skip
    for who in ("admin", "ana", "bob"):
        _page(lab, who, who)
    assert _rows(lab, "admin", "admin").json()["row_count"] == 2
    for who in ("ana", "bob"):
        got = _rows(lab, who, who)
        assert got.json()["row_count"] == 1 and "windows line" not in got.text
        # Named, picked by hand, or asked through the page of someone who may see it.
        assert _rows(lab, who, who, source="win_dc").json()["rows"] == []
        res = _rows(lab, who, "admin")
        assert res.status_code == 409 and "line" not in res.text
    assert _rows(lab, "ana", "bob").status_code == 409  # not even with the same access
    assert not [p for p in vars(live_tab.Board)["__slots__"] if "row" in p]


def test_an_auditor_without_sql_gets_no_rows(lab: dict[str, Any]) -> None:
    _write(lab, [_event(END - timedelta(seconds=30))])
    _page(lab, "aud", "p aud")
    assert _rows(lab, "aud", "p aud").status_code == 403
    path, on = "/api/settings/auditor-sql", {"enabled": True}
    assert lab["admin"].put(path, json=on, headers=lab["h"]).status_code < 300
    assert _rows(lab, "aud", "p aud").json()["row_count"] == 1


@pytest.mark.parametrize("when", ["before", "while"])
@pytest.mark.parametrize("what", ["source", "names", "sql", "sign-in"])
def test_nothing_is_listed_once_access_is_taken_away(
    lab: dict[str, Any], monkeypatch: pytest.MonkeyPatch, what: str, when: str
) -> None:
    """Before the read, or while it runs: the rows it found are not given."""
    who = "aud" if what == "sql" else "ana"
    uid, app, h = lab["ids"][who], lab["app"], lab["h"]
    if what == "names":
        lab["admin"].patch(f"/api/users/{uid}", json={"view_ai_people": True}, headers=h)
    if what == "sql":
        lab["admin"].put("/api/settings/auditor-sql", json={"enabled": True}, headers=h)
    _write(lab, [_event(END - timedelta(seconds=30), message="a line", actor_user_name="bob")])
    page = _page(lab, who, "open")
    assert _rows(lab, who, "open").json()["row_count"] == 1

    def take() -> None:
        if what == "source":
            path = f"/api/groups/{lab['gid']}/sources"
            res = lab["admin"].put(path, json={"source_ids": []}, headers=h)
        elif what == "names":
            res = lab["admin"].patch(f"/api/users/{uid}", json={"view_ai_people": False}, headers=h)
        elif what == "sql":
            res = lab["admin"].put("/api/settings/auditor-sql", json={"enabled": False}, headers=h)
        else:
            with app.state.meta.connect() as con:
                con.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
            return
        assert res.status_code < 300, res.text

    if when == "before":
        take()
    else:
        run = type(app.state.engine).run

        def then_taken_away(*args: Any, **more: Any) -> Any:
            got = run(*args, **more)
            if more.get("name") == "query.view":
                assert "a line" in str(got.rows)  # it was read, while they still could
                take()
            return got

        monkeypatch.setattr(type(app.state.engine), "run", then_taken_away)
    res = _rows(lab, who, "open")
    assert res.status_code in (401, 403), res.text
    assert "a line" not in res.text and "bob" not in res.text
    assert page.key.sources == ("lin_auth",)


def test_the_list_ends_with_its_page(lab: dict[str, Any]) -> None:
    pages = lab["app"].state.live_boards.pages
    _write(lab, [_event(END - timedelta(seconds=30))])
    with serving(lab) as client_of, client_of("ana") as ana:
        with ana.stream("GET", "/api/live/stream") as stream:
            lines = stream.iter_lines()
            next(line for line in lines if line.startswith("data:"))
            (page,) = pages
            assert _rows(lab, "ana", page).status_code == 200
        until(lambda: not pages)
    _page(lab, "ana", "another")
    assert _get(lab, "ana", "rows", page=page, start=(END - timedelta(seconds=5)).isoformat(),
                end=END.isoformat()).status_code == 409  # fmt: skip


def test_the_start_says_whether_the_access_is_the_same(lab: dict[str, Any]) -> None:
    keys = [
        live_tab.Key(sources, named, role)
        for sources in (None, (), ("lin_auth",), ("lin_auth", "win_dc"))
        for named in (True, False)
        for role in ("admin", "other")
    ]
    assert len({k.mark for k in keys}) == len(keys)
    assert (
        live_tab.key_for(["b", "a"], True, "analyst").mark
        == live_tab.key_for(["a", "b"], True, "auditor").mark
    )


def test_a_list_is_audited_once_not_at_every_read(lab: dict[str, Any]) -> None:
    def rows() -> list[dict[str, Any]]:
        return [a for a in audit(lab, "query.view") if a.get("view") == "live.rows"]

    for _ in range(3):
        assert _rows(lab, "ana").status_code == 200
    (one,) = rows()
    assert one["page"] == "p ana" and one["sources_in_scope"] == ["lin_auth"]
    _rows(lab, "ana", bad=True)  # another list
    _rows(lab, "ana")
    assert len(rows()) == 2
    # Outside what the page can play, a read never goes without its row.
    old = {"start": (END - timedelta(hours=9)).isoformat(),
           "end": (END - timedelta(hours=9) + timedelta(minutes=1)).isoformat()}  # fmt: skip
    for _ in range(2):
        assert _rows(lab, "ana", **old).status_code == 200
    assert len(rows()) == 4
    _page(lab, "bob", "b")
    _rows(lab, "bob", "b")
    assert len(rows()) == 5  # another person's list is another row


def test_leaving_the_page_writes_the_stop_row_and_ends_the_check(lab: dict[str, Any]) -> None:
    boards = lab["app"].state.live_boards

    def ended() -> bool:
        return bool(audit(lab, "live.stop")) and not boards.open

    with left_open(lab, "ana", "/api/live/stream", ended):
        assert len(boards.open) == 1
    assert audit(lab, "live.stop")[-1]["reason"] == "disconnect"


@pytest.mark.parametrize("year", ["0001-01-01", "9999-12-31"])
def test_a_time_at_the_end_of_the_calendar_is_refused(lab: dict[str, Any], year: str) -> None:
    span = {"start": f"{year}T00:00:00Z", "end": f"{year}T00:01:00Z"}
    assert _get(lab, "admin", "seconds", **span).status_code == 400
    assert _rows(lab, "admin", **span).status_code == 400


def _tries(minutes: int, ip: str, each: int = 1, **change: Any) -> list[dict[str, Any]]:
    """Failed sign-ins from `ip`, `each` in every one of the last `minutes`."""
    last = END - timedelta(seconds=30)
    row = {"actor_user_name": "root", "device_hostname": "bastion", "src_endpoint_ip": ip, **change}
    return [
        e for m in range(minutes) for e in _fail(last - timedelta(minutes=m), each, **row)
    ]  # fmt: skip


def test_an_attack_older_than_its_usual_is_still_called_out(lab: dict[str, Any]) -> None:
    rows = _tries(30, "203.0.113.24") + _tries(30, "203.0.113.31", actor_user_name="mallory")
    rows += _tries(30, "203.0.113.47", device_hostname="web-01")
    rows += _tries(12, "198.51.100.77", each=9)
    rows += _tries(9, "192.0.2.50", each=20)  # not for long enough
    rows += _tries(30, "10.20.6.70", each=5)  # inside: a wrong password in a script
    rows += _tries(30, "192.0.2.99", class_uid=4001)  # a firewall's denies never end
    _write(lab, _ids(rows))
    got = _summary(lab)["keep_failing"]
    assert got == {"more": False, "rows": [
        {"network": "198.51.100", "addresses": 1, "address": "198.51.100.77", "n": 108,
         "accepted": 0, "minutes": 12, "users": ["root"], "users_n": 1, "hosts": ["bastion"],
         "hosts_n": 1},
        {"network": "203.0.113", "addresses": 3, "address": None, "n": 90, "accepted": 0,
         "minutes": 30, "users": ["root", "mallory"], "users_n": 2,
         "hosts": ["bastion", "web-01"], "hosts_n": 2},
    ]}  # fmt: skip


def test_an_attacker_who_got_in_is_told_from_a_neighbour_who_signs_in(lab: dict[str, Any]) -> None:
    at = END - timedelta(minutes=3)
    rows = _tries(30, "203.0.113.24")
    rows += [_event(at, src_endpoint_ip="203.0.113.200") for _ in range(4)]  # never failed
    _write(lab, _ids(rows))
    assert _summary(lab)["keep_failing"]["rows"][0]["accepted"] == 0
    _write(lab, _ids([_event(at, src_endpoint_ip="203.0.113.24")]))
    assert _summary(lab)["keep_failing"]["rows"][0]["accepted"] == 1


def test_who_keeps_failing_names_no_user_without_view_people(lab: dict[str, Any]) -> None:
    _write(lab, _ids(_tries(30, "203.0.113.24", actor_user_name="bob")))
    (one,) = _summary(lab, UNNAMED)["keep_failing"]["rows"]
    assert (one["users"], one["users_n"], one["hosts"]) == ([], 0, ["bastion"])


def test_the_rows_of_a_network_and_of_the_high_ones(lab: dict[str, Any]) -> None:
    at = END - timedelta(seconds=30)
    ips = ["10.20.3.24", "10.20.3.31", "10.20.33.3", "2001:db8::7"]
    rows = [_event(at, src_endpoint_ip=ip) for ip in ips]
    rows += [_event(at, src_endpoint_ip="192.0.2.1", severity_id=s) for s in (3, 4, 5)]
    _write(lab, _ids(rows))

    def listed(**more: Any) -> list[str]:
        got = _rows(lab, "admin", **more).json()
        return sorted(r[got["columns"].index("src_endpoint_ip")] for r in got["rows"])

    assert listed(column="network", value=["10.20.3"]) == ips[:2]
    assert listed(column="network", value=["2001:db8::7"]) == ["2001:db8::7"]
    assert listed(high=True) == ["192.0.2.1"] * 2
