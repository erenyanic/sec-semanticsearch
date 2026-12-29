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

from typing import TYPE_CHECKING

from fastapi import Depends, HTTPException, Request

from sec_semantic_search.api.session import require_session
from sec_semantic_search.database import ChromaDBClient, MetadataRegistry
from sec_semantic_search.identity import Account, EdgarIdentity, EdgarIdentityStore
from sec_semantic_search.pipeline import EmbeddingGenerator, FilingFetcher
from sec_semantic_search.search import SearchEngine

if TYPE_CHECKING:
    from sec_semantic_search.api.tasks import TaskManager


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
