"""
FastAPI application factory for SEC-SemanticSearch.

The public symbol is ``app`` — the ASGI application object used by
uvicorn and by the test client.

Architecture:
    - Singletons (ChromaDBClient, MetadataRegistry, SearchEngine,
      FilingFetcher) are initialised once in the lifespan context
      manager and stored on ``app.state``.
    - Route modules access them through dependency functions in
      ``dependencies.py`` (which read from ``request.app.state``).
    - No business logic lives here — this is pure wiring.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.routing import APIRoute
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sec_semantic_search import __version__
from sec_semantic_search.api.dependencies import verify_api_key
from sec_semantic_search.api.errors import (
    REQUEST_ID_HEADER,
    add_error_handlers,
    database_unavailable,
    error_response,
)
from sec_semantic_search.api.policy import (
    check_routes,
    endpoint_name,
    policy_for,
    role_dependencies,
)
from sec_semantic_search.api.rate_limit import RateLimitMiddleware, delete_old_counters
from sec_semantic_search.api.schemas import ErrorResponse
from sec_semantic_search.api.session import (
    client_address,
    machine_token,
    origin_allowed,
    run_check,
    sent_token,
    session_account,
)
from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DatabaseUnavailableError, audit_log, get_logger
from sec_semantic_search.core.logging import request_id
from sec_semantic_search.identity import AccountStore, EdgarIdentityStore, TokenStore

logger = get_logger(__name__)

# The API answers with data only, so an answer opened as a page may load
# nothing (D14). nginx.conf sends the same policy (``$api_csp``).
_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

_PERMISSIONS_POLICY = (
    "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()"
)

_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "x-xss-protection": "1; mode=block",
    "referrer-policy": "strict-origin-when-cross-origin",
    "content-security-policy": _CONTENT_SECURITY_POLICY,
    "permissions-policy": _PERMISSIONS_POLICY,
}

# Answers hold what a signed-in user may see: no browser or proxy keeps one.
_RESPONSE_HEADERS = {**_SECURITY_HEADERS, "cache-control": "no-store"}


# ---------------------------------------------------------------------------
# Request ID middleware (pure ASGI)
# ---------------------------------------------------------------------------


class RequestIdMiddleware:
    """Give each request an ID, for its answer and the security log (D25, D83).

    Always a new one: a client could otherwise choose what the log says. It
    has the shape of a W3C trace ID; WI-6.12 takes it further.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        new = uuid.uuid4().hex
        request_id.set(new)
        # Also read by the answer to an unexpected error, sent from outside.
        scope.setdefault("state", {})["request_id"] = new

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = new
            await send(message)

        await self.app(scope, receive, send_with_id)


# ---------------------------------------------------------------------------
# Security headers middleware (pure ASGI — no threadpool overhead)
# ---------------------------------------------------------------------------


class SecurityHeadersMiddleware:
    """Set each security header, and ``no-store``, once on every HTTP response.

    Pure ASGI implementation — intercepts the ``http.response.start``
    message and sets headers directly, avoiding the per-request
    ``run_in_threadpool`` overhead of ``BaseHTTPMiddleware``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(_RESPONSE_HEADERS)
            await send(message)

        await self.app(scope, receive, send_with_headers)


class InsecureTransportWarningMiddleware:
    """Log a one-time warning when traffic arrives over HTTP.

    Every installation has sign-ins and EDGAR identities to protect.

    Pure ASGI implementation — reads headers from the scope and never
    wraps the response, unlike ``BaseHTTPMiddleware``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._warned = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not self._warned:
            self._maybe_warn(Headers(scope=scope))
        await self.app(scope, receive, send)

    def _maybe_warn(self, headers: Headers) -> None:
        forwarded_proto = headers.get("x-forwarded-proto")
        if forwarded_proto is None:
            return

        proto = forwarded_proto.split(",", 1)[0].strip().lower()
        if proto != "http":
            return

        self._warned = True
        logger.warning(
            "Insecure transport detected (X-Forwarded-Proto=http): passwords and "
            "EDGAR identities cross the network unencrypted. "
            "Scenarios B and C require TLS; enable HTTPS at the reverse proxy "
            "or launch the API with --ssl-certfile/--ssl-keyfile.",
        )


# ---------------------------------------------------------------------------
# Request body size limit middleware (pure ASGI — no threadpool overhead)
# ---------------------------------------------------------------------------


class ContentSizeLimitMiddleware:
    """Refuse a body larger than the route's limit in the policy table.

    A declared ``Content-Length`` is refused before the body is read. The
    bytes are counted as well, because chunked transfer encoding declares
    no length; past the limit the route's read fails, so the route does not
    run. nginx refuses anything over 1 MiB before that.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = policy_for(scope).body_limit
        too_large = f"The request body is too large. Maximum allowed: {limit:,} bytes."
        declared = Headers(scope=scope).get("content-length")
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                refusal = error_response(
                    400, "invalid_content_length", "The Content-Length header is not a number."
                )
                await refusal(scope, receive, send)
                return
            if length > limit:
                await error_response(413, "payload_too_large", too_large)(scope, receive, send)
                return

        received = 0

        async def receive_with_limit() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # FastAPI passes on an HTTPException raised while it reads.
                    raise HTTPException(413, {"error": "payload_too_large", "message": too_large})
            return message

        await self.app(scope, receive_with_limit, send)


class SessionMiddleware:
    """Look up who sent a request to a route that needs a session (D2, D25, D45).

    Only finds the account or the program's token; the route's role check,
    from the policy table, decides (``require_session``, ``require_admin``,
    ``allow_token()``).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and policy_for(scope).role != "anonymous":
            state = scope.setdefault("state", {})
            try:
                state.update(await run_check(self._look_up, scope))
            except DatabaseUnavailableError as exc:
                await database_unavailable(exc)(scope, receive, send)
                return
        await self.app(scope, receive, send)

    @staticmethod
    def _look_up(scope: Scope) -> dict[str, Any]:
        """The token, the account, or whether nobody can have one because setup is open."""
        connection, endpoint = HTTPConnection(scope), endpoint_name(scope)
        services = scope["app"].state
        sent = sent_token(connection)
        if sent is not None:
            token = machine_token(connection, sent, services.tokens, endpoint)
            return {"account": None, "machine_token": token}
        accounts: AccountStore = services.accounts
        account = session_account(connection, accounts, endpoint)
        return {
            "account": account,
            "machine_token": None,
            "setup_required": account is None and not accounts.setup_complete(),
        }


class OriginCheckMiddleware:
    """Refuse a request from another origin where the policy table asks (S-1.1)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and policy_for(scope).check_origin:
            connection = HTTPConnection(scope)
            if not origin_allowed(connection):
                audit_log(
                    "origin_refused",
                    client_ip=client_address(connection),
                    endpoint=endpoint_name(scope),
                )
                refusal = error_response(
                    403,
                    "origin_refused",
                    "This request did not come from the application's own pages.",
                    hint="Open the application at its own address and try again.",
                )
                await refusal(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Lifespan — initialise singletons, store on app.state
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    Initialise and clean up application-level singletons.

    Heavy imports happen here (not at module top level) to keep
    ``import sec_semantic_search.api.app`` lightweight and avoid
    pulling torch/chromadb at test collection time.

    Startup order:
        1. The column key's service, then the PostgreSQL pool (as the app
           role; refuses to start without either, or on a schema version
           other than its release's), then the data keys, unlocked with it
        2. MetadataRegistry, AccountStore, TokenStore, RateCounters and
           EdgarIdentityStore (on the pool)
        3. ChromaDBClient (ChromaDB — fast; model not loaded yet)
        4. EmbeddingGenerator (lazy — model loads on first use)
        5. SearchEngine (wraps embedder + chroma — fast)
        6. FilingFetcher (fast)
        7. PipelineOrchestrator (wraps fetcher + embedder — fast)
        8. TaskManager (wraps registry + chroma + fetcher + orchestrator)
    """
    check_routes(app.routes)

    from sec_semantic_search.api.tasks import TaskManager
    from sec_semantic_search.database import ChromaDBClient, MetadataRegistry
    from sec_semantic_search.database.postgres import app_target, open_pool
    from sec_semantic_search.database.rate_counters import RateCounters
    from sec_semantic_search.keys import ColumnKeys, open_key_service
    from sec_semantic_search.pipeline import (
        EmbeddingGenerator,
        FilingFetcher,
        PipelineOrchestrator,
    )
    from sec_semantic_search.search import SearchEngine

    logger.info("SEC Semantic Search API starting up (v%s)", __version__)

    settings = get_settings()

    # One pool per process (D69); the registry runs on it.
    key_service = open_key_service()
    db_pool = open_pool(app_target("sec-search-api"))
    try:
        column_keys = ColumnKeys.open(db_pool, key_service)
    except BaseException:
        db_pool.close()
        raise
    registry = MetadataRegistry(db_pool)
    chroma = ChromaDBClient()
    embedder = EmbeddingGenerator()
    search_engine = SearchEngine(embedder=embedder, chroma_client=chroma, registry=registry)
    fetcher = FilingFetcher()
    orchestrator = PipelineOrchestrator(embedder=embedder)
    task_manager = TaskManager(
        registry=registry,
        chroma=chroma,
        fetcher=fetcher,
        orchestrator=orchestrator,
    )

    # Give the TaskManager a reference to the running event loop so
    # worker threads can bridge messages into the asyncio.Queue via
    # call_soon_threadsafe.
    task_manager.set_event_loop(asyncio.get_running_loop())

    app.state.db_pool = db_pool
    app.state.registry = registry
    app.state.accounts = AccountStore(db_pool)
    app.state.tokens = TokenStore(db_pool)
    app.state.rate_counters = RateCounters(db_pool)
    app.state.column_keys = column_keys
    app.state.edgar_identities = EdgarIdentityStore(db_pool, column_keys)
    app.state.chroma = chroma
    app.state.embedder = embedder
    app.state.search_engine = search_engine
    app.state.fetcher = fetcher
    app.state.orchestrator = orchestrator
    app.state.task_manager = task_manager
    app.state.settings = settings

    cleaning = asyncio.create_task(delete_old_counters(app.state.rate_counters))

    logger.info("All singletons initialised. API ready.")
    yield
    logger.info("SEC Semantic Search API shutting down.")
    cleaning.cancel()
    task_manager.shutdown()
    db_pool.close()


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------

health_router = APIRouter()


@health_router.get("/api/health", summary="Health check")
async def health() -> dict[str, str]:
    """Return API liveness status.

    The version is intentionally omitted from this unauthenticated
    endpoint to avoid disclosing it to anonymous clients. Signed-in
    users can obtain the version via ``GET /api/status/``.
    """
    return {"status": "ok"}


def _include(
    application: FastAPI,
    router: APIRouter,
    prefix: str,
    tag: str,
    dependencies: Sequence[Any] = (),
) -> None:
    """Add a router's routes, each with the role check of its row in the table."""
    for route in router.routes:
        assert isinstance(route, APIRoute)
        (method,) = route.methods
        single = APIRouter()
        single.routes.append(route)
        application.include_router(
            single,
            prefix=prefix,
            tags=[tag],
            dependencies=[*role_dependencies(method, prefix + route.path), *dependencies],
            # Every error has the same body (D27).
            responses={"default": {"model": ErrorResponse, "description": "Any error"}},
        )


def create_app() -> FastAPI:
    """
    Create and configure the FastAPI application.

    Returns a fully configured ASGI application with CORS middleware,
    lifespan management, and a health-check endpoint. Route modules
    are included as they are implemented in W1.2–W1.8.
    """
    settings = get_settings()

    application = FastAPI(
        title="SEC Semantic Search API",
        description=(
            "REST API for semantic search over ingested SEC filings "
            "(8-K, 10-K, 10-Q). Wraps the sec-semantic-search Python package "
            "over HTTP."
        ),
        version=__version__,
        # Never served: the API has no open mode (S-1.1). The schema is
        # tracked in frontend/openapi.json (scripts/export_openapi.py).
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    add_error_handlers(application, headers=_RESPONSE_HEADERS)

    # -- Response compression -----------------------------------------------
    # Innermost, so only application responses are compressed and every
    # outer middleware (security headers included) sees the final headers.
    # Filing text compresses several-fold; responses under 1 KB are left
    # alone. No response echoes user input next to a secret, which keeps
    # BREACH-style length attacks out of reach. Level 6 rather than
    # Starlette's default 9: compression runs on the event loop.
    application.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

    # -- The checks before a route, in D25's order ----------------------------
    # The last one added runs first, so read them from the bottom up: request
    # ID, security headers, body size, the address's limit (routes used
    # without a session), session, origin, the account's limit.
    application.add_middleware(RateLimitMiddleware, signed_in=True)
    application.add_middleware(OriginCheckMiddleware)
    application.add_middleware(SessionMiddleware)
    application.add_middleware(RateLimitMiddleware, signed_in=False)
    application.add_middleware(ContentSizeLimitMiddleware)
    application.add_middleware(SecurityHeadersMiddleware)

    # -- Transport security warning -----------------------------------------
    application.add_middleware(InsecureTransportWarningMiddleware)

    # -- CORS ---------------------------------------------------------------
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.api.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Authorization",
            "X-API-Key",
            "X-Admin-Key",
        ],
    )

    # Outside CORS, so a refused preflight has an ID too.
    application.add_middleware(RequestIdMiddleware)

    # -- Routers: each route's role comes from the policy table --------------
    from sec_semantic_search.api.routes.auth import router as auth_router
    from sec_semantic_search.api.routes.filings import router as filings_router
    from sec_semantic_search.api.routes.ingest import router as ingest_router
    from sec_semantic_search.api.routes.profile import router as profile_router
    from sec_semantic_search.api.routes.resources import router as resources_router
    from sec_semantic_search.api.routes.search import router as search_router
    from sec_semantic_search.api.routes.status import router as status_router
    from sec_semantic_search.api.routes.tokens import router as tokens_router
    from sec_semantic_search.api.routes.users import router as users_router
    from sec_semantic_search.api.websocket import router as ws_router

    # The shared key on top of the session goes at WI-2.8.
    shared_key = [Depends(verify_api_key)]
    _include(application, health_router, "", "meta")
    _include(application, auth_router, "/api/auth", "auth")
    _include(application, profile_router, "/api/profile", "profile")
    _include(application, users_router, "/api/users", "users")
    _include(application, tokens_router, "/api/tokens", "tokens")
    _include(application, status_router, "/api/status", "status", shared_key)
    _include(application, filings_router, "/api/filings", "filings", shared_key)
    _include(application, search_router, "/api/search", "search", shared_key)
    _include(application, ingest_router, "/api/ingest", "ingest", shared_key)
    _include(application, resources_router, "/api/resources", "resources", shared_key)
    application.include_router(ws_router, tags=["websocket"])  # checks the session in the handler

    return application


app = create_app()
