"""The Live page (ADR-0059): its shared stream, the seconds of a replay, and the
rows of what was clicked. Router only; the check is `search/live_tab.py`."""

import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from app.ai.people_view import can_view_people
from app.api.access import CurrentUser, SqlUser, access_now, audit
from app.api.app_rows import _fill, _rows
from app.api.live import _sse
from app.api.query import QueryResponse
from app.auth.users import User
from app.core import clock
from app.core.errors import ParamInvalidError
from app.core.times import UtcDateTime
from app.engine.sqltext import lit
from app.engine.views import permitted_sources
from app.search import flow, live_tab
from app.search import live as lv

router = APIRouter(tags=["dashboards"])
MAX_VALUE = 500
Value = Annotated[str, Query(max_length=MAX_VALUE)]


class PickedRows(QueryResponse):
    # The same events for Logs, and the range to read them in: wider than the minute, since
    # Logs goes by an event's own time and a late one is drawn when it arrived.
    drill: str
    reads_from: datetime
    reads_to: datetime


async def _key(request: Request, user: User) -> live_tab.Key:
    allowed = await run_in_threadpool(permitted_sources, request.app.state.meta, user)
    return _key_of(user, allowed)


def _key_of(user: User, allowed: list[str] | None) -> live_tab.Key:
    return live_tab.key_for(allowed, can_view_people(user), user.role)


def _scope(key: live_tab.Key) -> str | list[str]:
    return "all" if key.sources is None else list(key.sources)


class PageStream(StreamingResponse):
    """A Live page's answer. `release` runs when it is over however it ends, also when the
    page was left before the first byte."""

    def __init__(self, content: AsyncIterator[bytes], release: Callable[[], None]) -> None:
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release()


@router.get("/live/stream")
async def stream(request: Request, user: CurrentUser) -> StreamingResponse:
    """The Live page's server-sent events: `start`, `counts` (events per second by source,
    what happened, and who), `summary` (the last 30 minutes, every 10 s), and `end`. Every
    source the caller can read; viewers with the same access share one check every 2
    seconds. No time limit: it ends when the page is left, the sign-in ends, or the caller's
    access changes. One person may have 5 open (`server.live_per_user`), their live searches
    on Logs counted with them; one more is refused with 409. Audited `live.start` and
    `live.stop`."""
    key = await _key(request, user)
    boards: live_tab.Boards = request.app.state.live_boards
    detail: dict[str, object] = {"sources_in_scope": _scope(key), "names_shown": key.named}
    places: lv.LiveRegistry = request.app.state.live
    places.enter_page(user.user_id)
    try:
        await audit(request, user, "live.start", detail)
    except BaseException:
        places.leave_page(user.user_id)
        raise

    async def body() -> AsyncIterator[bytes]:
        began, seen, reason = time.monotonic(), 0, "disconnect"
        board = boards.join(key)
        try:
            yield _sse("start", {"now": clock.now().isoformat(),
                                 "behind_s": flow.BEHIND.total_seconds()})  # fmt: skip
            while not await request.is_disconnected():
                now = await access_now(request, sql=False)
                if now is None or _key_of(*now) != key:
                    reason = "access changed"
                    yield _sse("end", {"reason": "access", "message": lv.MSG_ACCESS})
                    return
                if boards.stopping:
                    reason = "server stopping"
                    yield _sse("end", {"reason": "restart", "message": "The server is restarting"})
                    return
                if board.error is not None:
                    reason = "error"
                    yield _sse("end", {"reason": "error", "message": board.error})
                    return
                seen, seconds, later = board.since(seen)
                # In one piece: access is read again before anything else is sent.
                out = _sse("counts", {"seconds": seconds}) if seconds else b""
                if later is not None:
                    out += _sse("summary", later)
                yield out or b": ping\n\n"
                # A check that failed sends nothing, not even a ping: a page that hears
                # nothing for long says so and connects again.
                async with board.ticked:
                    while board.seq == seen and board.error is None and not boards.stopping:
                        await board.ticked.wait()
        finally:
            boards.leave(board)
            await audit(request, user, "live.stop", {
                **detail, "reason": reason, "duration_s": round(time.monotonic() - began),
            })  # fmt: skip

    return PageStream(body(), lambda: places.leave_page(user.user_id))


@router.get("/live/seconds")
async def seconds(
    request: Request, user: CurrentUser, start: UtcDateTime, end: UtcDateTime
) -> dict[str, list[dict[str, Any]]]:
    """Up to 3 minutes of the last 30 as `counts`, to play them again. Audited
    `live.replay`."""
    key = await _key(request, user)
    people = await run_in_threadpool(request.app.state.identities.load)
    found = await run_in_threadpool(
        live_tab.replay, request.app.state.engine, key, start, end, clock.now(), people
    )
    await audit(request, user, "live.replay", {
        "start": start.isoformat(), "end": end.isoformat(),
        "sources_in_scope": _scope(key), "names_shown": key.named,
    })  # fmt: skip
    return {"seconds": found}


@router.get("/live/rows")
async def rows(
    request: Request,
    user: SqlUser,
    column: Literal["source", "kind", "who", "address"],
    value: Annotated[list[Value], Query(max_length=20)],
    start: UtcDateTime,
    end: UtcDateTime,
    rest: bool = False,
    bad: bool = False,
    source: Value | None = None,
) -> PickedRows:
    """The newest 50 events of what was clicked in the picture, for someone who may search
    Logs: `value` is the row (a who as "person alice"), or with `rest` the rows it is none
    of; `bad` keeps failed and denied ones, `source` one source."""
    if not timedelta(0) < end - start <= live_tab.REPLAY_MAX:
        raise ParamInvalidError("Up to 3 minutes at once")
    named = can_view_people(user)
    where = live_tab.pick_where(column, value, rest, named)
    if bad:
        where += f"\n  AND {flow.columns(True)['_live_out']} IN ('failed', 'denied')"
    if source is not None:
        where += f"\n  AND source_id = {lit(source)}"
    sql = _fill(live_tab.rows_sql(where, named), start, end)
    try:
        since, until = start - lv.LOOKBACK, end + timedelta(days=1)
    except OverflowError as exc:
        raise ParamInvalidError("No such time") from exc
    newest = f"{sql}\nLIMIT {live_tab.ROWS_LISTED}"
    got = await _rows(request, user, newest, "live.rows", since, until)
    return PickedRows(**dict(got), drill=sql, reads_from=since, reads_to=until)
