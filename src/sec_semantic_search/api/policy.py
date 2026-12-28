"""
The route policy table: what every route of the API requires (D27, D3).

One row per route: the role, the rate limit it counts against, the largest
request body, and whether the request must come from the product's own pages.
``create_app()`` takes each route's role from here, the middlewares read the
rest through ``policy_for()``, and ``check_routes()`` stops the start if any
route is served without its row or its role check.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import Depends
from fastapi.routing import APIRoute, APIWebSocketRoute
from starlette.routing import BaseRoute, compile_path
from starlette.types import Scope

from sec_semantic_search.api.session import allow_token, require_admin, require_session

#: ``user`` is every signed-in account, admins included.
type RequiredRole = Literal["anonymous", "user", "admin"]
type Bucket = Literal["search", "ingest", "delete", "general"]

#: Routes that read no body; some clients send an empty JSON object.
_NO_BODY = 1024
#: The largest valid sign-in, search or list of filings fits several times.
_JSON_BODY = 64 * 1024

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    """One row of the table."""

    role: RequiredRole
    bucket: Bucket | None
    #: Bytes.
    body_limit: int = _NO_BODY
    #: On for every route that changes data, and for search: it runs the
    #: model and uses up the signed-in user's rate limit.
    check_origin: bool = True
    #: Lets a token with this permission use the route as well (D45); one of
    #: ``PERMISSIONS`` in ``identity/tokens.py``. No other route takes a token.
    permission: str | None = None


def _read(role: RequiredRole) -> RoutePolicy:
    return RoutePolicy(role, "general", check_origin=False)


ROUTES: dict[tuple[str, str], RoutePolicy] = {
    # Not counted against a limit, so it answers while the database is away.
    ("GET", "/api/health"): RoutePolicy("anonymous", None, check_origin=False),
    # Sign-in, and the user's own password and sessions
    ("POST", "/api/auth/sign-in"): RoutePolicy("anonymous", "general", _JSON_BODY),
    ("POST", "/api/auth/sign-out"): RoutePolicy("anonymous", "general"),
    ("POST", "/api/auth/set-password"): RoutePolicy("anonymous", "general", _JSON_BODY),
    ("GET", "/api/auth/session"): _read("user"),
    ("POST", "/api/auth/sign-out-everywhere"): RoutePolicy("user", "general"),
    ("POST", "/api/auth/change-password"): RoutePolicy("user", "general", _JSON_BODY),
    # The user's own profile
    ("GET", "/api/profile/edgar-identity"): _read("user"),
    ("POST", "/api/profile/edgar-identity"): RoutePolicy("user", "general", _JSON_BODY),
    ("DELETE", "/api/profile/edgar-identity"): RoutePolicy("user", "general"),
    # User administration
    ("GET", "/api/users/"): _read("admin"),
    ("POST", "/api/users/"): RoutePolicy("admin", "general", _JSON_BODY),
    ("POST", "/api/users/{user_id}/link"): RoutePolicy("admin", "general"),
    ("POST", "/api/users/{user_id}/role"): RoutePolicy("admin", "general", _JSON_BODY),
    ("POST", "/api/users/{user_id}/disable"): RoutePolicy("admin", "general"),
    ("POST", "/api/users/{user_id}/enable"): RoutePolicy("admin", "general"),
    ("DELETE", "/api/users/{user_id}"): RoutePolicy("admin", "delete"),
    # Tokens for programs
    ("GET", "/api/tokens/"): _read("admin"),
    ("POST", "/api/tokens/"): RoutePolicy("admin", "general", _JSON_BODY),
    ("POST", "/api/tokens/{token_id}/revoke"): RoutePolicy("admin", "general"),
    # Filings: a delete affects everyone, so all of them are the admins'
    ("GET", "/api/status/"): _read("user"),
    ("GET", "/api/filings/"): _read("user"),
    ("GET", "/api/filings/{accession}"): _read("user"),
    ("DELETE", "/api/filings/{accession}"): RoutePolicy("admin", "delete"),
    ("POST", "/api/filings/delete-by-ids"): RoutePolicy("admin", "delete", _JSON_BODY),
    ("POST", "/api/filings/bulk-delete"): RoutePolicy("admin", "delete", _JSON_BODY),
    ("DELETE", "/api/filings/"): RoutePolicy("admin", "delete"),
    # Search and ingest
    ("POST", "/api/search/"): RoutePolicy("user", "search", _JSON_BODY),
    ("POST", "/api/ingest/add"): RoutePolicy("user", "ingest", _JSON_BODY),
    ("POST", "/api/ingest/batch"): RoutePolicy("user", "ingest", _JSON_BODY),
    ("GET", "/api/ingest/tasks"): _read("user"),
    ("GET", "/api/ingest/tasks/{task_id}"): _read("user"),
    ("DELETE", "/api/ingest/tasks/{task_id}"): RoutePolicy("user", "delete"),
    # The handler checks the session and the origin itself, until step 6.
    ("WEBSOCKET", "/ws/ingest/{task_id}"): RoutePolicy("user", None),
    # The embedding model
    ("GET", "/api/resources/gpu"): _read("user"),
    ("DELETE", "/api/resources/gpu"): RoutePolicy("admin", "delete"),
}

_ROLE_DEPENDENCIES = {"anonymous": None, "user": require_session, "admin": require_admin}

#: Matched as the router does it, with the same patterns.
_PATTERNS = [(method, path, compile_path(path)[0], row) for (method, path), row in ROUTES.items()]


def role_dependencies(method: str, path: str) -> Sequence[Any]:
    """What enforces the route's role; a route without a row is refused."""
    if (method, path) not in ROUTES:
        raise RuntimeError(f"{method} {path} is not in the route policy table")
    row = ROUTES[method, path]
    if row.permission is not None:
        return [Depends(allow_token(row.permission, row.role))]
    check = _ROLE_DEPENDENCIES[row.role]
    return [Depends(check)] if check is not None else []


def check_routes(routes: Sequence[BaseRoute]) -> None:
    """Refuse to serve a route that the table does not cover (D27).

    Looks at what is really registered, however it was added: a route put on
    the application directly would otherwise answer everyone.
    """
    for route in routes:
        if isinstance(route, APIWebSocketRoute):
            if ("WEBSOCKET", route.path) in ROUTES:
                continue  # the handler checks the session itself
        elif isinstance(route, APIRoute):
            attached = {dependency.dependency for dependency in route.dependencies}
            required = {
                needed.dependency
                for method in route.methods
                for needed in role_dependencies(method, route.path)
            }
            if required <= attached:
                continue
        raise RuntimeError(f"{getattr(route, 'path', route)} is served without its role check")


def policy_for(scope: Scope) -> RoutePolicy:
    """The row of an HTTP request, before the router has seen it.

    An address or method without a route gets the strictest limits; the
    router then answers 404 or 405.
    """
    method, path = scope["method"], scope["path"]
    for row_method, _, pattern, row in _PATTERNS:
        if row_method == method and pattern.match(path):
            return row
    return RoutePolicy(
        "anonymous",
        "general" if path.startswith("/api/") else None,
        check_origin=method not in _SAFE_METHODS,
    )


def endpoint_name(scope: Scope) -> str:
    """The route a request asks for, for the log: without the IDs in its path (D83)."""
    method = "WEBSOCKET" if scope["type"] == "websocket" else scope["method"]
    for row_method, path, pattern, _ in _PATTERNS:
        if row_method == method and pattern.match(scope["path"]):
            return f"{method} {path}"
    return f"{method} (no such route)"
