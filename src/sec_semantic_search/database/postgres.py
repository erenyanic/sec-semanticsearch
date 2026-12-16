"""
PostgreSQL connections, roles and the per-process pool (D69, D55).

Each process keeps one pool and connects directly: no transaction-mode
pooler, because LISTEN needs a connection of its own (D32). The API
connects as the **app** role, which may change data but not the schema.
The superuser is used only by the ``db-roles`` job and the **owner** role
only by the ``migrate`` job (both in ``database/migrate.py``).

Passwords are read from their files when a connection is made (D5). They
never appear in a settings object, an error or a log line.

Opening a pool also checks the schema version, so no process runs on a
schema other than the one its release's migration files reach (D54).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, cast

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool, PoolTimeout

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DatabaseError, get_logger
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


def connect(target: ConnectionTarget) -> psycopg.Connection[tuple[Any, ...]]:
    """Open one connection, outside any pool."""
    try:
        return psycopg.connect(
            **cast(dict[str, Any], target.parameters()),
            connect_timeout=int(START_TIMEOUT_SECONDS),
        )
    except psycopg.OperationalError as exc:
        raise DatabaseError(f"Cannot connect to PostgreSQL as {target}.", str(exc)) from exc


def open_pool(
    target: ConnectionTarget,
    *,
    max_size: int = POOL_MAX_SIZE,
    timeout: float = START_TIMEOUT_SECONDS,
    schema_version: int | None = None,
) -> AppPool:
    """Open this process's pool, or raise ``DatabaseError``.

    Refuses a role that could change the schema or administer the server:
    nothing runs with those rights after the db-roles and migrate jobs (D69). Then refuses
    a schema at any version but ``schema_version``, by default the one this
    release's migration files reach (D54).
    """
    expected = expected_version() if schema_version is None else schema_version
    pool: AppPool = ConnectionPool(
        kwargs=target.parameters(),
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
    logger.info("PostgreSQL pool open as %s", target)
    return pool


def _refuse_privileged_role(conn: psycopg.Connection[tuple[Any, ...]]) -> None:
    row = conn.execute(
        """
        SELECT rolname,
               rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
               OR has_database_privilege(current_database(), 'CREATE')
               OR has_schema_privilege('public', 'CREATE')
        FROM pg_catalog.pg_roles
        WHERE rolname = current_user
        """
    ).fetchone()
    if row is None or row[1]:
        raise DatabaseError(
            "The PostgreSQL role has administrative or schema rights; "
            "the application runs only as a role without them.",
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
    before the same job's runner takes it for the migration files.
    """
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK_KEY])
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
