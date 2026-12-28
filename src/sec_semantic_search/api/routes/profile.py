"""
The signed-in user's own profile: their EDGAR identity (D68).

Every route works on the caller's account only. An admin sees in the list of
accounts whether an identity is set, never what it is.

Handlers are plain ``def``: the database blocks.
"""

from fastapi import APIRouter, Depends, HTTPException, Request

from sec_semantic_search.api.dependencies import get_edgar_identities
from sec_semantic_search.api.schemas import (
    EdgarIdentityRequest,
    EdgarIdentityResponse,
    ErrorResponse,
)
from sec_semantic_search.api.session import client_address, require_session
from sec_semantic_search.core import AccountError, audit_log
from sec_semantic_search.identity import Account, EdgarIdentity, EdgarIdentityStore

router = APIRouter()


def _record(action: str, request: Request, account: Account) -> None:
    audit_log(
        action,
        client_ip=client_address(request),
        endpoint=f"{request.method} {request.url.path}",
        detail=f"account={account.id}",
    )


@router.get(
    "/edgar-identity", response_model=EdgarIdentityResponse, summary="Your own EDGAR identity"
)
def get_identity(
    account: Account = Depends(require_session),
    identities: EdgarIdentityStore = Depends(get_edgar_identities),
) -> EdgarIdentityResponse:
    """The name and email address sent to SEC; both null when none is set."""
    identity = identities.get(account.id)
    if identity is None:
        return EdgarIdentityResponse(name=None, email=None)
    return EdgarIdentityResponse(name=identity.name, email=identity.email)


@router.post(
    "/edgar-identity",
    status_code=204,
    responses={400: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    summary="Set your own EDGAR identity",
)
def set_identity(
    body: EdgarIdentityRequest,
    request: Request,
    account: Account = Depends(require_session),
    identities: EdgarIdentityStore = Depends(get_edgar_identities),
) -> None:
    """Store the name and email address, in place of earlier ones."""
    try:
        identities.set(account.id, EdgarIdentity.checked(body.name, body.email))
    except AccountError as exc:
        raise HTTPException(
            status_code=409 if exc.code == "account_changed" else 400,
            detail={"error": exc.code, "message": exc.message, "details": None, "hint": None},
        ) from None
    _record("edgar_identity_set", request, account)


@router.delete("/edgar-identity", status_code=204, summary="Delete your own EDGAR identity")
def delete_identity(
    request: Request,
    account: Account = Depends(require_session),
    identities: EdgarIdentityStore = Depends(get_edgar_identities),
) -> None:
    """Remove it; without one, no ingest can be started. A running one goes on."""
    identities.delete(account.id)
    _record("edgar_identity_deleted", request, account)
