"""
FastAPI dependency providers for SEC-SemanticSearch.

All dependencies read pre-initialised singletons from ``request.app.state``
(set during the lifespan startup in ``app.py``).  This guarantees that
route handlers share a single ChromaDB connection, a single registry
on the PostgreSQL pool, and a single embedding model instance across the process.

Usage in route modules::

    from fastapi import Depends
    from sec_semantic_search.api.dependencies import get_registry

    @router.get("/")
    async def list_filings(
        registry: MetadataRegistry = Depends(get_registry),
    ):
        return registry.list_filings()
"""

import hmac
from typing import TYPE_CHECKING

from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import APIKeyHeader

from sec_semantic_search.api.policy import endpoint_name
from sec_semantic_search.api.session import require_session
from sec_semantic_search.config import get_settings
from sec_semantic_search.core import audit_log
from sec_semantic_search.database import ChromaDBClient, MetadataRegistry
from sec_semantic_search.identity import Account, EdgarIdentity, EdgarIdentityStore
from sec_semantic_search.pipeline import EmbeddingGenerator, FilingFetcher
from sec_semantic_search.search import SearchEngine

if TYPE_CHECKING:
    from sec_semantic_search.api.tasks import TaskManager

# ---------------------------------------------------------------------------
# API key authentication
# ---------------------------------------------------------------------------

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_admin_key_header = APIKeyHeader(name="X-Admin-Key", auto_error=False)


def _secrets_match(provided: str | None, expected: str) -> bool:
    """Compare secrets in constant time when a value was provided."""
    if provided is None:
        return False
    # As bytes: on text with a non-ASCII character it raises instead (S-1.4 b).
    return hmac.compare_digest(provided.encode("utf-8", "surrogatepass"), expected.encode())


async def verify_api_key(
    request: Request,
    api_key: str | None = Security(_api_key_header),
) -> None:
    """Validate the ``X-API-Key`` header when authentication is enabled.

    If ``API_KEY`` is not configured (``None``), authentication is
    disabled and all requests are allowed.  This keeps local development
    frictionless while requiring a key in deployed environments.
    """
    expected = get_settings().api.key
    if expected is None:
        # Auth disabled — allow all requests.
        return
    if not _secrets_match(api_key, expected):
        audit_log(
            "api_key_refused",
            client_ip=request.client.host if request.client else "unknown",
            endpoint=endpoint_name(request.scope),
            detail="Missing or invalid API key",
        )
        raise HTTPException(
            status_code=401,
            detail={
                "error": "unauthorised",
                "message": "Invalid or missing API key.",
                "hint": "Provide a valid key via the X-API-Key header.",
            },
        )


async def verify_admin_key(
    request: Request,
    admin_key: str | None = Security(_admin_key_header),
) -> None:
    """Validate the ``X-Admin-Key`` header for destructive operations.

    Two-tier access control:
        - If ``ADMIN_API_KEY`` is not configured → unrestricted (Scenario A).
        - If configured → the caller must supply a matching ``X-Admin-Key``
          header; mismatches return 403.

    Applied via ``Depends()`` on: clear all filings, bulk delete, GPU unload.
    """
    settings = get_settings()
    expected = settings.api.admin_key
    if expected is None:
        # No admin key configured — unrestricted (Scenario A).
        return
    if not _secrets_match(admin_key, expected):
        client_ip = request.client.host if request.client else "unknown"
        audit_log(
            "admin_denied",
            client_ip=client_ip,
            endpoint=f"{request.method} {request.url.path}",
            detail="Missing or invalid admin key",
        )
        raise HTTPException(
            status_code=403,
            detail={
                "error": "admin_required",
                "message": "Admin access required for this operation.",
                "details": None,
                "hint": "Provide a valid admin key via the X-Admin-Key header.",
            },
        )


def get_registry(request: Request) -> MetadataRegistry:
    """Provide the MetadataRegistry singleton."""
    registry: MetadataRegistry = request.app.state.registry
    return registry


def get_chroma(request: Request) -> ChromaDBClient:
    """Provide the ChromaDBClient singleton."""
    chroma: ChromaDBClient = request.app.state.chroma
    return chroma


def get_search_engine(request: Request) -> SearchEngine:
    """Provide the SearchEngine singleton."""
    engine: SearchEngine = request.app.state.search_engine
    return engine


def get_fetcher(request: Request) -> FilingFetcher:
    """Provide the FilingFetcher singleton."""
    fetcher: FilingFetcher = request.app.state.fetcher
    return fetcher


def get_embedder(request: Request) -> EmbeddingGenerator:
    """Provide the EmbeddingGenerator singleton."""
    embedder: EmbeddingGenerator = request.app.state.embedder
    return embedder


def get_task_manager(request: Request) -> "TaskManager":
    """Provide the TaskManager singleton."""
    from sec_semantic_search.api.tasks import TaskManager

    manager: TaskManager = request.app.state.task_manager
    return manager


# ---------------------------------------------------------------------------
# The EDGAR identity (D68)
# ---------------------------------------------------------------------------


def get_edgar_identities(request: Request) -> EdgarIdentityStore:
    """Provide the EdgarIdentityStore singleton."""
    identities: EdgarIdentityStore = request.app.state.edgar_identities
    return identities


def get_edgar_identity(
    account: Account = Depends(require_session),
    identities: EdgarIdentityStore = Depends(get_edgar_identities),
) -> EdgarIdentity:
    """The identity on the signed-in user's profile; without one the ingest is refused.

    Never another one, such as ``EDGAR_IDENTITY_NAME``: SEC would take the
    request for someone else's. Plain ``def``: the database blocks.
    """
    identity = identities.get(account.id)
    if identity is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "edgar_identity_required",
                "message": "You have not set your EDGAR identity, which an ingest needs.",
                "details": None,
                "hint": "Set it under your account: the name and email address SEC gets "
                "with every request.",
            },
        )
    return identity
