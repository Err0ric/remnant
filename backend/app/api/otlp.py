"""OTLP/HTTP JSON receiver routes (ADR-0015 row 3). Router only.

`POST /api/otlp/v1/logs` and `/api/otlp/v1/metrics` take standard OTLP JSON with
`Authorization: Bearer <ingest token>`. The token names one OTLP source and can only
write to it; there is no session, cookie, or CSRF involved. Exporters point at
`OTEL_EXPORTER_OTLP_ENDPOINT=https://<host>/api/otlp` with protocol `http/json`.
"""

import threading
import time
from collections import deque
from collections.abc import Iterator
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.api.access import client_ip
from app.auth.service import AuthService
from app.core.errors import (
    AppError,
    AuthRequiredError,
    PayloadTooLargeError,
    RateLimitedError,
    UnsupportedMediaError,
)
from app.ingest.otlp import (
    MAX_BODY,
    NativeLine,
    Spool,
    SpoolFullError,
    decode_body,
    lines,
    log_records,
    metric_records,
)
from app.ingest.otlp_tokens import Match, OtlpTokens
from app.ingest.sources import SourceConfig, SourceStore

router = APIRouter(tags=["otlp"])
log = structlog.get_logger()

PER_MINUTE = 1200  # requests per source; Claude Code sends logs every 5 s per user
_MAX_COMPRESSED = MAX_BODY  # a compressed body larger than the cap is refused unread


class RateLimiter:
    """At most `per_minute` requests a minute per key (a source here, a token for the
    browser receiver)."""

    def __init__(self, per_minute: int = PER_MINUTE, what: str = "source") -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._per_minute = per_minute
        self._what = what

    def check(self, key: str, now: float) -> None:
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self._per_minute:
                raise RateLimitedError(f"Too many requests for this {self._what}", 10)
            q.append(now)


_limiter = RateLimiter()
REFUSED = {
    "token": "Refused: unknown token",
    "revoked": "Refused: the token was revoked",
    "disabled": "Refused: its source is turned off or was removed",
    "receiver": "Refused: this token is for another receiver",
}


def source_for(request: Request, kind: str = "otlp") -> tuple[SourceConfig, Match]:
    """The enabled source of this `kind` the bearer token names. Only the Authorization
    header is read: never a cookie or session."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    store: SourceStore = request.app.state.sources
    tokens: OtlpTokens = request.app.state.otlp_tokens
    match = tokens.match(token) if scheme.lower() == "bearer" else None
    found = [s for s in store.list() if match and s.source_id == match.source_id]
    reason = (
        "token" if match is None
        else "revoked" if match.revoked
        else "disabled" if not found or not found[0].enabled
        else "receiver" if found[0].kind != kind
        else None
    )  # fmt: skip
    if reason is not None or match is None:
        # Never the token: its id when it is one of ours, else its first 8 characters
        # when it has our shape, so repeated refusals from one address are searchable.
        prefix = token[:8] if token.startswith("rmt_") and not match else None
        tid = match.token_id if match else None
        log.warning(
            "otlp.refused",
            reason=reason,
            receiver=kind,
            client=client_ip(request),
            token_id=tid,
            token_prefix=prefix,
        )
        tokens.failed(
            match,
            token[:8] if token.startswith("rmt_") else None,
            client_ip(request) or "",
            REFUSED[reason or "token"],
            kind,
        )
        request.app.state.server_events.refused(
            "otlp_token", client_ip(request), reason=reason, token_id=tid, token_prefix=prefix
        )
        raise AuthRequiredError("Send the source's ingest token as a bearer token")
    return found[0], match


def _hosts(payload: Any) -> set[str]:
    """host.name of each resource in an OTLP body (at most 20), for the token's devices."""
    out: set[str] = set()
    for key in ("resourceLogs", "resourceMetrics"):
        for res in (payload.get(key) or []) if isinstance(payload, dict) else []:
            attrs = ((res or {}).get("resource") or {}).get("attributes") or []
            for a in attrs if isinstance(attrs, list) else []:
                if isinstance(a, dict) and a.get("key") == "host.name":
                    v = (a.get("value") or {}).get("stringValue")
                    if isinstance(v, str) and v:
                        out.add(v[:200])
            if len(out) >= 20:
                return out
    return out


async def _body(request: Request) -> Any:
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype in ("application/x-protobuf", "application/protobuf"):
        raise UnsupportedMediaError(
            "Use OTLP over HTTP with JSON: set OTEL_EXPORTER_OTLP_PROTOCOL=http/json"
        )
    if ctype != "application/json":
        raise UnsupportedMediaError("Send OTLP JSON (Content-Type: application/json)")
    raw = await read_capped(request, _MAX_COMPRESSED)
    return decode_body(raw, request.headers.get("content-encoding"))


async def read_capped(request: Request, limit: int) -> bytes:
    """The body as sent, refused unread when it declares more than `limit` bytes and
    refused as soon as more arrive."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise PayloadTooLargeError("The request is too large")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise PayloadTooLargeError("The request is too large")
    return bytes(raw)


async def _accept(
    request: Request, records: Iterator[dict[str, Any] | NativeLine], source: SourceConfig
) -> JSONResponse:
    spool: Spool = request.app.state.otlp_spool
    auth: AuthService = request.app.state.auth
    chunk = lines(records)
    try:
        await run_in_threadpool(spool.append, source.source_id, chunk, auth.clock())
    except SpoolFullError as exc:
        raise RateLimitedError("This source has a backlog; try again shortly", 60) from exc
    # OTLP success: an empty ExportLogsServiceResponse / ExportMetricsServiceResponse.
    return JSONResponse({})


async def _receive(request: Request, kind: str) -> JSONResponse:
    source, match = await run_in_threadpool(source_for, request)
    tokens: OtlpTokens = request.app.state.otlp_tokens
    try:
        _limiter.check(source.source_id, time.monotonic())
        payload = await _body(request)
        await run_in_threadpool(tokens.seen, match, _hosts(payload))
        records = (
            log_records(payload, source.otlp_keep_content)
            if kind == "logs"
            else metric_records(payload)
        )
        return await _accept(request, records, source)
    except AppError as exc:
        # The token was good but the request was not (D170): why, for Settings > Claude
        # plugins. A bad payload, a full backlog, or too many requests.
        await run_in_threadpool(
            tokens.failed, match, None, client_ip(request) or "", f"Refused: {exc}"[:200]
        )
        raise


@router.post("/otlp/v1/logs")
async def otlp_logs(request: Request) -> JSONResponse:
    return await _receive(request, "logs")


@router.post("/otlp/v1/metrics")
async def otlp_metrics(request: Request) -> JSONResponse:
    return await _receive(request, "metrics")
