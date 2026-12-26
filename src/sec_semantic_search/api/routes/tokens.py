"""
Administration of the tokens for programs: create, list, revoke (D45).

Admins only (``policy.py``). A token is returned once, to the admin who
created it, and never listed.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request

from sec_semantic_search.api.schemas import (
    CreateTokenRequest,
    ErrorResponse,
    NewTokenResponse,
    PermissionSchema,
    TokenListResponse,
    TokenSchema,
)
from sec_semantic_search.api.session import client_address, get_tokens, require_admin
from sec_semantic_search.core import AccountError, audit_log
from sec_semantic_search.identity import PERMISSIONS, Account, TokenStore

router = APIRouter()

_STATUS = {"token_not_found": 404, "token_name_refused": 400, "unknown_permission": 400}


def _refused(exc: AccountError) -> HTTPException:
    return HTTPException(
        status_code=_STATUS.get(exc.code, 409), detail={"error": exc.code, "message": exc.message}
    )


def _record(action: str, request: Request, admin: Account, token_id: int) -> None:
    audit_log(
        action,
        client_ip=client_address(request),
        endpoint=f"{request.method} {request.url.path}",
        detail=f"account={admin.id} token={token_id}",
    )


@router.get("/", response_model=TokenListResponse, summary="List the tokens")
def list_tokens(tokens: TokenStore = Depends(get_tokens)) -> TokenListResponse:
    """Every token, without the token itself, and the permissions one can have."""
    return TokenListResponse(
        tokens=[
            TokenSchema(
                id=token.id,
                name=token.name,
                permission=token.permission,
                status=token.status,
                created_by=token.created_by,
                created_at=token.created_at,
                last_used_at=token.last_used_at,
                expires_at=token.expires_at,
            )
            for token in tokens.list_tokens()
        ],
        permissions=[
            PermissionSchema(name=name, description=description)
            for name, description in PERMISSIONS.items()
        ],
    )


@router.post(
    "/",
    response_model=NewTokenResponse,
    status_code=201,
    summary="Create a token",
    responses={400: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def create(
    body: CreateTokenRequest,
    request: Request,
    tokens: TokenStore = Depends(get_tokens),
    admin: Account = Depends(require_admin),
) -> NewTokenResponse:
    """Create a token with one permission and return it, this once."""
    try:
        new = tokens.create(admin, body.name, body.permission, body.expires_in_days)
    except AccountError as exc:
        raise _refused(exc) from None
    _record("token_created", request, admin, new.id)
    return NewTokenResponse(name=new.name, token=new.token, expires_at=new.expires_at)


@router.post(
    "/{token_id}/revoke",
    status_code=204,
    summary="Revoke a token",
    responses={404: {"model": ErrorResponse}},
)
def revoke(
    token_id: Annotated[int, Path(ge=1, le=2**63 - 1)],
    request: Request,
    tokens: TokenStore = Depends(get_tokens),
    admin: Account = Depends(require_admin),
) -> None:
    """Refuse the token from now on. It stays in the list."""
    try:
        tokens.revoke(token_id)
    except AccountError as exc:
        raise _refused(exc) from None
    _record("token_revoked", request, admin, token_id)
