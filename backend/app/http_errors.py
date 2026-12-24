"""Typed errors as HTTP answers: the status and code of each error, and the handlers
that write them (never an ad hoc error body).
"""

import structlog
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from app.core.errors import (
    AnswerShapeError,
    AuditorSqlOffError,
    AuthRequiredError,
    CallCancelledError,
    ClassificationBlockedError,
    CloudAckRequiredError,
    ConflictError,
    CsrfError,
    FirstUserAdminError,
    ForbiddenError,
    InteractiveRequiredError,
    LastAdminError,
    LinkInvalidError,
    LoginFailedError,
    ModelTimeoutError,
    NotFoundError,
    ParamInvalidError,
    PayloadTooLargeError,
    ProviderBusyError,
    ProviderConfigError,
    ProviderError,
    ProviderOutputLimitError,
    ProviderUnreachableError,
    QueryBlockedError,
    QueryBusyError,
    QueryFailedError,
    QueryMemoryError,
    QueryRejectedError,
    QueryTimeoutError,
    RateLimitedError,
    ReportBusyError,
    ReportNoSourceError,
    ReportNotOpenError,
    ReportNotWholeError,
    ReportZoneError,
    RuleRejectedError,
    SearchInvalidError,
    SetupClosedError,
    SetupInvalidError,
    SetupRequiredError,
    SourceRejectedError,
    SsoRefusedError,
    SsoRequiredError,
    TemplateInvalidError,
    UnsupportedMediaError,
)

log = structlog.get_logger("app")


_ERROR_STATUS: dict[type[Exception], tuple[int, str]] = {
    QueryRejectedError: (400, "query_rejected"),
    QueryBlockedError: (400, "query_rejected"),  # same answer; recorded (D237)
    QueryFailedError: (400, "query_failed"),
    QueryMemoryError: (503, "query_memory"),  # a server limit, not a bad request (F63)
    QueryTimeoutError: (408, "query_timeout"),
    SourceRejectedError: (400, "source_rejected"),
    NotFoundError: (404, "not_found"),
    ConflictError: (409, "conflict"),
    AuthRequiredError: (401, "auth_required"),
    LoginFailedError: (401, "login_failed"),
    ForbiddenError: (403, "forbidden"),
    AuditorSqlOffError: (403, "auditor_sql_off"),
    CsrfError: (403, "csrf_failed"),
    SetupRequiredError: (403, "setup_required"),
    SetupInvalidError: (403, "setup_invalid"),
    SetupClosedError: (409, "setup_closed"),
    RateLimitedError: (429, "rate_limited"),
    LastAdminError: (409, "last_admin"),
    FirstUserAdminError: (409, "first_user_admin"),
    LinkInvalidError: (403, "link_invalid"),
    SsoRequiredError: (403, "sso_required"),
    SsoRefusedError: (400, "sso_refused"),
    InteractiveRequiredError: (403, "interactive_required"),
    ParamInvalidError: (400, "param_invalid"),
    SearchInvalidError: (400, "search_invalid"),
    TemplateInvalidError: (400, "template_invalid"),
    RuleRejectedError: (400, "rule_rejected"),
    PayloadTooLargeError: (413, "too_large"),
    UnsupportedMediaError: (415, "unsupported_media"),
    CloudAckRequiredError: (409, "cloud_ack_required"),
    ProviderError: (502, "provider_error"),
    ProviderOutputLimitError: (502, "provider_output_limit"),
    ProviderUnreachableError: (502, "provider_error"),
    ProviderBusyError: (503, "provider_busy"),
    QueryBusyError: (503, "busy"),
    CallCancelledError: (409, "cancelled"),
    ModelTimeoutError: (504, "model_timeout"),
    AnswerShapeError: (502, "provider_error"),
    ProviderConfigError: (400, "provider_invalid"),
    ClassificationBlockedError: (403, "classification_blocked"),
    ReportZoneError: (409, "report_zone"),
    ReportNotOpenError: (409, "report_not_open"),
    ReportNotWholeError: (409, "report_not_whole"),
    ReportBusyError: (409, "report_busy"),
    ReportNoSourceError: (409, "report_no_source"),
}


async def app_error(request: Request, exc: Exception) -> JSONResponse:
    code, kind = _ERROR_STATUS[type(exc)]
    headers = {}
    if isinstance(exc, QueryBlockedError):
        request.state.guard_blocked = True  # the request middleware records it
    if isinstance(exc, QueryMemoryError):
        log.warning(
            "query.memory",
            request_id=getattr(request.state, "request_id", None),
            query=exc.query,
            path=request.url.path,
        )
    if isinstance(exc, RateLimitedError | ProviderBusyError | QueryBusyError) and exc.retry_after_s:
        headers["Retry-After"] = str(exc.retry_after_s)
    return JSONResponse(
        status_code=code, content={"detail": str(exc), "code": kind}, headers=headers
    )


async def no_route(request: Request, exc: Exception) -> Response:
    """A path nothing serves. Under /api it is the typed 404 every endpoint gives, with
    the web UI mounted or not; elsewhere Starlette's own answer (the UI's fallback to
    index.html never reaches here)."""
    assert isinstance(exc, StarletteHTTPException)
    path = request.url.path
    if exc.status_code == 404 and (path == "/api" or path.startswith("/api/")):
        return JSONResponse(status_code=404, content={"detail": "Not found", "code": "not_found"})
    return await http_exception_handler(request, exc)


def add_error_handlers(app: FastAPI) -> None:
    """Each typed error to `app_error`; a path nothing serves to `no_route`."""
    for exc_type in _ERROR_STATUS:
        app.add_exception_handler(exc_type, app_error)
    app.add_exception_handler(StarletteHTTPException, no_route)
