"""Live mode (ADR-0036): a server-sent event stream that follows one row query. Router only.

Events: `start` (stream id, since), `rows` (columns, rows, cursor), `lag` (per source,
every 10 s), `counts` (events per second for Flow, ADR-0059), `notice` (a message), `end`
(reason). A dropped connection is a stop."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.ai.people_view import can_view_people
from app.api.access import AdminUser, CurrentUser, SqlUser, access_now, audit
from app.core import clock
from app.core.errors import AppError, NotFoundError
from app.core.times import UtcDateTime, utc
from app.engine.duckdb import QueryEngine
from app.engine.views import permitted_sources, scope_sources
from app.search import flow
from app.search import live as lv

router = APIRouter(tags=["search"])
MAX_SQL = 20_000


class StreamOut(BaseModel):
    stream_id: str
    client: str
    started_at: str
    label: str


class LimitIn(BaseModel):
    minutes: int = Field(ge=1, le=24 * 60)


class LimitOut(BaseModel):
    minutes: int


def _reg(request: Request) -> lv.LiveRegistry:
    r: lv.LiveRegistry = request.app.state.live
    return r


def _sse(event: str, data: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n".encode()


def _narrowed(start: list[str] | None, now: list[str] | None) -> bool:
    """Access shrank since the start: an admin is no longer one, or a source went away."""
    if start is None:
        return now is not None
    return now is not None and not set(start) <= set(now)


@router.get("/search/live")
async def live(
    request: Request,
    user: SqlUser,
    q: Annotated[str, Query(min_length=1, max_length=MAX_SQL)],
    client: lv.Client = "browser",
    sources: Annotated[list[str] | None, Query(max_length=200)] = None,
    since: UtcDateTime | None = None,
    after: Annotated[list[str] | None, Query(max_length=1000)] = None,
    fill_minutes: Annotated[int, Query(ge=0, le=60)] = 0,
    counts: bool = False,
    window: Annotated[str | None, Query(max_length=64)] = None,
) -> StreamingResponse:
    """Follow new rows of `q` (row queries only). With `since` (Resume), first sends what
    arrived after it, up to 1,000 rows, newest kept; without it, `fill_minutes` starts that
    many minutes back so the table is not empty while slow sources catch up. With `counts`
    (Flow, ADR-0059) each check also sends exact counts per second, and a flood no longer
    stops the stream: the table gets the newest rows and the counts go on. Audited
    `search.live_start` and `search.live_stop`. One person may have 2 open, and 5 together with
    their Live pages (`server.live_per_user`); one more is refused with 409. `window` names
    the browser window or terminal: the search it had before is stopped and gives its place."""
    sql = lv.live_sql(q)  # refuses non-row queries before anything starts
    named = can_view_people(user)
    tags_of = flow.columns(named) if counts else {}
    newest_sql = lv.live_sql(q, newest=True, tags=tags_of)
    meta = request.app.state.meta
    engine: QueryEngine = request.app.state.engine
    reg = _reg(request)
    allowed = await run_in_threadpool(permitted_sources, meta, user)
    scope = scope_sources(allowed, sources)
    now = clock.now()
    stream = reg.open(user.user_id, client, now, window)
    resumed = since is not None
    start = now - timedelta(minutes=fill_minutes)
    cursor = lv.Cursor(
        utc(since) if since else start,
        set(after or []),
    )
    looks_back = resumed or fill_minutes > 0
    counter = None
    if counts:
        begin = (now - flow.BEHIND - flow.WINDOW).replace(microsecond=0)
        counter = flow.FlowCounter(flow.flow_sql(q, named), begin, user.role)
    kinds = {s.source_id: s.kind or "file" for s in request.app.state.sources.list()}
    # The partitions a poll reads start a day before the stream, or before the cursor it
    # resumes from (a CLI follow after `tail -n`), whichever is earlier.
    reads_from = min(now, cursor.t)
    try:
        await audit(
            request,
            user,
            "search.live_start",
            {
                "stream_id": stream.stream_id,
                "sql_sha256": lv.sql_hash(q),
                "sql": q[:4000],
                "client": client,
                "resumed": resumed,
                "filled_minutes": 0 if resumed else fill_minutes,
                "sources_in_scope": "all" if scope is None else scope,
                **({"counts": True, "names_shown": named} if counts else {}),
            },
        )
    except BaseException:
        reg.close(stream.stream_id)
        raise

    async def body() -> AsyncIterator[bytes]:
        began = time.monotonic()
        limit = reg.limit_s()
        sent = 0
        reason = "disconnect"  # cut off here when the caller leaves
        last_lag = -lv.LAG_EVERY_S
        first = True
        flooded = False
        try:
            yield _sse("start", {"stream_id": stream.stream_id, "since": cursor.t.isoformat(),
                                 "limit_s": limit, "poll_s": reg.poll_s,
                                 "now": clock.now().isoformat(),
                                 "behind_s": flow.BEHIND.total_seconds()})  # fmt: skip
            while True:
                if stream.stop.is_set():
                    reason = "user"
                    yield _sse("end", {"reason": "stopped", "message": "Stopped."})
                    return
                if await request.is_disconnected():
                    reason = "disconnect"
                    return
                if time.monotonic() - began >= limit:
                    reason = "time limit"
                    text = lv.MSG_LIMIT.format(minutes=round(limit / 60))
                    yield _sse("end", {"reason": "time_limit", "message": text})
                    return
                out: list[bytes] = []  # what this check found, sent together below
                over: tuple[str, str, str] | None = None  # or why the stream ends with it
                try:
                    # The first look back, and any check with Flow on, shows the newest rows
                    # when there are too many; otherwise a flood stops the stream (row 5).
                    keep = lv.STOP_ROWS if first and looks_back else lv.PUSH_ROWS
                    newest = keep if counts or (first and looks_back) else None
                    got = await run_in_threadpool(
                        lv.poll, engine, sql if newest is None else newest_sql,
                        scope, cursor, reads_from, newest, 0 if newest is None else len(tags_of),
                    )  # fmt: skip
                    if got.too_many and first and looks_back:
                        text = lv.MSG_BACKFILL if resumed else lv.MSG_FILL
                        out.append(_sse("notice", {"message": text}))
                    elif got.too_many and counts and not flooded:
                        flooded = True
                        out.append(_sse("notice", {"message": lv.MSG_FLOOD}))
                    if counter is not None:
                        people = await run_in_threadpool(request.app.state.identities.load)
                        seconds = await run_in_threadpool(
                            counter.check, engine, scope, clock.now(), people
                        )
                        tags = flow.groups(got.tags, people, user.role)
                        if seconds:
                            out.append(_sse("counts", {"seconds": seconds}))
                    if got.too_many and newest is None:
                        text = lv.MSG_TOO_MANY.format(secs=reg.poll_s)
                        over = ("too many rows", "too_many", text)
                    elif got.rows:
                        keys = {} if counter is None else {
                            "groups": [{"t": t.isoformat(), **g} for t, g in tags]
                        }  # fmt: skip
                        mark = {"t": cursor.t.isoformat(), "ids": sorted(cursor.ids)[:1000]}
                        rows = {"columns": got.columns, "rows": got.rows, "cursor": mark, **keys}
                        out.append(_sse("rows", rows))
                    else:
                        out.append(b": ping\n\n")
                    first = False
                    if time.monotonic() - last_lag >= lv.LAG_EVERY_S:
                        last_lag = time.monotonic()
                        sources_lag = await run_in_threadpool(
                            lv.lag, engine, scope, kinds, clock.now()
                        )
                        out.append(_sse("lag", {"sources": sources_lag}))
                except AppError as exc:
                    over = ("error", "error", str(exc)[:300])
                # The sign-in and account as they are now, not as when the stream began (row 8):
                # read after the check, so nothing it found, nor an error that may quote a value,
                # goes out once access is gone.
                now_may = await access_now(request, sql=True)
                unnamed = counts and named and not (now_may and can_view_people(now_may[0]))
                if now_may is None or unnamed or _narrowed(allowed, now_may[1]):
                    reason = "access changed"
                    yield _sse("end", {"reason": "access", "message": lv.MSG_ACCESS})
                    return
                if over is not None:
                    reason = over[0]
                    yield _sse("end", {"reason": over[1], "message": over[2]})
                    return
                sent += len(got.rows)
                yield b"".join(out)
                await asyncio.sleep(reg.poll_s)
        finally:
            reg.close(stream.stream_id)
            await audit(
                request,
                user,
                "search.live_stop",
                {
                    "stream_id": stream.stream_id,
                    "reason": reason,
                    "duration_s": round(time.monotonic() - began),
                    "events_sent": sent,
                    **({"events_counted": counter.counted} if counter else {}),
                },
            )

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/search/live/streams")
async def my_streams(request: Request, user: CurrentUser) -> list[StreamOut]:
    """The caller's open live streams, browser, CLI, and TUI together (row 5)."""
    return [
        StreamOut(
            stream_id=s.stream_id,
            client=s.client,
            started_at=s.started_at.isoformat(),
            label=s.describe(),
        )
        for s in _reg(request).mine(user.user_id)
    ]


@router.delete("/search/live/streams/{stream_id}", status_code=status.HTTP_204_NO_CONTENT)
async def stop_stream(stream_id: str, request: Request, user: CurrentUser) -> Response:
    """Stop one of the caller's streams; it ends at its next poll."""
    if not _reg(request).stop(user.user_id, stream_id):
        raise NotFoundError("No such live search")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/settings/live")
async def get_limit(request: Request, user: CurrentUser) -> LimitOut:
    return LimitOut(minutes=await run_in_threadpool(lv.limit_minutes, request.app.state.meta))


@router.put("/settings/live")
async def put_limit(body: LimitIn, request: Request, user: AdminUser) -> LimitOut:
    """The live time limit for every role (row 5). Audited `settings.live_limit`."""
    meta = request.app.state.meta
    before = await run_in_threadpool(lv.limit_minutes, meta)
    after = await run_in_threadpool(lv.set_limit_minutes, meta, body.minutes, user.user_id)
    await audit(request, user, "settings.live_limit", {"from": before, "to": after})
    return LimitOut(minutes=after)
