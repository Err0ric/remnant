"""Who is calling, and may they? (ADR-0001, CLAUDE.md rules 13 and 14)

Modes: `setup` (no accounts yet, on any bind: everything but setup is closed, D245),
`login` (accounts exist: a session cookie or a CLI bearer token is required on every
protected route). There is no mode without sign-in.
Cookie-authenticated writes also need the session's CSRF token in X-CSRF-Token.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated

import anyio
from fastapi import Depends, Request
from starlette.concurrency import run_in_threadpool

from app.ai.people_view import can_view_people
from app.auth import auditor_sql
from app.auth.service import AuthService
from app.auth.sessions import SessionInfo, csrf_matches
from app.auth.users import Role, User
from app.core import clock
from app.core.errors import (
    AuthRequiredError,
    CsrfError,
    ForbiddenError,
    InteractiveRequiredError,
    SetupRequiredError,
)
from app.engine.views import covers, permitted_sources
from app.meta.audit import Outcome

SESSION_COOKIE = "session"
CSRF_HEADER = "X-CSRF-Token"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def presented_token(request: Request) -> tuple[str | None, bool]:
    """The session token and whether it came from a cookie (as opposed to a bearer header)."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and value:
        return value.strip(), False
    return request.cookies.get(SESSION_COOKIE), True


def resolve_session(request: Request) -> tuple[SessionInfo, User, bool] | None:
    """The caller's live session, or None. Browser sessions are accepted only from the
    cookie and CLI tokens only from the Authorization header, so a stolen CLI token
    cannot pose as a browser session (and gain its CSRF token) or the reverse."""
    auth: AuthService = request.app.state.auth
    token, from_cookie = presented_token(request)
    info = auth.sessions.resolve(token, auth.clock()) if token else None
    if info is None or (info.kind == "browser") != from_cookie:
        return None
    user = auth.users.get(info.user_id)
    if user is None or user.disabled:
        return None
    return info, user, from_cookie


# Sign-in checks run on their own few threads, never the shared request pool (owner,
# 2026-11-03: at the UTC day rollover every pool thread was waiting on a query slot, and a
# request that only needed its session checked waited 13 s; D193). The work is a SQLite
# read or two, so a handful of threads is plenty.
AUTH_THREADS = 8
_auth_limiter: anyio.CapacityLimiter | None = None


def _limiter() -> anyio.CapacityLimiter:
    global _auth_limiter
    if _auth_limiter is None:
        _auth_limiter = anyio.CapacityLimiter(AUTH_THREADS)
    return _auth_limiter


async def _off_pool(fn: Callable[[Request], User], request: Request) -> User:
    return await anyio.to_thread.run_sync(fn, request, limiter=_limiter())


def _current_user(request: Request) -> User:
    auth: AuthService = request.app.state.auth
    mode = auth.mode()
    if mode == "setup":
        raise SetupRequiredError(
            "Finish setup first: open the one-time link from the server log,"
            " or run app-admin setup-link on the server for a new one"
        )

    resolved = resolve_session(request)
    if resolved is None:
        token, from_cookie = presented_token(request)
        if token and not from_cookie:
            # A bearer token that is not a live API token (ADR-0040): never the token.
            request.app.state.server_events.refused(
                "api_token", client_ip(request), token_prefix=token[:8]
            )
        raise AuthRequiredError("Sign in to continue")
    info, user, from_cookie = resolved
    if from_cookie and request.method not in _SAFE_METHODS:
        if not csrf_matches(info.csrf_token, request.headers.get(CSRF_HEADER)):
            auth.audit.write(
                "auth.csrf_failed",
                "denied",
                user.user_id,
                client_ip(request),
                {"method": request.method, "path": request.url.path},
            )
            raise CsrfError("Missing or wrong CSRF token")
    request.state.user = user
    request.state.via = "cookie" if from_cookie else "bearer"
    request.state.token_id = info.token_id
    return user


async def current_user(request: Request) -> User:
    """Who is calling (see the module docstring), checked on the sign-in threads."""
    return await _off_pool(_current_user, request)


def _access_now(request: Request, sql: bool) -> tuple[User, list[str] | None] | None:
    try:
        user = _current_user(request)
    except AuthRequiredError:
        return None
    return _reads(request, user, sql)


def _reads(request: Request, user: User, sql: bool) -> tuple[User, list[str] | None] | None:
    meta = request.app.state.meta
    if sql and user.role == "auditor" and not auditor_sql.enabled(meta):
        return None
    return user, permitted_sources(meta, user)


def _account_now(request: Request, user_id: str) -> tuple[User, list[str] | None] | None:
    user = request.app.state.auth.users.get(user_id)
    return None if user is None or user.disabled else _reads(request, user, True)


async def access_now(request: Request, sql: bool) -> tuple[User, list[str] | None] | None:
    """Who a stream that is still open belongs to now, and the sources they may read (None:
    every source). None once they signed out, the session ended, the account was disabled,
    or (`sql`) an Auditor may no longer run SQL. One read on the sign-in threads, so no wait
    for a query slot stands between it and what is sent on its word."""
    return await anyio.to_thread.run_sync(_access_now, request, sql, limiter=_limiter())


async def still_may(request: Request, held: list[str] | None, job_of: str | None = None) -> User:
    """The caller as they are now, right before they are given what took a while to make (a
    model's words, a batch of queries), or before its next step: refused once they may not
    run SQL here or no longer read every source they could (`held`) when it began. A job
    (`job_of`, its asker) goes by the account alone: it outlives the sign-in (D269)."""
    if job_of is None:
        now_may = await access_now(request, sql=True)
    else:  # a job has an event loop of its own, and `_limiter` wakes no other than the server's
        now_may = await anyio.to_thread.run_sync(_account_now, request, job_of)
    if now_may is None or not covers(now_may[1], held):
        raise ForbiddenError("Your access changed while this was running. Ask again.")
    return now_may[0]


def _interactive_user(request: Request) -> User:
    user = _current_user(request)
    if getattr(request.state, "via", None) == "bearer":
        raise InteractiveRequiredError("Sign in to the web interface to manage tokens")
    return user


async def interactive_user(request: Request) -> User:
    """A person at a browser, not an API token: a stolen token cannot mint new tokens."""
    return await _off_pool(_interactive_user, request)


def require_role(*roles: Role) -> Callable[[Request], Awaitable[User]]:
    def _check(request: Request) -> User:
        user = _current_user(request)
        if user.role not in roles:
            auth: AuthService = request.app.state.auth
            auth.audit.write(
                "access.denied",
                "denied",
                user.user_id,
                client_ip(request),
                {"method": request.method, "path": request.url.path, "role": user.role},
            )
            raise ForbiddenError("Your role does not allow this action")
        return user

    async def check(request: Request) -> User:
        return await _off_pool(_check, request)

    setattr(check, "roles", roles)  # noqa: B010  # read from the route table: `masks_ai_people`
    return check


NEEDS_AI_PEOPLE = "Needs View people in AI usage"


async def masks_ai_people() -> None:
    """On a route (`dependencies=[MasksAiPeople]`): its answers hold people from AI usage,
    and it masks them, or refuses, for a caller without View people in AI usage (ADR-0029
    G2, D242). It runs nothing. The route table carries it, so the guard's routes are the
    app's own: `test_ai_people_masking.py` walks the table, proves each route that has it,
    and asks every other route a caller without the permission can reach."""


MasksAiPeople = Depends(masks_ai_people)


def require_ai_people(request: Request, user: User) -> None:
    """A person asked for on an AI surface (a person's AI activity, a `person` filter) by a
    caller without View people in AI usage: 403, audited `access.denied`, before any query,
    so names cannot be probed (D242). Blocking: call it through the thread pool."""
    if can_view_people(user):
        return
    auth: AuthService = request.app.state.auth
    auth.audit.write(
        "access.denied",
        "denied",
        user.user_id,
        client_ip(request),
        {"method": request.method, "path": request.url.path, "reason": "view_ai_people"},
    )
    raise ForbiddenError(NEEDS_AI_PEOPLE)


def _sql_user(request: Request) -> User:
    user = _current_user(request)
    try:
        auditor_sql.check(request.app.state.meta, user)
    except ForbiddenError:
        auth: AuthService = request.app.state.auth
        auth.audit.write(
            "access.denied",
            "denied",
            user.user_id,
            client_ip(request),
            {"method": request.method, "path": request.url.path, "reason": "auditor_sql_off"},
        )
        raise
    return user


async def sql_user(request: Request) -> User:
    """Someone who may run SQL: anyone but an Auditor, and an Auditor only while an admin
    has turned on the setting that grants it (D220). Scope is still the caller's own."""
    return await _off_pool(_sql_user, request)


def now(request: Request) -> datetime:
    """The app's "now" for read endpoints (`app.core.clock`), so a test can pin it next to
    its event dates and give the same result on any day."""
    return clock.now()


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def audit(
    request: Request,
    user: User,
    action: str,
    detail: dict[str, object],
    outcome: Outcome = "success",
) -> None:
    """One audit row for what this caller did (CLAUDE.md rule 14), off the event loop. It is
    written also when the caller has just left, which cancels a stream where it stands."""
    auth: AuthService = request.app.state.auth
    with anyio.CancelScope(shield=True):
        await run_in_threadpool(
            auth.audit.write, action, outcome, user.user_id, client_ip(request), detail
        )


CurrentUser = Annotated[User, Depends(current_user)]
InteractiveUser = Annotated[User, Depends(interactive_user)]
AdminUser = Annotated[User, Depends(require_role("admin"))]
AnalystUser = Annotated[User, Depends(require_role("admin", "analyst"))]  # or an admin
SqlUser = Annotated[User, Depends(sql_user)]
