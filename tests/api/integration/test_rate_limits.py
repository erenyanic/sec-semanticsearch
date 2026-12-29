"""
Rate limits per account, failed sign-ins and the order of checks (D4, D25).

An app of its own with real accounts and counters on a real server, as in
``test_sessions.py``, but with small limits instead of none.
"""

import asyncio
import logging
import re
import threading
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout
from starlette.websockets import WebSocketDisconnect

from sec_semantic_search.api import rate_limit
from sec_semantic_search.api.app import (
    ContentSizeLimitMiddleware,
    OriginCheckMiddleware,
    RequestIdMiddleware,
    SecurityHeadersMiddleware,
    SessionMiddleware,
    create_app,
)
from sec_semantic_search.api.dependencies import get_edgar_identity
from sec_semantic_search.api.rate_limit import RateLimitMiddleware
from sec_semantic_search.api.session import SESSION_COOKIE
from sec_semantic_search.config import get_settings
from sec_semantic_search.database import MetadataRegistry
from sec_semantic_search.database.postgres import open_pool
from sec_semantic_search.database.rate_counters import RateCounters
from sec_semantic_search.identity import AccountStore, EdgarIdentity, PasswordCheckBusyError
from sec_semantic_search.identity.attempts import PER_ADDRESS, PER_USERNAME
from tests.postgres import point_settings_at, until

pytestmark = [pytest.mark.security, pytest.mark.decision("D4", "D25")]

PASSWORD = "correct horse battery"
WRONG = "not the right password"
OWN = "https://testserver"
FOREIGN = {"origin": "https://evil.example"}


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    """Every limit off; ``limits(general=2)`` turns one on."""
    api = get_settings().api

    def set_limits(**values):
        for bucket, most in values.items():
            monkeypatch.setattr(api, f"rate_limit_{bucket}", most)

    set_limits(search=0, ingest=0, delete=0, general=0)
    return set_limits


def new_api(pool):
    app = create_app()
    app.state.accounts = AccountStore(pool)
    app.state.rate_counters = RateCounters(pool)
    app.state.registry = MetadataRegistry(pool)
    for name in ("chroma", "search_engine", "fetcher", "embedder", "task_manager"):
        setattr(app.state, name, MagicMock())
    app.state.search_engine.search.return_value = []
    app.state.task_manager.create_task.return_value = "a-task"
    app.dependency_overrides[get_edgar_identity] = lambda: EdgarIdentity("Jane", "jane@x.org")
    return app


@pytest.fixture
def api(accounts):
    return new_api(accounts._pool)


@pytest.fixture
def people(accounts):
    """Two admins and a user, by name: their account and a session's token."""
    accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
    accounts.set_password(accounts.invite("mary", "admin").token, PASSWORD)
    accounts.set_password(accounts.invite("john", "user").token, PASSWORD)
    found = {}
    for name in ("jane", "mary", "john"):
        account = accounts.verify_password(name, PASSWORD)
        found[name] = (account, accounts.open_session(account))
    return found


def client(api, people=None, name=None, address="192.0.2.1") -> TestClient:
    headers = {"origin": OWN}
    if name:
        headers["cookie"] = f"{SESSION_COOKIE}={people[name][1]}"
    return TestClient(
        api, base_url=OWN, headers=headers, client=(address, 1), raise_server_exceptions=False
    )


def sign_in(someone: TestClient, name="jane", password=WRONG):
    return someone.post("/api/auth/sign-in", json={"username": name, "password": password})


def answer(response) -> tuple[int, str | None]:
    return response.status_code, response.json()["error"] if response.is_error else None


@pytest.fixture
def log(caplog):
    logger = logging.getLogger("sec_semantic_search")
    logger.addHandler(caplog.handler)
    yield lambda: caplog.text
    logger.removeHandler(caplog.handler)


class TestPerAccount:
    LISTING = "/api/ingest/tasks"

    def test_each_account_has_its_own_from_any_address(self, api, people, limits):
        """An office behind one address shares nothing; changing the address gains nothing."""
        api.state.task_manager.list_tasks.return_value = []
        limits(general=3)
        jane = client(api, people, "jane")
        assert [jane.get(self.LISTING).status_code for _ in range(4)] == [200, 200, 200, 429]
        elsewhere = client(api, people, "jane", address="198.51.100.9")
        refused = elsewhere.get(self.LISTING)
        assert answer(refused) == (429, "rate_limited")
        assert int(refused.headers["retry-after"]) >= 1
        assert refused.json()["hint"] == "Maximum 3 general requests per minute."
        for other in ("mary", "john"):  # another admin, and a user
            assert client(api, people, other).get(self.LISTING).status_code == 200

    def test_it_survives_a_restart_and_holds_across_processes(
        self, accounts, people, limits, registry_database
    ):
        limits(general=2)
        pool = open_pool(registry_database.target(registry_database.roles.app), max_size=2)
        try:
            first = client(new_api(pool), people, "jane")
            assert first.get("/api/auth/session").status_code == 200
            assert first.get("/api/auth/session").status_code == 200
        finally:
            pool.close()  # the first process is gone
        second = client(new_api(accounts._pool), people, "jane")
        assert second.get("/api/auth/session").status_code == 429

    def test_the_buckets_are_separate(self, api, people, limits):
        limits(search=1, general=1)
        john = client(api, people, "john")
        assert john.post("/api/search/", json={"query": "risk"}).status_code == 200
        assert john.post("/api/search/", json={"query": "risk"}).status_code == 429
        assert john.get("/api/auth/session").status_code == 200
        api.state.search_engine.search.assert_called_once()

    def test_both_ingest_routes_share_one(self, api, people, limits):
        """It replaces the cooldown per address."""
        limits(ingest=2)
        john = client(api, people, "john")
        body = {"tickers": ["AAPL"], "form_types": ["10-K"]}
        routes = ("add", "batch", "add", "batch")
        statuses = [john.post(f"/api/ingest/{route}", json=body).status_code for route in routes]
        assert statuses == [202, 202, 429, 429]
        assert api.state.task_manager.create_task.call_count == 2

    def test_zero_is_no_limit_and_counts_nothing(self, api, people, registry_database):
        john = client(api, people, "john")
        assert {john.get("/api/auth/session").status_code for _ in range(5)} == {200}
        with registry_database.superuser() as conn:
            assert conn.execute("SELECT count(*) FROM rate_counters").fetchone() == (0,)


class TestBeforeSignIn:
    def test_by_address(self, api, limits, people):
        limits(general=2)
        here = client(api)
        assert here.post("/api/auth/sign-out").status_code == 204
        assert answer(here.get("/api/nothing-here")) == (404, "not_found")
        assert answer(sign_in(here, password=PASSWORD)) == (429, "rate_limited")
        there = client(api, address="198.51.100.9")
        assert sign_in(there, password=PASSWORD).status_code == 200
        # The address's count is not the signed-in account's.
        assert client(api, people, "jane").get("/api/auth/session").status_code == 200

    def test_the_health_check_is_not_counted_and_needs_no_database(self, limits):
        limits(general=1)
        app = create_app()  # with neither accounts nor counters
        assert {client(app).get("/api/health").status_code for _ in range(5)} == {200}

    def test_an_address_of_any_length(self, api, limits):
        """uvicorn passes on whatever a client writes as its address (AD#33)."""
        limits(general=1)
        long = client(api, address="x" * 60_000)
        assert long.post("/api/auth/sign-out").status_code == 204
        assert long.post("/api/auth/sign-out").status_code == 429


class TestFailedSignIns:
    def fail(self, api, name="jane", times=PER_USERNAME.most):
        """Each from another address, as a distributed attack does."""
        for number in range(times):
            assert sign_in(client(api, address=f"198.51.100.{number}"), name).status_code == 401

    def test_they_lock_the_username(self, api, people):
        self.fail(api)
        refused = sign_in(client(api), password=PASSWORD)  # now even the right one
        assert answer(refused) == (429, "too_many_failed_sign_ins")
        assert 1 <= int(refused.headers["retry-after"]) <= 2 * PER_USERNAME.seconds
        assert "set-cookie" not in refused.headers
        assert sign_in(client(api), "mary", PASSWORD).status_code == 200
        # Whoever is signed in already stays so.
        assert client(api, people, "jane").get("/api/auth/session").status_code == 200

    def test_an_unknown_username_locks_alike(self, api, people):
        """The answers do not say which usernames exist."""
        jane, nobody = (sign_in(client(api), name) for name in ("jane", "nobody"))
        assert (jane.status_code, jane.text) == (nobody.status_code, nobody.text)
        assert jane.status_code == 401
        for _ in range(PER_USERNAME.most - 1):
            self.fail(api, "jane", 1)
            self.fail(api, "nobody", 1)

        # The wait gets shorter while the test runs, so the real account is
        # asked before and after: the unknown one's must lie between.
        answers = [sign_in(client(api), name) for name in ("jane", "nobody", "jane")]
        before, unknown, after = (int(a.headers["retry-after"]) for a in answers)
        assert before >= unknown >= after
        said = {
            (a.status_code, re.sub(r"in \d+ minutes?", "in N minutes", a.text)) for a in answers
        }
        ((status, text),) = said
        assert status == 429 and "in N minutes" in text

    def test_a_locked_username_costs_no_password_check(self, api, people, monkeypatch):
        self.fail(api)
        monkeypatch.setattr(api.state.accounts, "verify_password", MagicMock())
        assert sign_in(client(api)).status_code == 429
        api.state.accounts.verify_password.assert_not_called()

    def test_successes_do_not_count(self, api, people):
        here = client(api)
        for _ in range(PER_USERNAME.most + 2):
            assert sign_in(here, password=PASSWORD).status_code == 200

    def test_a_busy_server_is_not_a_failed_attempt(self, api, people, monkeypatch):
        busy = MagicMock(side_effect=PasswordCheckBusyError("busy"))
        monkeypatch.setattr(api.state.accounts, "verify_password", busy)
        for _ in range(PER_USERNAME.most + 1):
            assert answer(sign_in(client(api))) == (503, "sign_in_busy")

    def test_the_address_is_a_second_guard(self, api, people, monkeypatch):
        monkeypatch.setattr(api.state.accounts, "verify_password", lambda *_: None)
        here = client(api)
        for number in range(PER_ADDRESS.most):
            assert sign_in(here, f"user{number}").status_code == 401
        assert answer(sign_in(here)) == (429, "too_many_failed_sign_ins")

    def test_a_wrong_current_password_counts_too(self, api, people):
        jane = client(api, people, "jane")
        change = {"current_password": WRONG, "new_password": PASSWORD[::-1]}
        self.fail(api, times=PER_USERNAME.most - 1)
        assert answer(
            jane.post("/api/auth/change-password", json={**change, "new_password": "short"})
        ) == (400, "password_refused")  # not a wrong password
        assert answer(jane.post("/api/auth/change-password", json=change)) == (
            403,
            "wrong_password",
        )
        right = {**change, "current_password": PASSWORD}
        locked = (429, "too_many_failed_sign_ins")
        assert answer(jane.post("/api/auth/change-password", json=right)) == locked
        assert answer(sign_in(client(api), password=PASSWORD)) == locked

    def test_an_admins_link_opens_it_again(self, api, people):
        self.fail(api, "john")
        john = people["john"][0].id
        link = client(api, people, "jane").post(f"/api/users/{john}/link").json()["token"]
        body = {"token": link, "password": PASSWORD}
        assert client(api).post("/api/auth/set-password", json=body).status_code == 200
        assert sign_in(client(api), "john", PASSWORD).status_code == 200


class TestTheOrderOfChecks:
    """ID, headers, body, address, session, origin, account, route."""

    def test_as_installed(self, api):
        named = {
            RequestIdMiddleware,
            SecurityHeadersMiddleware,
            ContentSizeLimitMiddleware,
            RateLimitMiddleware,
            SessionMiddleware,
            OriginCheckMiddleware,
        }
        assert [
            (m.cls, m.kwargs.get("signed_in")) for m in api.user_middleware if m.cls in named
        ] == [
            (RequestIdMiddleware, None),
            (SecurityHeadersMiddleware, None),
            (ContentSizeLimitMiddleware, None),
            (RateLimitMiddleware, False),
            (SessionMiddleware, None),
            (OriginCheckMiddleware, None),
            (RateLimitMiddleware, True),
        ]

    def test_body_then_address_then_origin(self, api, limits):
        limits(general=1)
        here = client(api)
        url, big = "/api/auth/sign-in", b"x" * 70_000
        assert answer(here.post(url, content=big, headers=FOREIGN))[0] == 413  # not counted
        assert answer(here.post(url, headers=FOREIGN)) == (403, "origin_refused")
        assert answer(here.post(url, headers=FOREIGN)) == (429, "rate_limited")
        assert answer(here.post(url, content=big))[0] == 413

    def test_session_then_origin_then_account_then_route(self, api, people, limits, monkeypatch):
        limits(delete=1)
        john = client(api, people, "john")
        url = "/api/filings/0000320193-24-000001"
        for _ in range(3):  # a foreign page cannot use up his limit
            assert answer(john.delete(url, headers=FOREIGN)) == (403, "origin_refused")
        assert answer(john.delete(url)) == (403, "admin_role_required")
        assert answer(john.delete(url)) == (429, "rate_limited")
        pool = MagicMock()
        pool.connection.side_effect = PoolTimeout("no connection")
        monkeypatch.setattr(api.state, "accounts", AccountStore(pool))
        assert answer(john.delete(url, headers=FOREIGN)) == (503, "database_unavailable")

    def test_every_answer_has_an_id_and_the_headers(self, api, people, limits, monkeypatch):
        limits(general=1)
        here = client(api)
        jane = client(api, people, "jane")
        monkeypatch.setattr(api.state.registry, "get_filing", MagicMock(side_effect=RuntimeError))
        answers = [
            here.get("/api/health"),
            here.post("/api/auth/sign-in", content=b"x" * 70_000),
            here.post("/api/auth/sign-out", headers=FOREIGN),
            here.post("/api/auth/sign-out"),
            jane.get("/api/filings/0000320193-24-000001"),
            jane.get("/api/auth/session"),
        ]
        assert [a.status_code for a in answers] == [200, 413, 403, 429, 500, 429]
        ids = set()
        for response in answers:
            (request_id,) = response.headers.get_list("x-request-id")
            assert len(request_id) == 32 and int(request_id, 16)
            ids.add(request_id)
            assert response.headers["x-content-type-options"] == "nosniff"
        assert len(ids) == len(answers)

    def test_the_client_does_not_choose_the_id(self, api):
        chosen = {"x-request-id": "f" * 32}
        given = client(api).get("/api/health", headers=chosen).headers.get_list("x-request-id")
        assert given != ["f" * 32] and len(given) == 1

    def test_the_checks_have_threads_of_their_own(self, api, people, limits, monkeypatch):
        """Otherwise 40 long searches would keep anyone's session from being read."""
        limits(general=100)
        used = []

        def recording(store, name):
            real = getattr(store, name)

            def call(*args):
                used.append((name, threading.current_thread().name))
                return real(*args)

            monkeypatch.setattr(store, name, call)

        recording(api.state.accounts, "session_account")
        recording(api.state.rate_counters, "count")
        assert client(api, people, "jane").get("/api/auth/session").status_code == 200
        assert [name for name, _ in used] == ["session_account", "count"]
        assert all(thread.startswith("request-check") for _, thread in used)


@pytest.mark.decision("D74")
class TestWithoutTheDatabase:
    @pytest.mark.parametrize("lost", ["accounts", "rate_counters"])
    def test_503_at_every_check(self, api, people, limits, monkeypatch, lost):
        """Never let through uncounted, and never a 401."""
        limits(general=5, search=5)
        pool = MagicMock()
        pool.connection.side_effect = PoolTimeout("no connection")
        monkeypatch.setattr(
            api.state, lost, {"accounts": AccountStore, "rate_counters": RateCounters}[lost](pool)
        )
        jane = client(api, people, "jane")
        answers = [
            jane.get("/api/auth/session"),
            jane.post("/api/search/", json={"query": "risk"}),
            sign_in(client(api), password=PASSWORD),
        ]
        if lost == "rate_counters":
            answers.append(client(api).get("/api/nothing-here"))
        for response in answers:
            assert answer(response) == (503, "database_unavailable")
            assert response.headers["retry-after"] == "5"
        api.state.search_engine.search.assert_not_called()


class TestTheSecurityLog:
    """Refused credentials, with the endpoint and the address (S-1.4 d)."""

    def test_a_failed_sign_in_names_the_account_never_what_was_typed(self, api, people, log):
        jane = people["jane"][0].id
        refused = sign_in(client(api, address="203.0.113.7"))
        line = "action=sign_in_failed client=203.0.113.7 endpoint=POST /api/auth/sign-in"
        assert f"{line} account={jane} request={refused.headers['x-request-id']}" in log()
        sign_in(client(api, address="203.0.113.7"), name=PASSWORD)
        assert f"{line} account=unknown" in log()
        for _ in range(PER_USERNAME.most):
            sign_in(client(api, address="203.0.113.7"), name=PASSWORD)
        assert "action=sign_in_limit_reached client=203.0.113.7" in log()
        assert PASSWORD not in log() and WRONG not in log()

    def test_a_refused_session(self, api, log):
        filing = "/api/filings/0000320193-24-000001"
        stranger = client(api, address="203.0.113.7")
        stranger.get(filing)
        assert "session_refused" not in log()  # nothing was presented
        token = "made-up-session-token"
        stranger.get(filing, headers={"cookie": f"{SESSION_COOKIE}={token}"})
        where = "client=203.0.113.7 endpoint=GET /api/filings/{accession}"
        assert f"action=session_refused {where}" in log()
        for private in (token, "0000320193"):
            assert private not in log()

    def test_a_refused_websocket(self, api, people, log):
        with client(api).websocket_connect(
            "wss://testserver/ws/ingest/some-task",
            headers={"origin": OWN, "cookie": f"{SESSION_COOKIE}=made-up"},
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        assert closed.value.code == 4001
        assert "action=session_refused" in log()
        assert "endpoint=WEBSOCKET /ws/ingest/{task_id}" in log()

    def test_a_reached_limit_names_the_account(self, api, people, limits, log):
        limits(general=1)
        jane = client(api, people, "jane")
        for _ in range(2):
            jane.get("/api/filings/0000320193-24-000001")
        assert f"Rate limit exceeded: general, account={people['jane'][0].id}" in log()
        assert "0000320193" not in log()


class TestCleaning:
    async def _run(self, counters, rounds: int, monkeypatch):
        monkeypatch.setattr(rate_limit, "CLEANUP_SECONDS", 0.01)
        task = asyncio.create_task(rate_limit.delete_old_counters(counters))
        for _ in range(500):
            if counters.delete_old.call_count >= rounds or task.done():
                break
            await asyncio.sleep(0.01)
        assert not task.done()
        task.cancel()

    def test_an_outage_does_not_end_it(self, monkeypatch, log):
        pool = MagicMock()
        pool.connection.side_effect = PoolTimeout("no connection")
        counters = MagicMock(delete_old=MagicMock(side_effect=RateCounters(pool).delete_old))
        asyncio.run(self._run(counters, 3, monkeypatch))
        assert "Old rate counters were not deleted" in log()

    def test_the_api_starts_it(self, role_database, tmp_path, monkeypatch):
        point_settings_at(role_database, tmp_path, monkeypatch)
        monkeypatch.setattr(get_settings().database, "chroma_path", str(tmp_path / "chroma"))
        monkeypatch.setattr(rate_limit, "CLEANUP_SECONDS", 0.05)

        def rows(statement: str):
            with role_database.superuser() as conn:
                return conn.execute(statement)

        rows("INSERT INTO rate_counters VALUES ('general', 'old', now() - interval '1 day', 1)")
        with TestClient(create_app()):
            assert until(lambda: rows("SELECT FROM rate_counters").rowcount == 0)

    def test_once_a_minute(self):
        assert rate_limit.CLEANUP_SECONDS == 60
