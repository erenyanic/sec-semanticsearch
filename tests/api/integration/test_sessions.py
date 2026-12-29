"""
Sign-in, the session cookie, the origin check and user administration (D1, D2, D132).

An app of its own with the real ``AccountStore`` on a real server: nothing
here is signed in unless the test signs in. The client speaks HTTPS, because
it keeps a ``Secure`` cookie only then.
"""

import json
import logging
from http.cookies import SimpleCookie
from unittest.mock import MagicMock

import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import Match
from starlette.websockets import WebSocketDisconnect

from sec_semantic_search.api.app import create_app
from sec_semantic_search.api.policy import ROUTES, check_routes, policy_for
from sec_semantic_search.api.session import SESSION_COOKIE
from sec_semantic_search.api.tasks import TaskState
from sec_semantic_search.config import get_settings
from sec_semantic_search.database import MetadataRegistry
from sec_semantic_search.database.rate_counters import RateCounters
from sec_semantic_search.identity import EdgarIdentityStore, TokenStore
from tests.helpers import make_task_info

pytestmark = [pytest.mark.security, pytest.mark.decision("D2")]

PASSWORD = "correct horse battery"
OWN = "https://testserver"
OTHER_ORIGINS = ["https://evil.example", "http://testserver", "https://testserver:8443", "null"]

#: The only routes that work without a session (D1).
OPEN = {
    ("GET", "/api/health"),
    ("POST", "/api/auth/sign-in"),
    ("POST", "/api/auth/sign-out"),
    ("POST", "/api/auth/set-password"),
}

#: What only an admin may do (D3): it affects the whole installation.
ADMIN_ONLY = {
    ("GET", "/api/users/"),
    ("POST", "/api/users/"),
    ("POST", "/api/users/{user_id}/link"),
    ("POST", "/api/users/{user_id}/role"),
    ("POST", "/api/users/{user_id}/disable"),
    ("POST", "/api/users/{user_id}/enable"),
    ("DELETE", "/api/users/{user_id}"),
    ("GET", "/api/tokens/"),
    ("POST", "/api/tokens/"),
    ("POST", "/api/tokens/{token_id}/revoke"),
    ("DELETE", "/api/filings/{accession}"),
    ("DELETE", "/api/filings/"),
    ("POST", "/api/filings/delete-by-ids"),
    ("POST", "/api/filings/bulk-delete"),
    ("DELETE", "/api/resources/gpu"),
}


@pytest.fixture
def api(accounts, monkeypatch):
    """The app, without its heavy parts; every rate limit off."""
    settings = get_settings().api
    for category in ("search", "ingest", "delete", "general"):
        monkeypatch.setattr(settings, f"rate_limit_{category}", 0)
    app = create_app()
    app.state.accounts = accounts
    app.state.tokens = TokenStore(accounts._pool)
    app.state.rate_counters = RateCounters(accounts._pool)
    app.state.registry = MetadataRegistry(accounts._pool)
    app.state.edgar_identities = EdgarIdentityStore(accounts._pool, MagicMock())
    for name in ("chroma", "search_engine", "fetcher", "embedder", "task_manager"):
        setattr(app.state, name, MagicMock())
    return app


def browser(api) -> TestClient:
    """A client with cookies of its own."""
    return TestClient(api, base_url=OWN, headers={"origin": OWN}, raise_server_exceptions=False)


@pytest.fixture
def admin(api, accounts) -> TestClient:
    accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
    return signed_in(api, "jane")


def signed_in(api, name: str) -> TestClient:
    client = browser(api)
    answer = client.post("/api/auth/sign-in", json={"username": name, "password": PASSWORD})
    assert answer.status_code == 200, answer.text
    return client


def invited(api, admin: TestClient, name: str, role: str = "user") -> TestClient:
    """A second person: invited, enrolled and signed in through the API."""
    answer = admin.post("/api/users/", json={"username": name, "role": role})
    assert answer.status_code == 201, answer.text
    body = {"token": answer.json()["token"], "password": PASSWORD}
    assert browser(api).post("/api/auth/set-password", json=body).json() == {"username": name}
    return signed_in(api, name)


def user_id(admin: TestClient, name: str) -> int:
    users = admin.get("/api/users/").json()["users"]
    return next(user["id"] for user in users if user["username"] == name)


def routes(api) -> list[tuple[str, str]]:
    return [
        (method, route.path)
        for route in api.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    ]


def call(client: TestClient, method: str, path: str):
    path = path.replace("{user_id}", "1").replace("{token_id}", "1")
    return client.request(method, path.replace("{", "").replace("}", ""))


def error(response) -> str:
    return response.json()["error"]


@pytest.mark.decision("D1")
class TestEveryRouteNeedsASession:
    def test_before_and_after_the_first_admin(self, api, accounts):
        closed = [route for route in routes(api) if route not in OPEN]
        assert len(closed) >= 20 and OPEN <= set(routes(api))
        client = browser(api)
        for expected in ("setup_required", "not_signed_in"):
            for method, path in closed:
                answer = call(client, method, path)
                assert (answer.status_code, error(answer)) == (401, expected), (method, path)
            if not accounts.setup_complete():
                accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
        assert client.get("/api/health").json() == {"status": "ok"}

    def test_nothing_else_is_served(self, api):
        """No documentation pages and no mounted application."""
        others = [r for r in api.routes if not isinstance(r, APIRoute | APIWebSocketRoute)]
        assert others == []
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert browser(api).get(path).status_code == 404

    def test_the_websocket_too(self, api, admin):
        info = make_task_info(state=TaskState.COMPLETED)
        api.state.task_manager.get_task.return_value = info
        path = f"wss://testserver/ws/ingest/{info.task_id}"
        with browser(api).websocket_connect(path) as ws:
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        assert closed.value.code == 4001
        api.state.task_manager.get_task.assert_not_called()
        cookie = f"{SESSION_COOKIE}={admin.cookies[SESSION_COOKIE]}"
        with browser(api).websocket_connect(path, headers={"cookie": cookie}) as ws:
            assert ws.receive_json()["type"] == "snapshot"

    def test_no_credential_is_read_from_the_address_or_a_message(self, api, admin):
        """Addresses end up in logs; the cookie is the only way in (D52)."""
        token = admin.cookies[SESSION_COOKIE]
        path = f"wss://testserver/ws/ingest/x?{SESSION_COOKIE}={token}&api_key={token}"
        with browser(api).websocket_connect(path) as ws:
            ws.send_json({"type": "auth", "api_key": token})
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        assert closed.value.code == 4001
        assert browser(api).get(f"/api/filings/?{SESSION_COOKIE}={token}").status_code == 401

    @pytest.mark.decision("D52")
    def test_no_shared_key_opens_anything(self, api, admin, monkeypatch):
        """Nor makes a user an admin, also where the old variables are still set."""
        key = "k" * 32
        for name in ("API_KEY", "API_ADMIN_KEY", "ADMIN_API_KEY"):
            monkeypatch.setenv(name, key)
        headers = {"x-api-key": key, "x-admin-key": key, "authorization": f"Bearer {key}"}
        app = create_app()
        app.state._state.update(api.state._state)
        john = invited(app, admin, "john")
        stranger = browser(app)
        for client in (stranger, john):
            client.headers.update(headers)
        for method, path in routes(app):
            if (method, path) not in OPEN:
                assert call(stranger, method, path).status_code == 401, (method, path)
            if (method, path) in ADMIN_ONLY:
                assert error(call(john, method, path)) == "admin_role_required", (method, path)
        with stranger.websocket_connect("wss://testserver/ws/ingest/x") as ws:
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        assert closed.value.code == 4001

    @pytest.mark.parametrize("value", ["wrong", "schl\u00fcssel", "", '"', "a" * 5000])
    def test_a_made_up_cookie_is_401_not_500(self, api, admin, value):
        client = TestClient(api, base_url=OWN, raise_server_exceptions=False)
        header = f"{SESSION_COOKIE}={value}".encode("latin-1")
        answer = client.get("/api/filings/", headers={b"cookie": header})
        assert (answer.status_code, error(answer)) == (401, "not_signed_in")


@pytest.mark.decision("D27")
class TestThePolicyTable:
    def test_it_lists_exactly_the_routes_there_are(self, api):
        sockets = [("WEBSOCKET", r.path) for r in api.routes if isinstance(r, APIWebSocketRoute)]
        registered = routes(api) + sockets
        assert len(registered) == len(set(registered))
        assert set(registered) == set(ROUTES)

    def test_a_route_without_a_row_stops_the_start(self, monkeypatch):
        monkeypatch.delitem(ROUTES, ("GET", "/api/filings/"))
        with pytest.raises(RuntimeError, match="GET /api/filings/ is not in the route policy"):
            create_app()

    @pytest.mark.parametrize("path", ["/api/danger", "/api/filings/", "/ws/danger"])
    def test_a_route_added_around_the_table_stops_the_start(self, api, path):
        """With no row, or with a row but without its role check."""
        if path.startswith("/ws"):
            api.add_api_websocket_route(path, lambda: None)
        else:
            api.add_api_route(path, lambda: None, methods=["DELETE"])
        with pytest.raises(RuntimeError, match=path):
            with TestClient(api):
                pass

    def test_nothing_but_api_routes_can_be_added(self, api):
        api.mount("/files", create_app())
        with pytest.raises(RuntimeError, match="/files is served without its role check"):
            check_routes(api.routes)

    def test_the_real_routes_pass(self, api):
        check_routes(api.routes)

    @pytest.mark.decision("D3")
    def test_the_status_says_who_is_an_admin(self, api, admin):
        """By the account's role."""
        john = invited(api, admin, "john")
        api.state.chroma.collection_count.return_value = 0
        assert john.get("/api/status/").json()["is_admin"] is False
        assert admin.get("/api/status/").json()["is_admin"] is True

    @pytest.mark.decision("D3")
    def test_the_roles_are_these(self):
        rows = {
            role: {route for route, row in ROUTES.items() if row.role == role}
            for role in ("anonymous", "user", "admin")
        }
        assert rows["anonymous"] == OPEN
        assert rows["admin"] == ADMIN_ONLY

    @pytest.mark.decision("D3")
    def test_a_user_is_refused_every_admin_route_and_no_other(self, api, admin):
        john = invited(api, admin, "john")
        for method, path in sorted(ADMIN_ONLY):
            answer = call(john, method, path)
            assert (answer.status_code, error(answer)) == (403, "admin_role_required"), path
            assert call(admin, method, path).status_code != 403, path
        for method, path in routes(api):
            if ROUTES[method, path].role == "user" and "/auth/" not in path:
                assert call(john, method, path).status_code not in (401, 403), path
        for name in ("chroma", "embedder"):
            getattr(api.state, name).delete_filing.assert_not_called()

    @pytest.mark.decision("D3", "D83")
    def test_a_refusal_is_logged_without_the_filing(self, api, admin, caplog):
        """The route, not the address: that names the filing."""
        john = invited(api, admin, "john")
        logger = logging.getLogger("sec_semantic_search")
        logger.addHandler(caplog.handler)
        try:
            path = "/api/filings/0000320193-24-000001"
            assert error(john.delete(path)) == "admin_role_required"
            elsewhere = {"origin": "https://evil.example"}
            assert error(admin.delete(path, headers=elsewhere)) == "origin_refused"
        finally:
            logger.removeHandler(caplog.handler)
        for action in ("admin_role_required", "origin_refused"):
            (line,) = [text for text in caplog.messages if f"action={action} " in text]
            assert "endpoint=DELETE /api/filings/{accession}" in line
        assert "0000320193" not in caplog.text

    def test_the_middlewares_read_the_row_of_the_route_that_answers(self, api):
        """``policy_for()`` runs before the router and must agree with it."""
        for method, path in routes(api):
            asked = path.replace("{", "").replace("}", "")
            scope = {"type": "http", "method": method, "path": asked, "headers": []}
            answering = next(r for r in api.routes if r.matches(scope)[0] is Match.FULL)
            assert answering.path == path
            assert policy_for(scope) is ROUTES[method, path]

    def test_every_route_refuses_a_body_over_its_limit(self, api):
        client = browser(api)
        for method, path in routes(api):
            too_long = {"content-length": str(ROUTES[method, path].body_limit + 1)}
            answer = client.request(method, path, headers=too_long)
            assert (answer.status_code, error(answer)) == (413, "payload_too_large"), path

    @pytest.mark.decision("D14")
    def test_no_answer_may_be_kept(self, api, admin):
        """Whatever the status: filings, tasks and accounts are not public."""
        api.state.chroma.collection_count.return_value = 0
        api.state.task_manager.list_tasks.return_value = []
        statuses = set()
        # Signing out last: everything after it would only be a 401.
        for method, path in sorted(routes(api), key=lambda route: "sign-out" in route[1]):
            answer = call(admin, method, path)
            statuses.add(answer.status_code)
            assert answer.headers.get_list("cache-control") == ["no-store"], path
        assert {200, 204, 422} <= statuses
        assert 403 not in statuses

    def test_the_longest_valid_texts_fit(self, api):
        """In JSON one character can take 12 bytes."""
        text = "\U0001f600"
        sign_in = {"username": text * 256, "password": text * 1024}
        assert browser(api).post("/api/auth/sign-in", json=sign_in).status_code == 401
        change = 2 * 1024 * len(json.dumps(text))
        assert change < ROUTES["POST", "/api/auth/change-password"].body_limit
        assert 2000 * len(json.dumps(text)) < ROUTES["POST", "/api/search/"].body_limit


@pytest.mark.decision("D27", "D14")
class TestTheErrorEnvelope:
    """Every error has the same four fields and each security header once."""

    def check(self, answer, status: int, code: str) -> dict:
        assert (answer.status_code, error(answer)) == (status, code), answer.text
        body = answer.json()
        assert set(body) == {"error", "message", "details", "hint"}
        names = [name.lower() for name, _ in answer.headers.multi_items()]
        for name in (
            "content-security-policy",
            "permissions-policy",
            "referrer-policy",
            "x-content-type-options",
            "x-frame-options",
            "cache-control",
        ):
            assert names.count(name) == 1, name
        assert answer.headers["cache-control"] == "no-store"
        return body

    def test_from_the_router_and_the_middlewares(self, api, admin):
        self.check(admin.get("/api/nothing-here"), 404, "not_found")
        wrong_method = admin.put("/api/health")
        self.check(wrong_method, 405, "method_not_allowed")
        assert wrong_method.headers["allow"] == "GET"
        self.check(admin.post("/api/search/", content=b"x" * 70_000), 413, "payload_too_large")
        bad_length = {"content-length": "many"}
        self.check(admin.post("/api/search/", headers=bad_length), 400, "invalid_content_length")
        elsewhere = {"origin": "https://evil.example"}
        self.check(admin.post("/api/search/", headers=elsewhere), 403, "origin_refused")
        self.check(browser(api).get("/api/filings/"), 401, "not_signed_in")

    def test_from_a_body_that_cannot_be_used(self, admin):
        body = self.check(admin.post("/api/search/", json={}), 422, "invalid_request")
        assert body["message"] == "Field required"
        assert body["details"] == "body.query: Field required"
        json_type = {"content-type": "application/json"}
        broken = admin.post("/api/search/", content=b"{", headers=json_type)
        self.check(broken, 422, "invalid_request")
        not_text = admin.post("/api/search/", content=b'"\xff"', headers=json_type)
        self.check(not_text, 400, "bad_request")

    def test_from_an_unexpected_failure_without_its_text(self, api, admin):
        api.state.registry = MagicMock()
        api.state.registry.get_filing.side_effect = RuntimeError("a row's content")
        answer = admin.get("/api/filings/0000320193-24-000001")
        self.check(answer, 500, "internal_error")
        assert "row" not in answer.text

    def test_from_a_rate_limit(self, monkeypatch, accounts):
        monkeypatch.setattr(get_settings().api, "rate_limit_general", 1)
        app = create_app()
        app.state.accounts = accounts
        app.state.rate_counters = RateCounters(accounts._pool)
        client = browser(app)
        assert client.post("/api/auth/sign-out").status_code == 204
        limited = client.post("/api/auth/sign-out")
        self.check(limited, 429, "rate_limited")
        assert int(limited.headers["retry-after"]) >= 1

    def test_the_api_policy_allows_nothing(self, api):
        """D14 (d): the API answers with data only."""
        policy = browser(api).get("/api/health").headers["content-security-policy"]
        sources = {word for part in policy.split(";") for word in part.split()[1:]}
        assert sources == {"'none'"}


class TestTheCookie:
    @pytest.mark.decision("D132")
    def test_attributes(self, api, admin):
        body = {"username": "jane", "password": PASSWORD}
        for answer in (
            browser(api).post("/api/auth/sign-in", json=body),
            admin.get("/api/auth/session"),
        ):
            assert answer.headers["cache-control"] == "no-store"
            cookie = SimpleCookie(answer.headers["set-cookie"])[SESSION_COOKIE]
            assert cookie["secure"] is True
            assert cookie["httponly"] is True
            assert cookie["samesite"].lower() == "strict"
            assert cookie["path"] == "/"
            assert cookie["domain"] == ""
            assert int(cookie["max-age"]) == 400 * 86400  # the longest browsers keep
            assert cookie.value not in answer.text

    def test_sign_out_deletes_the_row_and_the_cookie(self, api, admin, registry_database):
        token = admin.cookies[SESSION_COOKIE]
        assert admin.post("/api/auth/sign-out").status_code == 204
        assert SESSION_COOKIE not in admin.cookies
        with registry_database.superuser() as conn:
            assert conn.execute("SELECT count(*) FROM sessions").fetchone() == (0,)
        # A kept copy of the cookie is worth nothing.
        stolen = browser(api).get("/api/filings/", headers={"cookie": f"{SESSION_COOKIE}={token}"})
        assert stolen.status_code == 401
        assert browser(api).post("/api/auth/sign-out").status_code == 204

    def test_sign_out_everywhere_ends_only_the_user_s_own_sessions(self, api, admin):
        john = invited(api, admin, "john")
        elsewhere = signed_in(api, "john")
        assert john.post("/api/auth/sign-out-everywhere").status_code == 204
        assert SESSION_COOKIE not in john.cookies
        assert elsewhere.get("/api/filings/").status_code == 401
        assert admin.get("/api/filings/").status_code == 200

    def test_a_sign_in_never_keeps_the_old_token(self, api, admin):
        """A token set in the browser beforehand does not become a session."""
        client = browser(api)
        client.cookies.set(SESSION_COOKIE, "planted")
        body = {"username": "jane", "password": PASSWORD}
        cookie = client.post("/api/auth/sign-in", json=body).headers["set-cookie"]
        assert "planted" not in cookie

    def test_a_new_sign_in_ends_the_session_it_replaces(self, api, admin):
        """Its cookie is overwritten and it has no time limit: nobody could end it."""
        old = f"{SESSION_COOKIE}={admin.cookies[SESSION_COOKIE]}"
        body = {"username": "jane", "password": PASSWORD}
        assert admin.post("/api/auth/sign-in", json=body).status_code == 200
        assert admin.get("/api/filings/").status_code == 200
        assert browser(api).get("/api/filings/", headers={"cookie": old}).status_code == 401


class TestSignIn:
    def test_every_refusal_looks_the_same(self, api, admin):
        invited(api, admin, "john")
        admin.post(f"/api/users/{user_id(admin, 'john')}/disable")
        admin.post("/api/users/", json={"username": "pending"})
        bodies = [
            {"username": "jane", "password": "a wrong passphrase"},
            {"username": "nobody", "password": PASSWORD},
            {"username": "john", "password": PASSWORD},  # disabled
            {"username": "pending", "password": PASSWORD},  # no password yet
            {"username": "schl\u00fcssel", "password": "\u00fc" * 20},
        ]
        answers = [browser(api).post("/api/auth/sign-in", json=body) for body in bodies]
        assert {answer.status_code for answer in answers} == {401}
        assert len({answer.text for answer in answers}) == 1
        assert not any("set-cookie" in answer.headers for answer in answers)

    def test_the_log_has_the_refusal_but_nothing_typed(self, api, admin, caplog):
        logger = logging.getLogger("sec_semantic_search")
        logger.addHandler(caplog.handler)
        level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            body = {"username": "my-secret-passphrase", "password": "typed-passphrase"}
            browser(api).post("/api/auth/sign-in", json=body)
            token = {"token": "leaked-link-token", "password": PASSWORD}
            assert browser(api).post("/api/auth/set-password", json=token).status_code == 401
        finally:
            logger.setLevel(level)
            logger.removeHandler(caplog.handler)
        assert "sign_in_failed" in caplog.text and "link_refused" in caplog.text
        for typed in ("my-secret-passphrase", "typed-passphrase", "leaked-link-token", PASSWORD):
            assert typed not in caplog.text

    @pytest.mark.decision("D14")
    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/api/auth/sign-in", {"password": "typed-passphrase"}),
            ("/api/auth/sign-in", {"username": "jane", "password": ["typed-passphrase"]}),
            ("/api/auth/sign-in", {"username": "jane", "password": "typed-passphrase" * 99}),
            ("/api/auth/set-password", {"token": "typed-passphrase"}),
            ("/api/auth/change-password", {"current_password": "typed-passphrase"}),
        ],
    )
    def test_a_malformed_request_does_not_repeat_what_was_typed(self, admin, path, body):
        answer = admin.post(path, json=body)
        assert answer.status_code == 422
        assert "typed-passphrase" not in answer.text
        assert answer.json()["details"].startswith("body.")

    def test_a_link_cannot_be_used_twice(self, api, admin):
        token = admin.post("/api/users/", json={"username": "john"}).json()["token"]
        body = {"token": token, "password": PASSWORD}
        assert browser(api).post("/api/auth/set-password", json=body).status_code == 200
        again = browser(api).post("/api/auth/set-password", json=body)
        assert (again.status_code, error(again)) == (401, "invalid_link")

    def test_a_short_password_is_400_and_keeps_the_link(self, api, admin):
        token = admin.post("/api/users/", json={"username": "john"}).json()["token"]
        short = browser(api).post(
            "/api/auth/set-password", json={"token": token, "password": "x" * 14}
        )
        assert (short.status_code, error(short)) == (400, "password_refused")
        body = {"token": token, "password": PASSWORD}
        assert browser(api).post("/api/auth/set-password", json=body).status_code == 200


@pytest.mark.decision("D1")
class TestChangingThePassword:
    NEW = "another long passphrase"

    def change(self, client: TestClient, current: str, new: str = NEW):
        body = {"current_password": current, "new_password": new}
        return client.post("/api/auth/change-password", json=body)

    def test_this_browser_stays_signed_in_and_the_others_do_not(self, api, admin):
        john = invited(api, admin, "john")
        elsewhere = signed_in(api, "john")
        old = john.cookies[SESSION_COOKIE]
        answer = self.change(john, PASSWORD)
        assert answer.status_code == 204, answer.text
        assert answer.headers["cache-control"] == "no-store"
        assert john.cookies[SESSION_COOKIE] != old
        assert john.get("/api/filings/").status_code == 200
        assert elsewhere.get("/api/filings/").status_code == 401
        assert admin.get("/api/filings/").status_code == 200
        kept = browser(api).get("/api/filings/", headers={"cookie": f"{SESSION_COOKIE}={old}"})
        assert kept.status_code == 401

    def test_a_refusal_keeps_the_session_and_logs_nothing_typed(self, api, admin, caplog):
        logger = logging.getLogger("sec_semantic_search")
        logger.addHandler(caplog.handler)
        level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            wrong = self.change(admin, "typed-passphrase")
            short = self.change(admin, PASSWORD, "typed-short")
        finally:
            logger.setLevel(level)
            logger.removeHandler(caplog.handler)
        assert (wrong.status_code, error(wrong)) == (403, "wrong_password")
        assert (short.status_code, error(short)) == (400, "password_refused")
        assert "set-cookie" not in wrong.headers and "set-cookie" not in short.headers
        assert admin.get("/api/filings/").status_code == 200
        assert "password_change_refused" in caplog.text
        for typed in ("typed-passphrase", "typed-short", PASSWORD):
            assert typed not in caplog.text


class TestOrigin:
    """S-1.1: the browser sends the cookie by itself, so the origin is checked."""

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    def test_every_route_that_changes_data_refuses_another(self, api, admin, origin):
        changing = [(m, p) for m, p in routes(api) if m not in ("GET", "HEAD", "OPTIONS")]
        assert len(changing) >= 14
        for method, path in changing:
            answer = admin.request(method, path, headers={"origin": origin})
            assert (answer.status_code, error(answer)) == (403, "origin_refused"), (method, path)
        # Sign-out was among them, and did nothing.
        assert admin.get("/api/auth/session").status_code == 200

    @pytest.mark.parametrize("site", ["cross-site", "same-site", "none"])
    def test_a_browser_that_names_no_origin_is_not_a_program(self, api, admin, site):
        client = TestClient(api, base_url=OWN)
        answer = client.post("/api/auth/sign-out", headers={"sec-fetch-site": site})
        assert answer.status_code == 403
        assert client.post("/api/auth/sign-out").status_code == 204

    @pytest.mark.parametrize(
        ("base", "origin", "allowed"),
        [
            ("http://localhost", "http://localhost", True),
            ("http://localhost:80", "http://localhost", True),
            ("http://localhost:8080", "http://localhost:8080", True),
            ("http://localhost:8080", "http://localhost", False),
            ("http://localhost", "http://localhost:8080", False),
            ("http://localhost", "https://localhost", False),
            ("http://localhost:8000", "http://localhost:3000", True),  # API_CORS_ORIGINS
        ],
    )
    def test_the_port_counts(self, api, base, origin, allowed):
        client = TestClient(api, base_url=base)
        host = base.split("//")[1]
        answer = client.post("/api/auth/sign-out", headers={"origin": origin, "host": host})
        assert answer.status_code == (204 if allowed else 403)

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    def test_the_websocket_refuses_another(self, api, admin, origin):
        headers = {"origin": origin, "cookie": f"{SESSION_COOKIE}={admin.cookies[SESSION_COOKIE]}"}
        with pytest.raises(WebSocketDisconnect) as closed:
            with browser(api).websocket_connect("wss://testserver/ws/ingest/x", headers=headers):
                pass
        assert closed.value.code == 4003


@pytest.mark.decision("D1")
class TestUserAdministration:
    def test_a_user_is_refused_everywhere(self, api, admin):
        john = invited(api, admin, "john")
        administration = [(m, p) for m, p in routes(api) if p.startswith("/api/users")]
        assert len(administration) == 7
        for method, path in administration:
            answer = call(john, method, path)
            assert (answer.status_code, error(answer)) == (403, "admin_role_required"), path
        assert john.get("/api/filings/").status_code == 200

    def test_a_demoted_admin_loses_the_rights_at_once(self, api, admin):
        john = invited(api, admin, "john", "admin")
        assert john.get("/api/users/").status_code == 200
        path = f"/api/users/{user_id(admin, 'john')}/role"
        assert admin.post(path, json={"role": "user"}).status_code == 204
        assert john.get("/api/users/").status_code == 403

    @pytest.mark.parametrize("action", ["disable", "delete"])
    def test_offboarding_signs_out_at_once(self, api, admin, action):
        john = invited(api, admin, "john")
        path = f"/api/users/{user_id(admin, 'john')}"
        answer = admin.delete(path) if action == "delete" else admin.post(f"{path}/disable")
        assert answer.status_code == 204
        assert john.get("/api/filings/").status_code == 401

    def test_the_last_admin_stays(self, admin):
        path = f"/api/users/{user_id(admin, 'jane')}"
        for answer in (
            admin.post(f"{path}/role", json={"role": "user"}),
            admin.post(f"{path}/disable"),
            admin.delete(path),
        ):
            assert (answer.status_code, error(answer)) == (409, "last_admin")
        assert admin.get("/api/users/").status_code == 200

    def test_a_reset_link_sets_a_new_password(self, api, admin):
        john = invited(api, admin, "john")
        link = admin.post(f"/api/users/{user_id(admin, 'john')}/link")
        assert link.headers["cache-control"] == "no-store"
        assert john.get("/api/filings/").status_code == 200  # until the link is used
        body = {"token": link.json()["token"], "password": "another long passphrase"}
        assert browser(api).post("/api/auth/set-password", json=body).status_code == 200
        assert john.get("/api/filings/").status_code == 401

    def test_the_list_holds_no_secret(self, api, admin):
        token = admin.post("/api/users/", json={"username": "john"}).json()["token"]
        answer = admin.get("/api/users/")
        assert set(answer.json()["users"][0]) == {
            "id",
            "username",
            "role",
            "status",
            "enrolled",
            "edgar_identity_set",
            "created_at",
            "link_expires_at",
        }
        assert token not in answer.text and "argon2" not in answer.text

    @pytest.mark.parametrize(
        ("path", "body", "status"),
        [
            ("/api/users/", {"username": "JANE"}, 409),
            ("/api/users/", {"username": "no spaces"}, 400),
            ("/api/users/", {"username": "john", "role": "root"}, 422),
            ("/api/users/999999/disable", None, 404),
            ("/api/users/0/disable", None, 422),
            (f"/api/users/{2**63}/disable", None, 422),
        ],
    )
    def test_refusals(self, admin, path, body, status):
        assert admin.post(path, json=body).status_code == status
