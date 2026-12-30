"""
The session cookie, the origin check, and who a request acts as (D2, D132).

The browser holds only the cookie, a random token; the session is a row in
PostgreSQL, read on every request, so a sign-out, a disabled account or a
changed role takes effect at once. A middleware reads it before the route
runs (``SessionMiddleware`` in ``app.py``) and leaves the account in
``request.state.account``.

A program sends a token instead (D45), in an ``Authorization: Bearer``
header; the middleware leaves it in ``request.state.machine_token``. A
request that sends one acts as that token only, never as the cookie's user.

The policy table (``policy.py``) says which routes need a session or the
admin role, through ``require_session`` and ``require_admin``, and which a
token may use, through ``allow_token()``: all others refuse it. Without an
admin there are no sessions, so a fresh installation refuses all of them by
itself; the answer then says ``setup_required``.
"""

import asyncio
import contextvars
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from functools import cache

from fastapi import Depends, HTTPException, Request
from starlette.requests import HTTPConnection
from starlette.responses import Response

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import audit_log
from sec_semantic_search.database.rate_counters import RateCounters
from sec_semantic_search.identity import (
    TOKEN_PREFIX,
    Account,
    AccountStore,
    MachineToken,
    TokenStore,
)

# No `__Host-` prefix before HTTPS: browsers refuse it over plain HTTP, on
# localhost too, where they do keep a `Secure` cookie (D132).
SESSION_COOKIE = "sec_search_session"

#: A session has no time limit (D130), but browsers cap a cookie at 400
#: days. ``GET /api/auth/session`` sends it again, so it lapses only in a
#: browser not used for that long.
_COOKIE_MAX_AGE_SECONDS = 400 * 24 * 60 * 60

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


# ── Who the request acts as ──────────────────────────────────────────


def get_accounts(request: Request) -> AccountStore:
    """Provide the AccountStore singleton."""
    accounts: AccountStore = request.app.state.accounts
    return accounts


def get_tokens(request: Request) -> TokenStore:
    """Provide the TokenStore singleton."""
    tokens: TokenStore = request.app.state.tokens
    return tokens


def get_rate_counters(request: Request) -> RateCounters:
    """Provide the RateCounters singleton."""
    counters: RateCounters = request.app.state.rate_counters
    return counters


#: Threads for what is checked before a route runs. Not the 40 that run the
#: routes: long searches could hold all of those, and then nobody's session
#: could be looked up. Mostly they wait for a pooled connection.
_CHECK_THREADS = ThreadPoolExecutor(max_workers=40, thread_name_prefix="request-check")


async def run_check[**P, T](check: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run a blocking check in a thread of its own pool (D25)."""
    context = contextvars.copy_context()  # the request ID, for the log
    return await asyncio.get_running_loop().run_in_executor(
        _CHECK_THREADS, lambda: context.run(check, *args, **kwargs)
    )


def session_account(
    connection: HTTPConnection, accounts: AccountStore, endpoint: str
) -> Account | None:
    """The account of the connection's session cookie, if it has a valid one."""
    token = connection.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    account = accounts.session_account(token)
    if account is None:
        audit_log("session_refused", client_ip=client_address(connection), endpoint=endpoint)
    return account


def sent_token(connection: HTTPConnection) -> str | None:
    """The token in the request's ``Authorization`` header, if it is one of ours."""
    scheme, _, value = connection.headers.get("authorization", "").partition(" ")
    value = value.strip()
    return value if scheme.lower() == "bearer" and value.startswith(TOKEN_PREFIX) else None


def machine_token(
    connection: HTTPConnection, sent: str, tokens: TokenStore, endpoint: str
) -> MachineToken | None:
    """What the sent token is, if it is valid."""
    token = tokens.find(sent)
    if token is None:
        audit_log("token_refused", client_ip=client_address(connection), endpoint=endpoint)
    return token


async def require_session(request: Request) -> Account:
    """The signed-in account, which the middleware has looked up already.

    Without the middleware there is none, so the request is refused. So is
    one that sent a token, whatever its permission.
    """
    account: Account | None = getattr(request.state, "account", None)
    if account is not None:
        return account
    if sent_token(request) is not None:
        raise _token_refusal(request)
    if getattr(request.state, "setup_required", False):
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
    raise not_signed_in()


def not_signed_in() -> HTTPException:
    """The refusal of a request that has no valid session (any more)."""
    return HTTPException(
        status_code=401,
        detail={
            "error": "not_signed_in",
            "message": "Sign in to continue.",
            "details": None,
            "hint": None,
        },
    )


async def require_admin(request: Request, account: Account = Depends(require_session)) -> Account:
    """The signed-in account, refused unless it is an admin (D1)."""
    if not account.is_admin:
        audit_log(
            "admin_role_required",
            client_ip=client_address(request),
            endpoint=_route(request),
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


def _token_refusal(request: Request) -> HTTPException:
    """Why a request with a token may not use a route."""
    token: MachineToken | None = getattr(request.state, "machine_token", None)
    if token is None:  # logged when it was looked up
        return HTTPException(
            status_code=401,
            detail={
                "error": "invalid_token",
                "message": "This token is unknown, has expired or was revoked.",
                "hint": "An admin can create a new one under Tokens.",
            },
        )
    audit_log(
        "token_permission_refused",
        client_ip=client_address(request),
        endpoint=_route(request),
        detail=f"token={token.id}",
    )
    return HTTPException(
        status_code=403,
        detail={
            "error": "token_permission_refused",
            "message": "This token's permission does not cover this request.",
        },
    )


@cache  # one check per permission and role, so ``check_routes()`` can recognize it
def allow_token(permission: str, role: str) -> Callable[[Request], Awaitable[None]]:
    """The role check of a route that a token with ``permission`` may use too."""

    async def check(request: Request) -> None:
        token: MachineToken | None = getattr(request.state, "machine_token", None)
        if token is not None and token.permission == permission:
            return
        account = await require_session(request)
        if role == "admin":
            await require_admin(request, account)

    return check


def _route(request: Request) -> str:
    """The route, for the log: the address itself can name a filing (D83)."""
    return f"{request.method} {request.scope['route'].path}"


def client_address(request: HTTPConnection) -> str:
    return request.client.host if request.client else "unknown"
