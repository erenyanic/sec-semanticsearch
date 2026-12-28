"""
The one error envelope, ``{error, message, details, hint}`` (D27).

Every error the API answers with has this body: the routes' own, the
router's, a refused request body, an outage and an unexpected failure.
Routes raise ``HTTPException`` with the envelope's fields as ``detail`` and
may leave ``details`` and ``hint`` out; middlewares use ``error_response()``.
"""

from collections.abc import Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from sec_semantic_search.api.schemas import ErrorResponse
from sec_semantic_search.core import (
    ColumnKeyError,
    DatabaseUnavailableError,
    audit_log,
    get_logger,
)
from sec_semantic_search.database.rate_counters import LimitReachedError
from sec_semantic_search.identity import PasswordCheckBusyError

logger = get_logger(__name__)

#: Names a request in its answer and in the log lines about it (D25, D83).
REQUEST_ID_HEADER = "x-request-id"

#: For errors that carry only a status: the router's and FastAPI's own.
_BY_STATUS = {
    400: ("bad_request", "The request could not be read."),
    404: ("not_found", "There is nothing at this address."),
    405: ("method_not_allowed", "This address does not support this method."),
}


def error_response(
    status: int,
    error: str,
    message: str,
    *,
    details: str | None = None,
    hint: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """An error in the envelope."""
    body = ErrorResponse(error=error, message=message, details=details, hint=hint)
    return JSONResponse(body.model_dump(), status_code=status, headers=headers)


async def _http_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    detail: object = exc.detail
    if isinstance(detail, dict):
        return error_response(exc.status_code, headers=exc.headers, **detail)
    error, message = _BY_STATUS.get(
        exc.status_code, ("request_refused", "The request was refused.")
    )
    return error_response(exc.status_code, error, message, headers=exc.headers)


async def _invalid_request(_request: Request, exc: Exception) -> JSONResponse:
    """A body or parameter that does not fit: which one and why.

    Never the value that was sent, which FastAPI's own answer repeats: for
    a sign-in without a username, the password.
    """
    assert isinstance(exc, RequestValidationError)
    problems = [
        (".".join(map(str, e["loc"])), e["msg"].removeprefix("Value error, ")) for e in exc.errors()
    ]
    return error_response(
        422,
        "invalid_request",
        "; ".join(problem for _, problem in problems),
        details="; ".join(f"{field}: {problem}" for field, problem in problems),
    )


def database_unavailable(exc: DatabaseUnavailableError) -> JSONResponse:
    """The answer to any request that could not reach PostgreSQL (D74).

    The one handler below and the middlewares use it, so nothing can turn an
    outage into a 401, a 404 or a 500. The body says nothing about the
    server or the query.
    """
    logger.warning("Request refused, the database is unavailable: %s", exc.details)
    return error_response(
        503,
        "database_unavailable",
        "The database is temporarily unavailable. Try again shortly.",
        hint="If this continues, ask your administrator to check PostgreSQL.",
        headers={"Retry-After": "5"},
    )


async def _database_unavailable(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DatabaseUnavailableError)
    return database_unavailable(exc)


async def _column_key_failed(_request: Request, exc: Exception) -> JSONResponse:
    """Answer when an encrypted value cannot be read or stored (D61).

    The EDGAR identity is the only one that a request touches (D68).
    """
    assert isinstance(exc, ColumnKeyError)
    logger.error("An encrypted value could not be used: %s (%s)", exc.message, exc.details)
    return error_response(
        500,
        "edgar_identity_unreadable",
        "Your stored EDGAR identity cannot be used. Enter it again under your account.",
        hint="If that fails too, ask your administrator to check the column key.",
    )


async def _too_many_failed_sign_ins(request: Request, exc: Exception) -> JSONResponse:
    """Refuse a password check, without saying whether username or address is why."""
    assert isinstance(exc, LimitReachedError)
    audit_log(
        "sign_in_limit_reached",
        client_ip=request.client.host if request.client else "unknown",
        endpoint=f"{request.method} {request.url.path}",
        detail=f"limit={exc.limit.bucket}",
    )
    minutes = -(-exc.retry_after // 60)
    return error_response(
        429,
        "too_many_failed_sign_ins",
        f"Too many wrong passwords. Try again in {minutes} minute{'s' if minutes > 1 else ''}.",
        hint="An admin can send you a link to set a new password, which works at once.",
        headers={"Retry-After": str(exc.retry_after)},
    )


async def _password_check_busy(_request: Request, _exc: Exception) -> JSONResponse:
    """Answer a sign-in that found too many others being checked."""
    return error_response(
        503,
        "sign_in_busy",
        "Too many people are signing in at once. Try again shortly.",
        headers={"Retry-After": "2"},
    )


def add_error_handlers(application: FastAPI, *, headers: Mapping[str, str]) -> None:
    """Register the envelope for every error.

    ``headers`` go on the answer to an unexpected error: Starlette sends it
    from outside every middleware, so nothing else adds them.
    """

    async def unexpected(request: Request, _exc: Exception) -> JSONResponse:
        # The server logs the exception itself.
        request_id = getattr(request.state, "request_id", "")
        return error_response(
            500,
            "internal_error",
            "Something went wrong on the server.",
            hint="If this continues, ask your administrator to check the server log.",
            headers={**headers, REQUEST_ID_HEADER: request_id},
        )

    application.add_exception_handler(HTTPException, _http_error)
    application.add_exception_handler(RequestValidationError, _invalid_request)
    application.add_exception_handler(DatabaseUnavailableError, _database_unavailable)
    application.add_exception_handler(ColumnKeyError, _column_key_failed)
    application.add_exception_handler(PasswordCheckBusyError, _password_check_busy)
    application.add_exception_handler(LimitReachedError, _too_many_failed_sign_ins)
    application.add_exception_handler(Exception, unexpected)
