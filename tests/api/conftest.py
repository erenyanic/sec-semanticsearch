"""Shared fixtures for API tests."""

from datetime import UTC, datetime

import pytest

from sec_semantic_search.api.app import app
from sec_semantic_search.api.rate_limit import RateLimitMiddleware
from sec_semantic_search.api.session import require_session
from sec_semantic_search.identity import Account

ADMIN = Account(id=1, username="admin", role="admin", updated_at=datetime(2026, 1, 1, tzinfo=UTC))


class _SignedIn:
    """Stands in for ``AccountStore`` where a test is about something else."""

    def session_account(self, _token):
        return ADMIN

    def setup_complete(self):
        return True


@pytest.fixture(autouse=True)
def _signed_in(monkeypatch):
    """Every request comes from a signed-in admin.

    The session itself is tested without this, on a real server and an app
    of its own (``test_sessions.py``, ``test_users.py``).
    """
    monkeypatch.setattr(app.state, "accounts", _SignedIn(), raising=False)
    monkeypatch.setattr(app, "dependency_overrides", _KeepsSession())


class _KeepsSession(dict):
    """Overrides in which the signed-in account outlives a test's ``clear()``."""

    def __init__(self):
        super().__init__({require_session: lambda: ADMIN})

    def clear(self):
        super().clear()
        self[require_session] = lambda: ADMIN


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """Reset the rate limiter before each test to prevent cross-test leaks."""
    middleware = app.middleware_stack
    while middleware is not None:
        if isinstance(middleware, RateLimitMiddleware):
            middleware.reset()
            break
        middleware = getattr(middleware, "app", None)
