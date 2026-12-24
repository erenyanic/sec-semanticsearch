"""
What happens when PostgreSQL is slow or missing (D74, S-5.4).

The connection wait, the time limits per connection type, the keepalives
and the checked connections, on a real server; then the answers of the API,
the WebSocket and the CLI. ``tests/fault/test_postgres_outage.py`` stops the
server itself.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg._conninfo_attempts import conninfo_attempts
from psycopg_pool import PoolTimeout
from starlette.websockets import WebSocketDisconnect
from typer.testing import CliRunner

from sec_semantic_search.api.app import app
from sec_semantic_search.api.dependencies import (
    get_chroma,
    get_registry,
    get_search_engine,
    get_task_manager,
)
from sec_semantic_search.api.session import SESSION_COOKIE, require_session
from sec_semantic_search.api.tasks import TaskManager
from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DatabaseError, DatabaseUnavailableError
from sec_semantic_search.database import metadata, postgres
from sec_semantic_search.database.metadata import MetadataRegistry
from sec_semantic_search.database.postgres import (
    REQUEST_LIMITS,
    WORKER_LIMITS,
    Limits,
    apply_roles,
    connect,
    database_error,
    open_pool,
)
from sec_semantic_search.database.schema import LOCK_KEY, apply_migrations
from sec_semantic_search.identity import AccountStore
from sec_semantic_search.search import SearchEngine
from tests.helpers import make_filing_record
from tests.postgres import HOST_NAME, dsn, host_names, lock_waiters, until

pytestmark = pytest.mark.decision("D74")

LIMIT_SETTINGS = ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")


def _limits(conn: psycopg.Connection) -> tuple[str, ...]:
    return tuple(conn.execute(f"SHOW {name}").fetchone()[0] for name in LIMIT_SETTINGS)


class _Relay:
    """A TCP relay to the test server that can go silent, as a firewall does.

    ``silence()`` drops whatever the connections open at that moment send,
    without closing them; new connections work.
    """

    def __init__(self, host: str, port: int) -> None:
        self._server = (host, port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._silenced: list[threading.Event] = []
        self._sockets: list[socket.socket] = [self._listener]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:  # closed
                return
            server = socket.create_connection(self._server)
            silent = threading.Event()
            self._silenced.append(silent)
            self._sockets += [client, server]
            for source, sink in ((client, server), (server, client)):
                threading.Thread(
                    target=self._pump, args=(source, sink, silent), daemon=True
                ).start()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket, silent: threading.Event) -> None:
        try:
            while data := source.recv(65536):
                if not silent.is_set():
                    sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def silence(self) -> int:
        for silent in self._silenced:
            silent.set()
        return len(self._silenced)

    def close(self) -> None:
        for sock in self._sockets:
            sock.close()


@contextmanager
def _pool(database, **kwargs):
    pool = open_pool(database.target(database.roles.app), **kwargs)
    try:
        yield pool
    finally:
        pool.close()


def _seconds(call) -> float:
    started = time.monotonic()
    call()
    return time.monotonic() - started


# ---------------------------------------------------------------------------
# Time limits and keepalives
# ---------------------------------------------------------------------------


class TestTimeLimits:
    """The decision's table, read back from the server."""

    def test_the_apis_pool_has_the_request_limits(self, registry_database):
        with _pool(registry_database) as pool, pool.connection() as conn:
            assert _limits(conn) == ("5s", "2s", "1min")

    def test_the_clis_pool_has_the_worker_limits(self, registry_database, monkeypatch):
        target = registry_database.target(registry_database.roles.app)
        monkeypatch.setattr(metadata, "app_target", lambda name: target)
        registry = MetadataRegistry()
        try:
            with registry._pool.connection() as conn:
                assert _limits(conn) == ("2min", "10s", "1min")
        finally:
            registry.close()

    def test_the_one_shot_jobs_have_the_maintenance_limits(self, registry_database):
        with connect(registry_database.target(registry_database.roles.owner)) as conn:
            assert _limits(conn) == ("0", "10s", "1min")

    def test_the_environment_cannot_change_them(self, registry_database, monkeypatch):
        """libpq reads ``PGOPTIONS`` when ``options`` is not given."""
        monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=0 -c lock_timeout=0")
        with _pool(registry_database) as pool, pool.connection() as conn:
            assert _limits(conn) == ("5s", "2s", "1min")

    @pytest.mark.parametrize("method", ["register_filing", "register_filing_if_new"])
    def test_saving_a_filing_gets_the_worker_limits_for_its_transaction(
        self, registry_database, registry, sample_filing_id, sample_segments, monkeypatch, method
    ):
        seen = []
        insert = MetadataRegistry._insert_segments

        def spy(conn, accession_number, segments):
            seen.append(_limits(conn))
            insert(conn, accession_number, segments)

        monkeypatch.setattr(MetadataRegistry, "_insert_segments", staticmethod(spy))
        with _pool(registry_database, max_size=1) as pool:
            getattr(MetadataRegistry(pool), method)(sample_filing_id, 3, segments=sample_segments)
            assert seen == [("2min", "10s", "1min")]
            # The pool's next borrower, a request, is back at its own.
            with pool.connection() as conn:
                assert _limits(conn) == ("5s", "2s", "1min")

    def test_a_statement_over_the_limit_is_stopped(self, registry_database):
        with _pool(registry_database, limits=Limits(statement=1, lock=1)) as pool:
            registry = MetadataRegistry(pool)
            with pytest.raises(DatabaseError) as raised:
                with registry._connection("Failed") as conn:
                    conn.execute("SELECT pg_sleep(20)")
            # The server answered, so this is not an outage.
            assert not isinstance(raised.value, DatabaseUnavailableError)
            assert "57014" in raised.value.details
            assert registry.count() == 0

    def test_keepalives_are_on_the_socket(self, registry_database):
        with _pool(registry_database) as pool, pool.connection() as conn:
            with socket.socket(fileno=socket.dup(conn.fileno())) as sock:
                assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 60
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 10
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3

    def test_a_silent_network_loss_is_noticed_while_sending(self, registry_database):
        with _pool(registry_database) as pool, pool.connection() as conn:
            with socket.socket(fileno=socket.dup(conn.fileno())) as sock:
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 10_000


@pytest.mark.decision("D54", "D74")
class TestWaitingForAnotherJob:
    """D54 says a second job waits; the maintenance ``lock_timeout`` must not end that wait."""

    @pytest.mark.parametrize("job", ["migrate", "db-roles"])
    def test_the_wait_outlasts_the_lock_timeout(self, roles_only, job, monkeypatch):
        monkeypatch.setenv("PGOPTIONS", "-c lock_timeout=200")
        job_connection = roles_only.owner if job == "migrate" else roles_only.superuser
        outcome: list[object] = []

        def second_job() -> None:
            try:
                with job_connection() as conn:
                    if job == "migrate":
                        apply_migrations(conn, roles_only.roles)
                    else:
                        apply_roles(conn, roles_only.roles, roles_only.passwords)
                    # The limit is back for everything after the wait.
                    outcome.append(conn.execute("SHOW lock_timeout").fetchone()[0])
            except Exception as exc:  # reported by the assertion below
                outcome.append(exc)

        with roles_only.superuser() as first_job:
            first_job.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
            thread = threading.Thread(target=second_job, daemon=True)
            thread.start()
            assert until(lambda: lock_waiters(roles_only) == 1)
            thread.join(timeout=1)  # five times the limit
            assert outcome == []
            first_job.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])
        thread.join(timeout=30)
        assert outcome == ["200ms"]


# ---------------------------------------------------------------------------
# The pool
# ---------------------------------------------------------------------------


class TestPoolWait:
    def test_a_busy_pool_gives_up_after_two_seconds(self, registry_database):
        with _pool(registry_database, max_size=1) as pool, pool.connection():
            registry = MetadataRegistry(pool)
            with pytest.raises(DatabaseUnavailableError) as raised:
                took = -time.monotonic()
                try:
                    registry.count()
                finally:
                    took += time.monotonic()
        assert 1.5 < took < 3
        assert raised.value.__cause__ is None

    def test_connections_the_server_closed_are_never_handed_out(self, registry_database):
        """As after a restart: the pool replaces them, and no call fails."""
        with _pool(registry_database, max_size=3) as pool:
            registry = MetadataRegistry(pool)
            with pool.connection(), pool.connection(), pool.connection():
                pass
            with registry_database.superuser() as conn:
                ended = conn.execute(
                    "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
                    " WHERE usename = %s",
                    [registry_database.roles.app],
                ).fetchall()
            assert len(ended) == 3
            # Ten are possible in the API, so none may cost the caller a pause.
            assert _seconds(lambda: registry.count()) < 0.9
            assert [registry.count() for _ in range(5)] == [0] * 5

    def test_connections_that_went_silent_cost_one_check(self, registry_database):
        """As when a firewall drops idle connections: the server itself is well."""
        target = registry_database.target(registry_database.roles.app)
        relay = _Relay(target.host, target.port)
        try:
            pool = open_pool(replace(target, host="127.0.0.1", port=relay.port))
            try:
                held = [pool.getconn() for _ in range(postgres.POOL_MAX_SIZE)]
                for conn in held:
                    pool.putconn(conn)
                assert relay.silence() == postgres.POOL_MAX_SIZE
                registry = MetadataRegistry(pool)
                # One check's second, not one for each connection.
                assert _seconds(registry.count) < 1.8
                assert _seconds(lambda: [registry.count() for _ in range(20)]) < 1
            finally:
                pool.close()
        finally:
            relay.close()

    def test_a_closed_database_is_unavailable_then_recovers(self, role_database):
        """No new connections and the old ones ended: what a stopped server looks like."""
        allow = sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS {}")
        name = sql.Identifier(role_database.name)
        with (
            _pool(role_database) as pool,
            psycopg.connect(dsn("postgres", os.environ), autocommit=True) as admin,
        ):
            registry = MetadataRegistry(pool)
            admin.execute(allow.format(name, sql.SQL("false")))
            admin.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE usename = %s",
                [role_database.roles.app],
            )
            for _ in range(2):
                started = time.monotonic()
                with pytest.raises(DatabaseUnavailableError):
                    registry.count()
                assert time.monotonic() - started < 3
            admin.execute(allow.format(name, sql.SQL("true")))
            assert _seconds(registry.count) < 2

    def test_a_failed_connection_is_not_retried_with_growing_delays(self, registry_database):
        """The library's 300 s would leave the pool waiting long after the server is back."""
        with _pool(registry_database) as pool:
            assert pool.timeout == pool.reconnect_timeout == 2

    def test_a_server_that_is_still_starting_is_awaited(self, registry_database, monkeypatch):
        """The start waits its own, longer time: the 2 s rule holds only once the pool is open."""
        real_connect = psycopg.Connection.connect
        available_at = time.monotonic() + 3

        def starting(*args, **kwargs):
            if time.monotonic() < available_at:
                raise psycopg.OperationalError("the database system is starting up")
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(psycopg.Connection, "connect", starting)
        with _pool(registry_database, timeout=20) as pool:
            assert MetadataRegistry(pool).count() == 0


# ---------------------------------------------------------------------------
# Looking up the server's name
# ---------------------------------------------------------------------------


class TestHostLookup:
    """On Podman a stopped container's name takes 20 to 40 s to fail."""

    @pytest.fixture
    def target(self, registry_database):
        target = registry_database.target(registry_database.roles.app)
        return replace(target, host=HOST_NAME)

    @pytest.fixture
    def names(self, registry_database, monkeypatch):
        real = registry_database.target(registry_database.roles.app).host
        with host_names(real, monkeypatch) as names:
            yield names

    def test_a_hanging_lookup_ends_the_attempt(self, target, names):
        names.hangs = True
        started = time.monotonic()
        with pytest.raises(psycopg.OperationalError, match="not resolved within 2 s"):
            postgres._parameters(target, REQUEST_LIMITS, postgres.CONNECT_TIMEOUT_SECONDS)
        assert time.monotonic() - started < 2.5

    def test_an_unknown_name_is_unavailable_at_once(self, target, monkeypatch):
        def unknown(*args, **kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", unknown)
        with pytest.raises(psycopg.OperationalError) as raised:
            postgres._parameters(target, REQUEST_LIMITS, postgres.CONNECT_TIMEOUT_SECONDS)
        assert postgres.is_unavailable(raised.value)

    def test_stuck_lookups_do_not_delay_the_recovery(self, registry_database, target, names):
        """Lookups begun in the outage hang on after it; new ones must not wait for them."""
        pool = open_pool(target)
        try:
            registry = MetadataRegistry(pool)
            names.hangs = True
            with registry_database.superuser() as conn:
                conn.execute(
                    "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
                    " WHERE usename = %s",
                    [registry_database.roles.app],
                )
            for _ in range(4):
                started = time.monotonic()
                with pytest.raises(DatabaseUnavailableError):
                    registry.count()
                assert time.monotonic() - started < 2.5
            assert names.lookups > 1  # each attempt looks again: the server may have moved
            names.hangs = False

            def answers() -> bool:
                try:
                    return registry.count() == 0
                except DatabaseUnavailableError:
                    return False

            assert until(answers, timeout=5)
        finally:
            pool.close()

    def test_the_driver_gets_the_address_and_keeps_the_name(self, target, names, monkeypatch):
        """So there is no second lookup without a limit, and TLS still checks the name."""
        monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")
        pool = open_pool(target)
        try:
            with pool.connection() as conn:
                assert conn.info.host == HOST_NAME
                assert conn.info.hostaddr not in ("", "192.0.2.1")
            assert names.lookups == 1
        finally:
            pool.close()

    def test_every_address_is_passed_on(self, monkeypatch):
        """The driver tries them in turn, each with the name TLS checks."""
        found = [(socket.AF_INET6, 1, 6, "", ("2001:db8::1", 5432, 0, 0))]
        found += [(socket.AF_INET, 1, 6, "", ("192.0.2.1", 5432))]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: found)
        parameters = postgres._addresses("db.example", 5432, 1)
        assert parameters == {
            "host": "db.example,db.example",
            "hostaddr": "2001:db8::1,192.0.2.1",
        }
        attempts = conninfo_attempts({"port": 5432, **parameters})
        assert [(a["host"], a["hostaddr"]) for a in attempts] == [
            ("db.example", "2001:db8::1"),
            ("db.example", "192.0.2.1"),
        ]

    def test_a_local_socket_is_not_looked_up(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", MagicMock(side_effect=AssertionError))
        assert postgres._addresses("/run/postgresql", 5432, 1) == {"host": "/run/postgresql"}


class _State(psycopg.OperationalError):
    """An ``OperationalError`` with a SQLSTATE of the test's choice."""

    def __init__(self, state: str | None) -> None:
        super().__init__("server text with 0000320193-24-000001")
        self.sqlstate = state


class TestClassification:
    @pytest.mark.parametrize(
        "exc",
        [
            PoolTimeout("no connection"),
            _State(None),
            _State("08006"),
            psycopg.errors.AdminShutdown(),
            psycopg.errors.CrashShutdown(),
            psycopg.errors.CannotConnectNow(),
            psycopg.errors.TooManyConnections(),
        ],
    )
    def test_an_unreachable_server(self, exc):
        assert type(database_error("Failed", exc)) is DatabaseUnavailableError

    @pytest.mark.parametrize(
        "exc",
        [
            psycopg.errors.QueryCanceled(),
            psycopg.errors.LockNotAvailable(),
            psycopg.errors.UniqueViolation(),
            psycopg.errors.InsufficientPrivilege(),
            psycopg.errors.DiskFull(),
        ],
    )
    def test_a_server_that_refuses_a_statement(self, exc):
        assert type(database_error("Failed", exc)) is DatabaseError

    @pytest.mark.security
    def test_the_servers_text_is_left_out(self):
        error = database_error("Failed", _State("08006"))
        assert "0000320193" not in f"{error} {error.details}"


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------

ACCESSION = "0000320193-24-000001"
KEY = "failure-test-api-key"


def _down(*_args, **_kwargs):
    raise DatabaseUnavailableError("Failed to read AAPL", f"SQLSTATE 57P01 {ACCESSION}")


class _NoDatabase:
    """A registry whose every method finds the database gone."""

    def __getattr__(self, name):
        return _down


def _delete_fails_late() -> MagicMock:
    """The lookup still works; the connection is lost before the delete."""
    registry = MagicMock()
    record = make_filing_record()
    registry.get_filing.return_value = record
    registry.get_filings_by_accessions.return_value = [record]
    registry.list_filings.return_value = [record]
    registry.remove_filings_batch.side_effect = _down
    registry.clear_all.side_effect = _down
    return registry


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(get_settings().api, "key", KEY)
    monkeypatch.setattr(get_settings().api, "admin_key", None)
    monkeypatch.setattr(get_settings().api, "demo_mode", False)
    monkeypatch.setattr(app.state, "accounts", MagicMock(), raising=False)
    monkeypatch.setattr(app.state, "rate_counters", MagicMock(), raising=False)
    app.dependency_overrides[get_chroma] = lambda: MagicMock()
    app.dependency_overrides[require_session] = lambda: MagicMock(is_admin=True)
    yield TestClient(app, raise_server_exceptions=False, headers={"X-API-Key": KEY})
    app.dependency_overrides.clear()


def _check_503(response) -> None:
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    detail = response.json()
    assert detail["error"] == "database_unavailable"
    assert detail["details"] is None
    for secret in ("AAPL", ACCESSION, "57P01", "SQLSTATE"):
        assert secret not in response.text


ROUTES = [
    ("GET", "/api/status/", None),
    ("GET", "/api/filings/", None),
    ("GET", f"/api/filings/{ACCESSION}", None),
    ("DELETE", f"/api/filings/{ACCESSION}", None),
    ("POST", "/api/filings/delete-by-ids", {"accession_numbers": [ACCESSION]}),
    ("POST", "/api/filings/bulk-delete", {"ticker": "AAPL"}),
    ("DELETE", "/api/filings/?confirm=true", None),
]


@pytest.mark.security
class TestApiAnswers503:
    """Never 401, 404 or 500, and nothing about the server or the data."""

    @pytest.mark.parametrize(("method", "path", "body"), ROUTES)
    def test_every_registry_route(self, client, method, path, body):
        app.dependency_overrides[get_registry] = _NoDatabase
        _check_503(client.request(method, path, json=body))

    @pytest.mark.parametrize(("method", "path", "body"), ROUTES[3:])
    def test_a_delete_that_loses_the_database_halfway(self, client, method, path, body):
        app.dependency_overrides[get_registry] = _delete_fails_late
        _check_503(client.request(method, path, json=body))

    def test_search_does_not_return_results_without_their_parents(self, client):
        result = MagicMock(accession_number=ACCESSION, segment_index=0, similarity=0.9)
        chroma = MagicMock()
        chroma.query.return_value = [result]
        engine = SearchEngine(embedder=MagicMock(), chroma_client=chroma, registry=_NoDatabase())
        app.dependency_overrides[get_search_engine] = lambda: engine
        _check_503(client.post("/api/search/", json={"query": "risk"}))

    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_a_pruned_task_is_not_reported_as_missing(self, client, method):
        app.dependency_overrides[get_task_manager] = _task_manager
        _check_503(client.request(method, "/api/ingest/tasks/pruned-long-ago"))

    def test_a_wrong_key_is_still_401(self, client):
        """The outage answer opens nothing: the key is checked first."""
        app.dependency_overrides[get_registry] = _NoDatabase
        response = client.get("/api/filings/", headers={"X-API-Key": "wrong"})
        assert response.status_code == 401

    @pytest.mark.decision("D2")
    @pytest.mark.parametrize("path", ["/api/auth/session", "/api/users/", "/api/filings/"])
    def test_a_session_that_cannot_be_read_is_not_a_401(self, client, monkeypatch, path):
        """The browser would otherwise sign everyone out during an outage."""
        del app.dependency_overrides[require_session]
        pool = MagicMock()
        pool.connection.side_effect = PoolTimeout("no connection")
        monkeypatch.setattr(app.state, "accounts", AccountStore(pool), raising=False)
        _check_503(client.get(path, headers={"cookie": f"{SESSION_COOKIE}=any"}))
        _check_503(client.get(path))  # asking whether an admin exists fails too
        body = {"username": "jane", "password": "correct horse battery"}
        _check_503(client.post("/api/auth/sign-in", json=body))

    def test_the_log_names_no_filing(self, client, caplog):
        app.dependency_overrides[get_registry] = lambda: _registry_without_a_server()
        package_logger = logging.getLogger("sec_semantic_search")
        package_logger.addHandler(caplog.handler)
        try:
            _check_503(client.get(f"/api/filings/{ACCESSION}"))
        finally:
            package_logger.removeHandler(caplog.handler)
        assert "database is unavailable" in caplog.text
        assert ACCESSION not in caplog.text


def _registry_without_a_server() -> MetadataRegistry:
    pool = MagicMock()
    pool.connection.side_effect = PoolTimeout(f"no connection for {ACCESSION}")
    return MetadataRegistry(pool)


def _task_manager() -> TaskManager:
    manager = TaskManager.__new__(TaskManager)
    manager._tasks = {}
    manager._registry = _NoDatabase()
    return manager


@pytest.mark.parametrize("lost_at", ["the session", "the task"])
def test_the_websocket_asks_the_client_to_come_back(monkeypatch, lost_at):
    """1013, not 4404 or 4001: the browser gives up on those and reconnects after the others."""
    monkeypatch.setattr(get_settings().api, "key", None)
    accounts = _NoDatabase() if lost_at == "the session" else MagicMock()
    monkeypatch.setattr(app.state, "accounts", accounts, raising=False)
    app.state.task_manager = _task_manager()
    try:
        with TestClient(app).websocket_connect(
            "/ws/ingest/pruned-long-ago",
            headers={
                "origin": get_settings().api.cors_origins[0],
                "cookie": f"{SESSION_COOKIE}=any",
            },
        ) as websocket:
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_json()
    finally:
        del app.state.task_manager
    assert closed.value.code == 1013


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [["manage", "status"], ["manage", "list"]])
def test_the_cli_prints_one_message_instead_of_a_traceback(command, monkeypatch):
    from sec_semantic_search.cli import manage
    from sec_semantic_search.cli.main import app as cli

    def unreachable():
        raise DatabaseError("Cannot connect to PostgreSQL as x.", "[bold]server text[/bold]")

    monkeypatch.setattr(manage, "MetadataRegistry", unreachable)
    result = CliRunner().invoke(cli, command)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Cannot connect to PostgreSQL as x." in result.output
    assert "[bold]server text[/bold]" in result.output  # printed as text, not markup
    assert "Traceback" not in result.output


def test_the_limits_are_the_decisions():
    assert (REQUEST_LIMITS.statement, REQUEST_LIMITS.lock) == (5, 2)
    assert (WORKER_LIMITS.statement, WORKER_LIMITS.lock) == (120, 10)
    assert (postgres.MAINTENANCE_LIMITS.statement, postgres.MAINTENANCE_LIMITS.lock) == (0, 10)
    assert postgres.POOL_WAIT_SECONDS == 2
