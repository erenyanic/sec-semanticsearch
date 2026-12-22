"""
Sign-in, sign-out, and setting a password with a one-time link (D1, D2, D12).

These are the routes that work without a session. Sign-in has two steps,
so single sign-on can replace the first one (D11): the store proves who the
user is, then opens a session for that account.

Handlers are plain ``def``: hashing and the database block.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from sec_semantic_search.api.schemas import (
    ErrorResponse,
    SessionResponse,
    SetPasswordRequest,
    SetPasswordResponse,
    SignInRequest,
)
from sec_semantic_search.api.session import (
    SESSION_COOKIE,
    clear_session_cookie,
    client_address,
    get_accounts,
    require_session,
    set_session_cookie,
)
from sec_semantic_search.core import AccountError, audit_log
from sec_semantic_search.identity import Account, AccountStore

router = APIRouter()

_NO_STORE = "no-store"


@router.post(
    "/sign-in",
    response_model=SessionResponse,
    responses={401: {"model": ErrorResponse}},
    summary="Sign in with a password",
)
def sign_in(
    body: SignInRequest,
    request: Request,
    response: Response,
    accounts: AccountStore = Depends(get_accounts),
) -> SessionResponse:
    """
    Check the username and password and open a session.

    Every refusal is the same: it does not say whether the username exists,
    the password is wrong, or the account is disabled.
    """
    account = accounts.verify_password(body.username, body.password)
    token = accounts.open_session(account) if account else None
    if account is None or token is None:
        # The username is left out: people type passwords into that field.
        audit_log(
            "sign_in_failed",
            client_ip=client_address(request),
            endpoint="POST /api/auth/sign-in",
        )
        raise HTTPException(
            status_code=401,
            detail={
                "error": "sign_in_failed",
                "message": "The username or password is wrong.",
                "details": None,
                "hint": "An admin can send you a link to set a new password.",
            },
        )
    # The new cookie replaces this one, and a session has no time limit (D130):
    # left open, nobody could ever end it.
    if replaced := request.cookies.get(SESSION_COOKIE):
        accounts.close_session(replaced)
    set_session_cookie(response, token)
    response.headers["Cache-Control"] = _NO_STORE
    return SessionResponse(username=account.username, role=account.role)


@router.post("/sign-out", status_code=204, summary="Sign out")
def sign_out(
    request: Request, response: Response, accounts: AccountStore = Depends(get_accounts)
) -> None:
    """End this session. Also answers 204 when there was none."""
    if token := request.cookies.get(SESSION_COOKIE):
        accounts.close_session(token)
    clear_session_cookie(response)
    response.headers["Cache-Control"] = _NO_STORE


@router.get(
    "/session",
    response_model=SessionResponse,
    responses={401: {"model": ErrorResponse}},
    summary="Who is signed in",
)
def session(
    request: Request, response: Response, account: Account = Depends(require_session)
) -> SessionResponse:
    """The signed-in account. Sends the cookie again, so it does not lapse."""
    if token := request.cookies.get(SESSION_COOKIE):
        set_session_cookie(response, token)
    response.headers["Cache-Control"] = _NO_STORE
    return SessionResponse(username=account.username, role=account.role)


@router.post(
    "/set-password",
    response_model=SetPasswordResponse,
    responses={400: {"model": ErrorResponse}, 401: {"model": ErrorResponse}},
    summary="Set a password with a one-time link",
)
def set_password(
    body: SetPasswordRequest,
    request: Request,
    response: Response,
    accounts: AccountStore = Depends(get_accounts),
) -> SetPasswordResponse:
    """
    Use an enrolment or reset link once.

    Ends every session the account had. Opens none: the user signs in with
    the new password.
    """
    try:
        username = accounts.set_password(body.token, body.password)
    except AccountError as exc:
        refused = exc.code == "invalid_link"
        if refused:
            audit_log(
                "link_refused",
                client_ip=client_address(request),
                endpoint="POST /api/auth/set-password",
            )
        raise HTTPException(
            status_code=401 if refused else 400,
            detail={
                "error": exc.code,
                "message": exc.message,
                "details": None,
                "hint": "Ask an admin for a new link." if refused else None,
            },
        ) from None
    response.headers["Cache-Control"] = _NO_STORE
    return SetPasswordResponse(username=username)
