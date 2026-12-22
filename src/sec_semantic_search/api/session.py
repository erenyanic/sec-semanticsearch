"""
The session cookie, the origin check, and who a request acts as (D2, D132).

The browser holds only the cookie, a random token; the session is a row in
PostgreSQL, read on every request, so a sign-out, a disabled account or a
changed role takes effect at once.

Every route needs a session except the health check, sign-in, sign-out and
setting a password with a one-time link. Without an admin there are no
sessions, so a fresh installation refuses everything else by itself; the
answer then says ``setup_required``.
"""

from fastapi import Depends, HTTPException, Request
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import audit_log
from sec_semantic_search.identity import Account, AccountStore

# No `__Host-` prefix before HTTPS: browsers refuse it over plain HTTP, on
# localhost too, where they do keep a `Secure` cookie (D132).
SESSION_COOKIE = "sec_search_session"

#: A session has no time limit (D130), but browsers cap a cookie at 400
#: days. ``GET /api/auth/session`` sends it again, so it lapses only in a
#: browser not used for that long.
_COOKIE_MAX_AGE_SECONDS = 400 * 24 * 60 * 60

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_WEB_SCHEMES = {"ws": "http", "wss": "https"}
_DEFAULT_PORT = {"http": ":80", "https": ":443"}


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=_COOKIE_MAX_AGE_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")


# ── Origin check ─────────────────────────────────────────────────────


def _own_origin(scheme: str, host: str) -> str:
    """The origin a browser names for a page on this host, without a default port."""
    scheme = _WEB_SCHEMES.get(scheme, scheme)
    return f"{scheme}://{host.lower().removesuffix(_DEFAULT_PORT.get(scheme, ''))}"


def origin_allowed(connection: HTTPConnection) -> bool:
    """Whether the request comes from the product's own pages.

    The page's origin must be the address the request was sent to, or one
    in ``API_CORS_ORIGINS`` (the development server). `SameSite=Strict`
    does not cover this alone: another port on the same host is another
    origin but the same site.

    Browsers always name the origin of a request that changes data. One
    without it comes from a program, which has no cookie that a page could
    misuse, unless ``Sec-Fetch-Site`` says otherwise.
    """
    headers = connection.headers
    origin = headers.get("origin")
    if origin is None:
        return headers.get("sec-fetch-site") in (None, "same-origin")
    own = _own_origin(connection.scope.get("scheme", "http"), headers.get("host", ""))
    return origin == own or origin in get_settings().api.cors_origins


class OriginCheckMiddleware:
    """Refuse a request that changes data and comes from another origin (S-1.1)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] in _SAFE_METHODS
            or origin_allowed(HTTPConnection(scope))
        ):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        audit_log(
            "origin_refused",
            client_ip=client[0] if client else "unknown",
            endpoint=f"{scope['method']} {scope['path']}",
        )
        response = JSONResponse(
            status_code=403,
            content={
                "detail": {
                    "error": "origin_refused",
                    "message": "This request did not come from the application's own pages.",
                    "details": None,
                    "hint": "Open the application at its own address and try again.",
                }
            },
        )
        await response(scope, receive, send)


# ── Who the request acts as ──────────────────────────────────────────


def get_accounts(request: Request) -> AccountStore:
    """Provide the AccountStore singleton."""
    accounts: AccountStore = request.app.state.accounts
    return accounts


def session_account(connection: HTTPConnection, accounts: AccountStore) -> Account | None:
    """The account of the connection's session cookie, if it has a valid one."""
    token = connection.cookies.get(SESSION_COOKIE)
    return accounts.session_account(token) if token else None


def require_session(request: Request, accounts: AccountStore = Depends(get_accounts)) -> Account:
    """The signed-in account; every router but the sign-in's depends on it.

    A plain ``def``: the lookup blocks (AD#45). An unreachable database
    raises ``DatabaseUnavailableError``, so it is a 503, never a 401 (D74).
    """
    account = session_account(request, accounts)
    if account is not None:
        return account
    if not accounts.setup_complete():
        raise HTTPException(
            status_code=401,
            detail={
                "error": "setup_required",
                "message": "This installation has no admin yet.",
                "details": None,
                "hint": "Create the first one on the server: "
                "sec-search account create-first-admin <username>",
            },
        )
    raise HTTPException(
        status_code=401,
        detail={
            "error": "not_signed_in",
            "message": "Sign in to continue.",
            "details": None,
            "hint": None,
        },
    )


def require_admin(request: Request, account: Account = Depends(require_session)) -> Account:
    """The signed-in account, refused unless it is an admin (D1)."""
    if not account.is_admin:
        audit_log(
            "admin_role_required",
            client_ip=client_address(request),
            endpoint=f"{request.method} {request.url.path}",
            detail=f"account={account.id}",
        )
        raise HTTPException(
            status_code=403,
            detail={
                "error": "admin_role_required",
                "message": "Only an admin can do this.",
                "details": None,
                "hint": None,
            },
        )
    return account


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"
