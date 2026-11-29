"""The browser extension's receiver (ADR-0056 row 5, D286), on its own path.

`POST /browser/v1/events` takes JSON (`app.ingest.browser`) with `Authorization: Bearer
<token>` of an enabled browser source: one named token per device, revoked alone, with its
last use and refusals recorded (D127). No cookie or session is ever read, so no request
rides a person's sign-in and the CSRF check does not apply. CORS is answered for the
extension's own origin only (`browser.extension_ids`), and a request with any other Origin
is refused. The cross-origin check in `api/middleware.py` stays as it is for every other
path: `BrowserMount` sends this path past it, to the same host check and its own rule.
"""

import time
from collections.abc import Callable, Mapping

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.access import client_ip
from app.api.middleware import HostOriginMiddleware
from app.api.otlp import RateLimiter, read_capped, source_for
from app.core.errors import AppError, RateLimitedError, UnsupportedMediaError
from app.core.ids import BROWSER_PREFIX
from app.ingest.browser import MAX_FUTURE, line, parse
from app.ingest.otlp import Spool, SpoolFullError, decompress
from app.ingest.otlp_tokens import OtlpTokens

PATH = "/browser/v1/events"
MAX_BODY = 64 * 1024  # bytes, as sent and once decompressed
PER_MINUTE = 30  # requests per token; the extension sends every 5 minutes
_limiter = RateLimiter(PER_MINUTE, "token")
_PREFLIGHT = {
    "Access-Control-Allow-Methods": "POST",
    "Access-Control-Allow-Headers": "authorization, content-type, content-encoding",
    "Access-Control-Max-Age": "600",
}


async def receive_batch(request: Request) -> JSONResponse:
    source, match = await run_in_threadpool(source_for, request, "browser")
    tokens: OtlpTokens = request.app.state.otlp_tokens
    client = client_ip(request)
    try:
        _limiter.check(match.token_id, time.monotonic())
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise UnsupportedMediaError("Send JSON (Content-Type: application/json)")
        raw = await read_capped(request, MAX_BODY)
        batch = parse(decompress(raw, request.headers.get("content-encoding"), MAX_BODY))
        now = request.app.state.auth.clock()
        kept = [r for r in batch.records if r.latest() <= now + MAX_FUTURE]
        await run_in_threadpool(tokens.seen, match, {r.device for r in kept if r.device})
        spool: Spool = request.app.state.browser_spool
        chunk = [line(r, client, match.token_id) for r in kept]
        try:
            await run_in_threadpool(spool.append, source.source_id, chunk, now)
        except SpoolFullError as exc:
            raise RateLimitedError("This source has a backlog; try again shortly", 60) from exc
    except AppError as exc:
        reason = f"Refused: {exc}"[:200]
        await run_in_threadpool(tokens.failed, match, None, client or "", reason)
        raise
    late = len(batch.records) - len(kept)
    if late:
        reason = f"Refused {late} records dated more than a day ahead"
        await run_in_threadpool(tokens.failed, match, None, client or "", reason)
    return JSONResponse({"accepted": len(kept), "refused": late})


def _error(
    status: int, detail: str, code: str, headers: Mapping[str, str] | None = None
) -> Response:
    return JSONResponse({"detail": detail, "code": code}, status_code=status, headers=headers)


class _Receiver:
    def __init__(self, errors: Mapping[type[Exception], tuple[int, str]]) -> None:
        self._errors = errors

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        response: Response
        if scope["path"] != PATH:
            response = _error(404, "Not found", "not_found")
        elif request.method == "OPTIONS":
            response = Response(status_code=204, headers=_PREFLIGHT)
        elif request.method != "POST":
            response = _error(405, "Use POST", "method_not_allowed", {"Allow": "POST, OPTIONS"})
        else:
            try:
                response = await receive_batch(request)
            except AppError as exc:
                status, code = self._errors.get(type(exc), (400, "bad_request"))
                retry = exc.retry_after_s if isinstance(exc, RateLimitedError) else None
                headers = {"Retry-After": str(retry)} if retry else None
                response = _error(status, str(exc), code, headers)
        await response(scope, receive, send)


class BrowserMount:
    """Sends `/browser/v1/` to the receiver; everything else goes on to `app` unchanged.

    Added between the security headers and the host and origin check in `main.py`. The
    receiver gets the app's own host check (DNS rebinding), unchanged; its Origin is
    checked here first, exactly against the extension's origins, and then removed, so the
    same-origin rule (meant for the signed-in app) does not refuse the extension.
    """

    def __init__(
        self,
        app: ASGIApp,
        loopback: bool,
        extra_hosts: list[str],
        extension_ids: list[str],
        errors: Mapping[type[Exception], tuple[int, str]],
        own_id: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._app = app
        self._origins = frozenset(f"chrome-extension://{i}" for i in extension_ids)
        self._own_id = own_id  # the extension this server builds and signs, once it has a key
        self._receiver = HostOriginMiddleware(_Receiver(errors), loopback, extra_hosts)

    def _own(self, origin: str) -> bool:
        own = self._own_id()
        return own is not None and origin == f"chrome-extension://{own}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(BROWSER_PREFIX):
            await self._app(scope, receive, send)
            return
        origin = Headers(scope=scope).get("origin")
        if origin is not None and origin not in self._origins and not self._own(origin):
            await _error(403, "Cross-origin request refused", "cross_origin")(scope, receive, send)
            return
        cors = (
            [(b"access-control-allow-origin", origin.encode()), (b"vary", b"Origin")]
            if origin
            else []
        )

        async def send_cors(message: Message) -> None:
            if cors and message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *cors]}
            await send(message)

        # No cookie goes further, so nothing below can read a session even by mistake.
        headers = [(k, v) for k, v in scope["headers"] if k not in (b"origin", b"cookie")]
        await self._receiver({**scope, "headers": headers}, receive, send_cors)
