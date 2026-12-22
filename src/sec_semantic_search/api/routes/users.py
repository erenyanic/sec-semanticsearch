"""
User administration: invite, promote, demote, reset, disable, delete (D1).

Admins only (the router depends on ``require_admin`` in ``app.py``). A link
is returned once, to the admin who asked for it, and never listed.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response

from sec_semantic_search.api.schemas import (
    ErrorResponse,
    InviteRequest,
    LinkResponse,
    RoleRequest,
    UserListResponse,
    UserSchema,
)
from sec_semantic_search.api.session import client_address, get_accounts, require_admin
from sec_semantic_search.core import AccountError, audit_log
from sec_semantic_search.identity import Account, AccountStore, OneTimeLink

router = APIRouter(
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    }
)

#: A PostgreSQL bigint; a larger number would be a database error.
type UserId = Annotated[int, Path(ge=1, le=2**63 - 1)]

_STATUS = {"account_not_found": 404, "username_refused": 400}


def _refused(exc: AccountError) -> HTTPException:
    return HTTPException(
        status_code=_STATUS.get(exc.code, 409),
        detail={"error": exc.code, "message": exc.message, "details": None, "hint": None},
    )


def _record(action: str, request: Request, admin: Account, user_id: int | None = None) -> None:
    target = f" target={user_id}" if user_id is not None else ""
    audit_log(
        action,
        client_ip=client_address(request),
        endpoint=f"{request.method} {request.url.path}",
        detail=f"account={admin.id}{target}",
    )


def _link(link: OneTimeLink, response: Response) -> LinkResponse:
    response.headers["Cache-Control"] = "no-store"
    return LinkResponse(username=link.username, token=link.token, expires_at=link.expires_at)


@router.get("/", response_model=UserListResponse, summary="List the accounts")
def list_users(
    response: Response, accounts: AccountStore = Depends(get_accounts)
) -> UserListResponse:
    """Every account, without passwords, links or sessions."""
    response.headers["Cache-Control"] = "no-store"
    return UserListResponse(
        users=[
            UserSchema(
                id=user.id,
                username=user.username,
                role=user.role,
                status=user.status,
                enrolled=user.enrolled,
                created_at=user.created_at,
                link_expires_at=user.link_expires_at,
            )
            for user in accounts.list_accounts()
        ]
    )


@router.post("/", response_model=LinkResponse, status_code=201, summary="Invite a user")
def invite(
    body: InviteRequest,
    request: Request,
    response: Response,
    accounts: AccountStore = Depends(get_accounts),
    admin: Account = Depends(require_admin),
) -> LinkResponse:
    """Create an account and return the link its owner sets a password with."""
    try:
        link = accounts.invite(body.username, body.role)
    except AccountError as exc:
        raise _refused(exc) from None
    _record("user_invited", request, admin)
    return _link(link, response)


@router.post("/{user_id}/link", response_model=LinkResponse, summary="Create a new link")
def renew_link(
    user_id: UserId,
    request: Request,
    response: Response,
    accounts: AccountStore = Depends(get_accounts),
    admin: Account = Depends(require_admin),
) -> LinkResponse:
    """A new link to set the password; earlier unused links stop working."""
    try:
        link = accounts.renew_link(user_id)
    except AccountError as exc:
        raise _refused(exc) from None
    _record("user_link_created", request, admin, user_id)
    return _link(link, response)


@router.post("/{user_id}/role", status_code=204, summary="Promote or demote a user")
def set_role(
    user_id: UserId,
    body: RoleRequest,
    request: Request,
    accounts: AccountStore = Depends(get_accounts),
    admin: Account = Depends(require_admin),
) -> None:
    try:
        accounts.set_role(user_id, body.role)
    except AccountError as exc:
        raise _refused(exc) from None
    _record(f"user_role_{body.role}", request, admin, user_id)


@router.post("/{user_id}/disable", status_code=204, summary="Disable a user")
def disable(
    user_id: UserId,
    request: Request,
    accounts: AccountStore = Depends(get_accounts),
    admin: Account = Depends(require_admin),
) -> None:
    """Refuse the account and end its sessions, in one transaction."""
    try:
        accounts.disable(user_id)
    except AccountError as exc:
        raise _refused(exc) from None
    _record("user_disabled", request, admin, user_id)


@router.post("/{user_id}/enable", status_code=204, summary="Enable a user again")
def enable(
    user_id: UserId,
    request: Request,
    accounts: AccountStore = Depends(get_accounts),
    admin: Account = Depends(require_admin),
) -> None:
    try:
        accounts.enable(user_id)
    except AccountError as exc:
        raise _refused(exc) from None
    _record("user_enabled", request, admin, user_id)


@router.delete("/{user_id}", status_code=204, summary="Delete a user")
def delete(
    user_id: UserId,
    request: Request,
    accounts: AccountStore = Depends(get_accounts),
    admin: Account = Depends(require_admin),
) -> None:
    """Remove the account with its password, links and sessions."""
    try:
        accounts.delete(user_id)
    except AccountError as exc:
        raise _refused(exc) from None
    _record("user_deleted", request, admin, user_id)
