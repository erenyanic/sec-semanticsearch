"""
Sign-in, sign-out, and a user's own password and sessions (D1, D2, D12).

Sign-in, sign-out and setting a password with a one-time link work without
a session; the others need one. Sign-in has two steps, so single sign-on can
replace the first one (D11): the store proves who the user is, then opens a
session for that account.

Handlers are plain ``def``: hashing and the database block.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from sec_semantic_search.api.schemas import (
    ChangePasswordRequest,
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
    get_rate_counters,
    require_session,
    set_session_cookie,
)
from sec_semantic_search.core import AccountError, audit_log
from sec_semantic_search.database.rate_counters import RateCounters
from sec_semantic_search.identity import Account, AccountStore, password_attempt

router = APIRouter()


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
    counters: RateCounters = Depends(get_rate_counters),
) -> SessionResponse:
    """
    Check the username and password and open a session.

    Every refusal is the same: it does not say whether the username exists,
    the password is wrong, or the account is disabled. Too many of them, for
    the username or from the address, refuse the next one unchecked.
    """
    address = client_address(request)
    with password_attempt(counters, body.username, address) as attempt:
        account = accounts.verify_password(body.username, body.password)
        token = accounts.open_session(account) if account else None
        attempt.failed = account is None
    if account is None or token is None:
        # Never what was typed: people type passwords into the username field.
        audit_log(
            "sign_in_failed",
            client_ip=address,
            endpoint="POST /api/auth/sign-in",
            detail=f"account={accounts.account_id(body.username) or 'unknown'}",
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
    return SessionResponse(username=account.username, role=account.role)


@router.post("/sign-out", status_code=204, summary="Sign out")
def sign_out(
    request: Request, response: Response, accounts: AccountStore = Depends(get_accounts)
) -> None:
    """End this session. Also answers 204 when there was none."""
    if token := request.cookies.get(SESSION_COOKIE):
        accounts.close_session(token)
    clear_session_cookie(response)


@router.post(
    "/sign-out-everywhere",
    status_code=204,
    responses={401: {"model": ErrorResponse}},
    summary="Sign out in every browser",
)
def sign_out_everywhere(
    request: Request,
    response: Response,
    accounts: AccountStore = Depends(get_accounts),
    account: Account = Depends(require_session),
) -> None:
    """End every session of the signed-in account, this one included."""
    accounts.close_all_sessions(account)
    audit_log(
        "sessions_ended",
        client_ip=client_address(request),
        endpoint="POST /api/auth/sign-out-everywhere",
        detail=f"account={account.id}",
    )
    clear_session_cookie(response)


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
    return SetPasswordResponse(username=username)


#: The refusals that are not about the new password itself (400).
_CHANGE_REFUSED = {"wrong_password": 403, "account_changed": 409}


@router.post(
    "/change-password",
    status_code=204,
    responses={
        400: {"model": ErrorResponse},
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
    summary="Change your own password",
)
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    response: Response,
    accounts: AccountStore = Depends(get_accounts),
    counters: RateCounters = Depends(get_rate_counters),
    account: Account = Depends(require_session),
) -> None:
    """
    Replace the password after checking the current one.

    Ends the account's other sessions. This browser gets a new session. A
    wrong current password counts as a failed sign-in for the username.
    """
    endpoint = "POST /api/auth/change-password"
    detail = f"account={account.id}"
    try:
        with password_attempt(counters, account.username) as attempt:
            try:
                token = accounts.change_password(account, body.current_password, body.new_password)
            except AccountError as exc:
                attempt.failed = exc.code == "wrong_password"
                raise
    except AccountError as exc:
        if exc.code == "wrong_password":
            audit_log(
                "password_change_refused",
                client_ip=client_address(request),
                endpoint=endpoint,
                detail=detail,
            )
        raise HTTPException(
            status_code=_CHANGE_REFUSED.get(exc.code, 400),
            detail={"error": exc.code, "message": exc.message, "details": None, "hint": None},
        ) from None
    audit_log(
        "password_changed", client_ip=client_address(request), endpoint=endpoint, detail=detail
    )
    set_session_cookie(response, token)
