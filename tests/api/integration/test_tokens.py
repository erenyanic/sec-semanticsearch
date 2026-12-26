"""
What a program's token opens, and its administration (D45).

An app of its own with real accounts, tokens and counters, as in
``test_sessions.py``. The product has no permission before step 6, so the
tests give one to two of its routes.
"""

import dataclasses
import logging
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from sec_semantic_search.api import policy
from sec_semantic_search.api.app import create_app
from sec_semantic_search.api.policy import ROUTES, check_routes
from sec_semantic_search.api.session import SESSION_COOKIE
from sec_semantic_search.config import get_settings
from sec_semantic_search.database import MetadataRegistry
from sec_semantic_search.database.rate_counters import RateCounters
from sec_semantic_search.identity import PERMISSIONS, TOKEN_PREFIX, TokenStore

pytestmark = [pytest.mark.security, pytest.mark.decision("D45")]

PASSWORD = "correct horse battery"
OWN = "https://testserver"

READ, UNLOAD = "test:read", "test:unload"
#: Which route each permission opens: one for every user, one for admins.
OPENS = {("GET", "/api/filings/"): READ, ("DELETE", "/api/resources/gpu"): UNLOAD}


@pytest.fixture
def new_api(accounts, monkeypatch):
    """Builds the app; every rate limit off."""
    settings = get_settings().api
    monkeypatch.setattr(settings, "key", None)
    monkeypatch.setattr(settings, "admin_key", None)
    for bucket in ("search", "ingest", "delete", "general"):
        monkeypatch.setattr(settings, f"rate_limit_{bucket}", 0)

    def build():
        app = create_app()
        app.state.accounts = accounts
        app.state.tokens = TokenStore(accounts._pool)
        app.state.rate_counters = RateCounters(accounts._pool)
        app.state.registry = MetadataRegistry(accounts._pool)
        for name in ("chroma", "search_engine", "fetcher", "embedder", "task_manager"):
            setattr(app.state, name, MagicMock())
        app.state.task_manager.has_active_task.return_value = False
        return app

    return build


@pytest.fixture
def api(new_api, monkeypatch):
    for permission in (READ, UNLOAD):
        monkeypatch.setitem(PERMISSIONS, permission, f"Opens {permission}")
    for route, permission in OPENS.items():
        row = dataclasses.replace(ROUTES[route], permission=permission)
        monkeypatch.setitem(ROUTES, route, row)
    return new_api()


@pytest.fixture
def cookie(accounts) -> str:
    """An admin's session."""
    accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
    return accounts.open_session(accounts.verify_password("jane", PASSWORD))


def client(api, **headers) -> TestClient:
    return TestClient(api, base_url=OWN, headers=headers, raise_server_exceptions=False)


@pytest.fixture
def admin(api, cookie) -> TestClient:
    return client(api, origin=OWN, cookie=f"{SESSION_COOKIE}={cookie}")


def create(admin: TestClient, name="scraper", permission=READ, days=None):
    body = {"name": name, "permission": permission, "expires_in_days": days}
    return admin.post("/api/tokens/", json=body)


def program(api, token: str, scheme="Bearer") -> TestClient:
    return client(api, authorization=f"{scheme} {token}")


def answer(response) -> tuple[int, str | None]:
    return response.status_code, response.json()["error"] if response.is_error else None


def closed_routes() -> list[tuple[str, str]]:
    return [r for r, row in ROUTES.items() if row.role != "anonymous" and r[0] != "WEBSOCKET"]


def call(someone: TestClient, method: str, path: str):
    path = path.replace("{user_id}", "1").replace("{token_id}", "1")
    return someone.request(method, path.replace("{", "").replace("}", ""))


@pytest.fixture
def log(caplog):
    logger = logging.getLogger("sec_semantic_search")
    level = logger.level
    logger.addHandler(caplog.handler)
    logger.setLevel(logging.DEBUG)
    yield lambda: caplog.text
    logger.setLevel(level)
    logger.removeHandler(caplog.handler)


class TestWhatATokenOpens:
    @pytest.mark.parametrize("mine", [READ, UNLOAD])
    def test_the_routes_of_its_permission_and_no_other(self, api, admin, mine):
        """An admin route too, if the permission names it; never by a role."""
        token = create(admin, permission=mine).json()["token"]
        scraper = program(api, token)
        for method, path in closed_routes():
            got = answer(call(scraper, method, path))
            if OPENS.get((method, path)) == mine:
                assert got[0] == 200, (path, got)
            else:
                assert got == (403, "token_permission_refused"), path

    def test_people_still_use_those_routes_by_their_role(self, api, admin, accounts):
        accounts.set_password(accounts.invite("john", "user").token, PASSWORD)
        session = accounts.open_session(accounts.verify_password("john", PASSWORD))
        john = client(api, origin=OWN, cookie=f"{SESSION_COOKIE}={session}")
        assert john.get("/api/filings/").status_code == 200
        assert answer(john.delete("/api/resources/gpu")) == (403, "admin_role_required")
        assert admin.delete("/api/resources/gpu").status_code == 200
        assert answer(client(api).get("/api/filings/")) == (401, "not_signed_in")

    def test_without_a_permission_in_the_table_it_opens_nothing(self, new_api, cookie, accounts):
        """The product as it ships."""
        app = new_api()
        with accounts._pool.connection() as conn:
            conn.execute(
                "INSERT INTO api_tokens (name, permission, token_hash)"
                " VALUES ('old', 'user', sha256(%s))",
                [f"{TOKEN_PREFIX}x".encode()],
            )
        for method, path in closed_routes():
            got = answer(call(program(app, f"{TOKEN_PREFIX}x"), method, path))
            assert got == (403, "token_permission_refused"), path

    def test_the_permissions_and_the_table_name_the_same(self):
        """A step that adds one adds the other; no open route has one."""
        rows = [row for row in ROUTES.values() if row.permission is not None]
        assert {row.permission for row in rows} == set(PERMISSIONS)
        assert all(row.role != "anonymous" for row in rows)

    @pytest.mark.decision("D27")
    def test_the_start_needs_the_token_check(self, api, monkeypatch):
        check_routes(api.routes)
        route = ("GET", "/api/filings/")
        row = dataclasses.replace(ROUTES[route], permission=UNLOAD)
        monkeypatch.setitem(policy.ROUTES, route, row)
        with pytest.raises(RuntimeError, match="/api/filings/ is served without its role check"):
            check_routes(api.routes)


class TestNoUserInterface:
    def test_a_token_opens_no_session(self, api, admin):
        token = create(admin).json()["token"]
        scraper = program(api, token)
        asked = scraper.get("/api/auth/session")
        assert answer(asked) == (403, "token_permission_refused")
        attempts = [
            asked,
            scraper.post("/api/auth/sign-in", json={"username": "jane", "password": token}),
            scraper.post("/api/auth/sign-in", json={"username": "scraper", "password": token}),
            scraper.post("/api/auth/set-password", json={"token": token, "password": PASSWORD}),
        ]
        assert [a.status_code for a in attempts] == [403, 401, 401, 401]
        assert not any("set-cookie" in a.headers for a in attempts)
        as_cookie = client(api, cookie=f"{SESSION_COOKIE}={token}")
        assert answer(as_cookie.get("/api/filings/")) == (401, "not_signed_in")

    def test_a_session_is_no_token(self, api, cookie):
        for value in (cookie, TOKEN_PREFIX + cookie):
            assert program(api, value).get("/api/filings/").status_code == 401

    def test_nor_the_progress_of_an_ingest(self, api, admin):
        token = create(admin).json()["token"]
        path, own = "wss://testserver/ws/ingest/a-task", {"origin": OWN}
        with program(api, token).websocket_connect(path, headers=own) as ws:
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        assert closed.value.code == 4001
        api.state.task_manager.get_task.assert_not_called()

    def test_with_a_cookie_beside_it_it_is_still_only_the_token(self, api, admin, cookie):
        token = create(admin).json()["token"]
        both = client(api, authorization=f"Bearer {token}", cookie=f"{SESSION_COOKIE}={cookie}")
        assert both.get("/api/filings/").status_code == 200
        assert answer(both.get("/api/users/")) == (403, "token_permission_refused")


class TestARefusedToken:
    def test_revoked_expired_and_unknown_look_the_same(self, api, admin, registry_database):
        revoked, expired = create(admin, "one"), create(admin, "two", days=1)
        tokens = [revoked.json()["token"], expired.json()["token"]]
        for token in tokens:
            assert program(api, token).get("/api/filings/").status_code == 200
        ids = {t["name"]: t["id"] for t in admin.get("/api/tokens/").json()["tokens"]}
        assert admin.post(f"/api/tokens/{ids['one']}/revoke").status_code == 204
        with registry_database.superuser() as conn:
            conn.execute("UPDATE api_tokens SET expires_at = now() WHERE name = 'two'")
        answers = [
            program(api, token).get("/api/filings/")
            for token in (*tokens, f"{TOKEN_PREFIX}made-up", f"{TOKEN_PREFIX}{'x' * 5000}")
        ]
        assert {answer(a) for a in answers} == {(401, "invalid_token")}
        assert len({a.text for a in answers}) == 1

    def test_the_header_s_other_forms(self, api, admin, cookie):
        token = create(admin).json()["token"]
        for scheme in ("bearer", "BEARER", "Bearer "):
            assert program(api, token, scheme).get("/api/filings/").status_code == 200
        assert answer(program(api, token, "Basic").get("/api/filings/")) == (401, "not_signed_in")
        # A proxy's own header is none of ours: people behind it can sign in.
        session = {"cookie": f"{SESSION_COOKIE}={cookie}"}
        foreign = program(api, "eyJhbGciOi.the-proxy-s.token")
        assert foreign.get("/api/filings/", headers=session).status_code == 200
        assert answer(foreign.get("/api/filings/")) == (401, "not_signed_in")

    @pytest.mark.decision("D4")
    def test_the_log_has_the_route_but_no_token(self, api, admin, log):
        token = create(admin).json()["token"]
        program(api, token).get("/api/filings/0000320193-24-000001")
        program(api, f"{TOKEN_PREFIX}made-up").get("/api/filings/0000320193-24-000001")
        text = log()
        assert "action=token_created" in text and "account=1 token=1" in text
        assert "action=token_permission_refused" in text
        lines = [line for line in text.splitlines() if "action=token_refused" in line]
        assert len(lines) == 1 and "endpoint=GET /api/filings/{accession}" in lines[0]
        assert token[: len(TOKEN_PREFIX) + 6] not in text and "made-up" not in text
        assert "0000320193" not in text

    @pytest.mark.decision("D74")
    def test_an_outage_is_503_not_401(self, api, admin):
        token = create(admin).json()["token"]
        api.state.tokens._pool.close()
        got = program(api, token).get("/api/filings/")
        assert answer(got) == (503, "database_unavailable")


@pytest.mark.decision("D4")
class TestTheLimit:
    def test_each_token_has_its_own(self, api, admin, monkeypatch):
        """Like an account's, and apart from its creator's."""
        first, second = (program(api, create(admin, n).json()["token"]) for n in ("a", "b"))
        monkeypatch.setattr(get_settings().api, "rate_limit_general", 2)
        assert [first.get("/api/filings/").status_code for _ in range(3)] == [200, 200, 429]
        assert second.get("/api/filings/").status_code == 200
        assert admin.get("/api/filings/").status_code == 200

    def test_refused_requests_count_too(self, api, admin, monkeypatch):
        scraper = program(api, create(admin).json()["token"])
        monkeypatch.setattr(get_settings().api, "rate_limit_general", 2)
        assert [scraper.get("/api/users/").status_code for _ in range(3)] == [403, 403, 429]


class TestAdministration:
    def test_create_list_and_revoke(self, api, admin):
        created = create(admin, days=30)
        assert created.status_code == 201
        assert set(created.json()) == {"name", "token", "expires_at"}
        token = created.json()["token"]
        listed = admin.get("/api/tokens/")
        assert token not in listed.text and "hash" not in listed.text
        (row,) = listed.json()["tokens"]
        assert (row["name"], row["permission"], row["status"]) == ("scraper", READ, "active")
        assert row["created_by"] == "jane" and row["last_used_at"] is None
        assert [p["name"] for p in listed.json()["permissions"]] == [READ, UNLOAD]
        program(api, token).get("/api/filings/")
        assert admin.get("/api/tokens/").json()["tokens"][0]["last_used_at"] is not None
        assert admin.post(f"/api/tokens/{row['id']}/revoke").status_code == 204
        assert admin.get("/api/tokens/").json()["tokens"][0]["status"] == "revoked"

    def test_what_is_refused(self, admin):
        assert answer(create(admin, permission="admin")) == (400, "unknown_permission")
        assert answer(create(admin, name="<b>")) == (400, "token_name_refused")
        for days in (0, -1, 3651, 10**12, "soon"):
            assert answer(create(admin, days=days)) == (422, "invalid_request")
        # Whether it expires has to be said.
        silent = admin.post("/api/tokens/", json={"name": "scraper", "permission": READ})
        assert answer(silent) == (422, "invalid_request")
        assert create(admin).status_code == 201
        assert answer(create(admin)) == (409, "token_name_taken")
        assert answer(admin.post("/api/tokens/99/revoke")) == (404, "token_not_found")
        assert answer(admin.post(f"/api/tokens/{2**63}/revoke")) == (422, "invalid_request")

    def test_another_site_can_create_none(self, admin):
        elsewhere = {"origin": "https://evil.example"}
        body = {"name": "scraper", "permission": READ, "expires_in_days": None}
        got = admin.post("/api/tokens/", json=body, headers=elsewhere)
        assert answer(got) == (403, "origin_refused")
        assert admin.get("/api/tokens/").json()["tokens"] == []
