"""Shared fixtures for API tests."""

from datetime import UTC, datetime

import pytest

from sec_semantic_search.api.app import app
from sec_semantic_search.api.session import require_session
from sec_semantic_search.identity import Account
from tests.helpers import OWNER

ADMIN = Account(id=1, username="admin", role="admin", updated_at=datetime(2026, 1, 1, tzinfo=UTC))


class _SignedIn:
    """Stands in for ``AccountStore`` where a test is about something else."""

    def session_account(self, _token):
        return ADMIN

    def setup_complete(self):
        return True


class _NoLimits:
    """Stands in for ``RateCounters``: nothing is counted (``test_rate_limits.py`` does)."""

    def count(self, *_limits):
        return []

    def give_back(self, _counted):
        pass


class _HasIdentity:
    """Stands in for ``EdgarIdentityStore`` (``test_edgar_identity.py`` uses the real one)."""

    def get(self, _account_id):
        return OWNER


@pytest.fixture(autouse=True)
def _signed_in(monkeypatch):
    """Every request comes from a signed-in admin with an EDGAR identity.

    The session itself is tested without this, on a real server and an app
    of its own (``test_sessions.py``, ``test_users.py``), and so are the
    rate limits (``test_rate_limits.py``).
    """
    monkeypatch.setattr(app.state, "rate_counters", _NoLimits(), raising=False)
    monkeypatch.setattr(app.state, "accounts", _SignedIn(), raising=False)
    monkeypatch.setattr(app.state, "edgar_identities", _HasIdentity(), raising=False)
    monkeypatch.setattr(app, "dependency_overrides", _KeepsSession())


class _KeepsSession(dict):
    """Overrides in which the signed-in account outlives a test's ``clear()``."""

    def __init__(self):
        super().__init__({require_session: lambda: ADMIN})

    def clear(self):
        super().clear()
        self[require_session] = lambda: ADMIN
