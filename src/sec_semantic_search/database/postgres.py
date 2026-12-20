"""
PostgreSQL connections, roles and the per-process pool (D69, D55, D74).

Each process keeps one pool and connects directly: no transaction-mode
pooler, because LISTEN needs a connection of its own (D32). The API
connects as the **app** role, which may change data but not the schema.
The superuser is used only by the ``db-roles`` job and the **owner** role
only by the ``migrate`` job (both in ``database/migrate.py``).

Passwords are read from their files when a connection is made (D5). They
never appear in a settings object, an error or a log line.

Opening a pool also checks the schema version, so no process runs on a
schema other than the one its release's migration files reach (D54).

A slow or missing server fails fast (D74): a caller waits 2 s for a pooled
connection, every connection carries its type's time limits, the pool
checks a connection before it hands it out, and looking up the server's
name has a limit too.
"""

import queue
import selectors
import socket
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.pq import ExecStatus
from psycopg_pool import ConnectionPool, PoolTimeout

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DatabaseError, DatabaseUnavailableError, get_logger
from sec_semantic_search.database.schema import LOCK_KEY, check_schema_version, expected_version

logger = get_logger(__name__)

type AppPool = ConnectionPool[psycopg.Connection[tuple[Any, ...]]]


@dataclass(frozen=True)
class Roles:
    """The names of the three database roles."""

    owner: str
    app: str
    maintenance: str


#: Roles belong to the whole server, not to one database, so the names carry
#: the product's.
ROLES = Roles(
    owner="sec_semantic_owner",
    app="sec_semantic_app",
    maintenance="sec_semantic_maintenance",
)

#: The bundled server's bootstrap superuser; only the db-roles job uses it.
SUPERUSER = "postgres"

#: Connections the API keeps open at most. The installer's connection budget
#: (step 7) adds this up with the other processes'.
POOL_MAX_SIZE = 10

#: How long a process waits for PostgreSQL at start before it gives up.
START_TIMEOUT_SECONDS = 30.0

#: How long a caller waits for a pooled connection (D74). The pool also stops
#: retrying a failed connection after this long, so the next caller starts a
#: new attempt at once. With the library's 300 s its growing delays would keep
#: answering 503 for up to minutes after the server is back.
POOL_WAIT_SECONDS = 2.0

#: How long one attempt to connect, for the pool, may take. Looking up the
#: host name has the same limit of its own (``_addresses()``).
CONNECT_TIMEOUT_SECONDS = 2

#: How long the check before a connection is handed out may take. Below the
#: pool wait, so a server that accepts data but never answers cannot hold a
#: caller beyond it.
CHECK_TIMEOUT_SECONDS = 1.0

#: TCP keepalives: the first probe after 60 s of silence (D74), then every
#: 10 s; the connection is dead after three without an answer.
KEEPALIVES: Mapping[str, int] = {
    "keepalives": 1,
    "keepalives_idle": 60,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}

#: How long sent data may stay unacknowledged before the connection is given
#: up, in milliseconds. Without it a query sent just after the network broke
#: silently waits for the kernel's retries, about 15 minutes. Not covered: a
#: server that still acknowledges but never answers (D72's deadline, step 6).
TCP_USER_TIMEOUT_MS = 10_000


@dataclass(frozen=True)
class Limits:
    """A connection type's time limits in seconds; 0 is no limit (D74).

    The values are initial ones, confirmed by gate E1.
    """

    statement: int
    lock: int
    idle_in_transaction: int = 60

    def options(self) -> str:
        """The limits as libpq's ``options``, so they hold from the first statement.

        Always passed, also for "no limit": libpq would otherwise take
        ``PGOPTIONS`` from the environment.
        """
        return (
            f"-c statement_timeout={self.statement * 1000}"
            f" -c lock_timeout={self.lock * 1000}"
            f" -c idle_in_transaction_session_timeout={self.idle_in_transaction * 1000}"
        )

    def set_local(self) -> sql.Composed:
        """Statements that put these limits on the current transaction only."""
        return sql.SQL("SET LOCAL statement_timeout = {}; SET LOCAL lock_timeout = {}").format(
            sql.Literal(self.statement * 1000), sql.Literal(self.lock * 1000)
        )


#: The API's requests.
REQUEST_LIMITS = Limits(statement=5, lock=2)

#: Saving a processed filing, and the CLI, which has no request to answer.
WORKER_LIMITS = Limits(statement=120, lock=10)

#: The db-roles and migrate jobs, index builds included.
MAINTENANCE_LIMITS = Limits(statement=0, lock=10)


@dataclass(frozen=True)
class ConnectionTarget:
    """Who connects where. Every field is given to libpq explicitly.

    libpq fills a missing parameter from its own variables (``PGUSER``,
    ``PGPASSWORD``) or ``~/.pgpass``, so an unset one could connect as
    another role without an error. ``repr`` leaves the password out.
    """

    host: str
    port: int
    database: str
    user: str
    password: str
    application_name: str

    def __repr__(self) -> str:
        return f"ConnectionTarget({self})"

    def __str__(self) -> str:
        return f"{self.user} at {self.host}:{self.port}/{self.database}"

    def parameters(self) -> dict[str, str | int]:
        return {
            "host": self.host,
            "port": self.port,
            "dbname": self.database,
            "user": self.user,
            "password": self.password,
            "application_name": self.application_name,
        }


def read_password(key: str, path: str | None) -> str:
    """Return the password in the file that setting ``key`` names.

    Errors name the setting, never the path or the content.
    """
    if not path:
        raise DatabaseError(f"{key} is not set.")
    try:
        password = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        # Both exception texts can carry the path or the file's bytes.
        raise DatabaseError(f"{key} names a file that cannot be read as text.") from None
    if not password:
        raise DatabaseError(f"{key} names an empty file.")
    return password


def app_target(application_name: str) -> ConnectionTarget:
    """The app role's connection, from the settings."""
    database = get_settings().database
    return ConnectionTarget(
        host=database.host,
        port=database.port,
        database=database.name,
        user=ROLES.app,
        password=read_password("DB_PASSWORD_FILE", database.password_file),
        application_name=application_name,
    )


def _addresses(host: str, port: int, timeout: float) -> dict[str, str]:
    """``host`` and its addresses as libpq's parameters, looked up within ``timeout`` seconds.

    ``getaddrinfo()`` has no limit, and ``connect_timeout`` does not cover
    it. On Podman the name of a stopped container takes 20 to 40 s to fail,
    which kept the pool's workers busy long after the server was back.

    So each attempt looks the name up in a thread of its own and gives up
    on it after ``timeout``. Never wait for an earlier attempt's lookup
    instead: one begun during the outage stays stuck after it. A thread
    given up on ends with its lookup, so their number stays bounded (30 at
    most with 60 clients waiting), and a daemon thread does not delay the
    process's exit.

    The addresses go to the driver, which would otherwise look the name up
    again without a limit (or take ``PGHOSTADDR`` from the environment).
    ``host`` stays the name: TLS checks the certificate against it. Every
    address is tried in turn, as the driver does itself.
    """
    if host.startswith(("/", "@")):  # a local socket
        return {"host": host}
    answer: queue.SimpleQueue[list[str] | Exception] = queue.SimpleQueue()

    def look_up() -> None:
        try:
            found = socket.getaddrinfo(
                host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
            )
            answer.put([str(entry[4][0]) for entry in found])
        except Exception as exc:  # noqa: BLE001 - raised by the caller, below
            answer.put(exc)

    threading.Thread(target=look_up, name="postgres-host-lookup", daemon=True).start()
    try:
        found = answer.get(timeout=timeout)
    except queue.Empty:
        raise psycopg.OperationalError(
            f"the host name {host!r} was not resolved within {timeout:g} s"
        ) from None
    if isinstance(found, Exception):
        raise psycopg.OperationalError(f"the host name {host!r} was not resolved: {found}")
    return {"host": ",".join([host] * len(found)), "hostaddr": ",".join(found)}


def _parameters(target: ConnectionTarget, limits: Limits, connect_timeout: int) -> dict[str, Any]:
    """Every libpq parameter of a connection: who, its time limits, how it notices a dead peer.

    Looks the host name up, so call it for each attempt to connect.
    """
    return {
        **target.parameters(),
        **_addresses(target.host, target.port, connect_timeout),
        **KEEPALIVES,
        "tcp_user_timeout": TCP_USER_TIMEOUT_MS,
        "connect_timeout": connect_timeout,
        "options": limits.options(),
    }


def is_unavailable(exc: psycopg.Error) -> bool:
    """Whether ``exc`` means the server cannot be reached, not that it refused something.

    No SQLSTATE: the error is the client's own (no connection within the
    wait, or one that broke). Class 08: connection exceptions. The others:
    the server is stopping or starting, crashed, or has no connection left.
    """
    if not isinstance(exc, psycopg.OperationalError):
        return False
    state = exc.sqlstate
    return state is None or state.startswith("08") or state in {"57P01", "57P02", "57P03", "53300"}


def database_error(failure: str, exc: psycopg.Error) -> DatabaseError:
    """``exc`` as the product's error, without the server's text (D14).

    A PostgreSQL error's message and detail can quote the row (a unique
    violation names the accession number), so only the SQLSTATE and the
    class reach ``details``. Raise it ``from None``, so that no traceback
    (the API logs some) carries the original. PostgreSQL's own log keeps
    the detail.
    """
    kind = DatabaseUnavailableError if is_unavailable(exc) else DatabaseError
    return kind(failure, details=f"SQLSTATE {exc.sqlstate or 'unknown'} ({type(exc).__name__})")


def _check_connection(conn: psycopg.Connection[tuple[Any, ...]], timeout: float) -> None:
    """Raise unless the server answers an empty query within ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    pgconn = conn.pgconn
    pgconn.send_query(b"")
    with selectors.DefaultSelector() as selector:
        selector.register(pgconn.socket, selectors.EVENT_READ)
        while True:
            pgconn.flush()
            while not pgconn.is_busy():
                result = pgconn.get_result()
                if result is None:
                    return
                if result.status != ExecStatus.EMPTY_QUERY:
                    raise psycopg.OperationalError("the connection is not usable")
            if not selector.select(max(0.0, deadline - time.monotonic())):
                raise psycopg.OperationalError("the server did not answer the connection check")
            pgconn.consume_input()


class _CheckedPool(ConnectionPool[psycopg.Connection[tuple[Any, ...]]]):
    """A pool that checks each connection before handing it out (D74).

    One that broke while idle, as all do when the server restarts, is
    replaced, and no caller sees it. The other idle ones are then replaced
    too, unchecked: what broke one has usually broken them all, and when a
    firewall has dropped them silently each check takes its full second, so
    a caller would use up its wait on two of them although the server is
    well. Not the library's ``check`` option: it
    waits for an answer without a limit, and sleeps 1 s, then 2 s, between
    two broken connections, so a few of them use up a caller's whole wait
    although the server is back.
    """

    def getconn(self, timeout: float | None = None) -> psycopg.Connection[tuple[Any, ...]]:
        wait = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + wait
        while (left := deadline - time.monotonic()) > 0:
            conn = super().getconn(left)
            try:
                _check_connection(conn, min(CHECK_TIMEOUT_SECONDS, left))
            except psycopg.Error:
                conn.close()
                self.putconn(conn)  # closed, so the pool opens another one
                self.drain()
            except BaseException:
                conn.close()
                self.putconn(conn)
                raise
            else:
                return conn
        raise PoolTimeout(f"no working connection after {wait:g} s")


def connect(target: ConnectionTarget) -> psycopg.Connection[tuple[Any, ...]]:
    """Open one connection, outside any pool, with the maintenance limits."""
    try:
        return psycopg.connect(
            **_parameters(target, MAINTENANCE_LIMITS, int(START_TIMEOUT_SECONDS))
        )
    except psycopg.OperationalError as exc:
        raise DatabaseError(f"Cannot connect to PostgreSQL as {target}.", str(exc)) from exc


def open_pool(
    target: ConnectionTarget,
    *,
    max_size: int = POOL_MAX_SIZE,
    timeout: float = START_TIMEOUT_SECONDS,
    schema_version: int | None = None,
    limits: Limits = REQUEST_LIMITS,
) -> AppPool:
    """Open this process's pool, or raise ``DatabaseError``.

    ``timeout`` is the wait for the server at start; afterwards a caller
    waits ``POOL_WAIT_SECONDS`` for a connection. ``limits`` holds for every
    connection of the pool.

    Refuses a role that could change the schema or administer the server:
    nothing runs with those rights after the db-roles and migrate jobs (D69).
    Any membership in another role counts, as in the role script. Then refuses
    a schema at any version but ``schema_version``, by default the one this
    release's migration files reach (D54).
    """
    expected = expected_version() if schema_version is None else schema_version
    pool: AppPool = _CheckedPool(
        # Called for every attempt, so a server that moved is found again.
        kwargs=lambda: _parameters(target, limits, CONNECT_TIMEOUT_SECONDS),
        min_size=1,
        max_size=max_size,
        open=False,
        name=target.application_name,
    )
    try:
        pool.open(wait=True, timeout=timeout)
        with pool.connection() as conn:
            _refuse_privileged_role(conn)
            check_schema_version(conn, expected)
    except PoolTimeout as exc:
        pool.close()
        raise DatabaseError(
            f"Cannot connect to PostgreSQL as {target} within {timeout:g} s."
        ) from exc
    except BaseException:
        pool.close()
        raise
    # Only now: during the start the pool itself keeps retrying for ``timeout``.
    pool.timeout = pool.reconnect_timeout = POOL_WAIT_SECONDS
    logger.info("PostgreSQL pool open as %s", target)
    return pool


def _refuse_privileged_role(conn: psycopg.Connection[tuple[Any, ...]]) -> None:
    """Refuse a role with more rights than data (``open_pool``).

    The db-roles job refuses such a role too, but it does not run when only
    the API restarts, nor against an external server (step 7). A membership
    is refused whatever the other role may do: the product's roles need
    none, and a built-in one can be enough to run programs on the server
    (``pg_execute_server_program``).
    """
    row = conn.execute(
        """
        SELECT rolname,
               rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
               OR has_database_privilege(current_database(), 'CREATE')
               OR EXISTS (
                   SELECT FROM pg_catalog.pg_namespace AS namespace
                   WHERE has_schema_privilege(namespace.oid, 'CREATE')
               )
               OR EXISTS (
                   SELECT FROM pg_catalog.pg_auth_members AS membership
                   WHERE membership.member = role.oid
               )
        FROM pg_catalog.pg_roles AS role
        WHERE rolname = current_user
        """
    ).fetchone()
    if row is None or row[1]:
        raise DatabaseError(
            "The PostgreSQL role has administrative or schema rights, or is a member of "
            "another role; the application runs only as a role without them.",
        )


def roles_script(database: str, roles: Roles) -> sql.Composed:
    """Return the role script (``roles.sql``) with its names filled in."""
    text = resources.files(__package__).joinpath("roles.sql").read_text(encoding="utf-8")
    return sql.SQL(text).format(
        database=sql.Identifier(database),
        owner=sql.Identifier(roles.owner),
        app=sql.Identifier(roles.app),
        maintenance=sql.Identifier(roles.maintenance),
        owner_name=sql.Literal(roles.owner),
        app_name=sql.Literal(roles.app),
        maintenance_name=sql.Literal(roles.maintenance),
    )


def apply_roles(
    conn: psycopg.Connection[tuple[Any, ...]], roles: Roles, passwords: Mapping[str, str]
) -> None:
    """Create or check the roles and set their passwords, in one transaction.

    ``passwords`` maps each role's name to its password. The server gets only
    the SCRAM verifier, so no password can appear in its log.

    The transaction first takes the migration runner's lock (D54), so two
    db-roles jobs never run the script at once: concurrent ``CREATE ROLE`` or
    ``GRANT`` fail rather than wait. The lock ends with the transaction,
    before the same job's runner takes it for the migration files. Only this
    wait has no ``lock_timeout``: the other job may take longer.
    """
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = 0")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK_KEY])
        conn.execute("SET LOCAL lock_timeout TO DEFAULT")
        conn.execute(roles_script(conn.info.dbname, roles))
        for role in (roles.owner, roles.app, roles.maintenance):
            verifier = conn.pgconn.encrypt_password(
                passwords[role].encode(), role.encode(), b"scram-sha-256"
            )
            conn.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(verifier.decode())
                )
            )
