"""
The schema migrations: numbered plain-SQL files and their runner (D54).

The files live in ``database/migrations/`` inside the package, named
``NNNN_name.sql`` and numbered from ``0001`` without a gap. Only the
``migrate`` job applies them (``database/migrate.py``), connected as the
**owner** role, so every object they create belongs to it.

- One runner at a time: the runner holds a PostgreSQL advisory lock for
  the whole run, and a second one waits for it.
- Each file runs in one transaction together with the row that records
  it, so a failed file leaves neither a change nor a record. A file whose
  first line is ``-- migrate: no-transaction`` runs outside a transaction,
  for statements PostgreSQL refuses inside one (``CREATE INDEX
  CONCURRENTLY``); such a file holds exactly one statement, and its row is
  written after it succeeds.
- Each applied file's SHA-256 is recorded; the runner refuses to go on if
  an applied file has changed, or if the database holds a version this
  release does not ship. Forward only: going back means restoring the
  pre-upgrade backup (D40, D62).
- The app never migrates: ``check_schema_version()`` runs when a process
  opens its pool and refuses any version other than the one its own files
  reach.

Role names are written ``{owner}``, ``{app}`` and ``{maintenance}`` in the
files and filled in, quoted, when a file runs; a literal brace is written
twice. The checksum is taken over the file's bytes as shipped.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus

from sec_semantic_search.core import DatabaseError, get_logger

if TYPE_CHECKING:
    from sec_semantic_search.database.postgres import Roles

logger = get_logger(__name__)

#: The folder, inside this package, that holds the migration files.
MIGRATIONS_FOLDER = "migrations"

#: ``0001_create_filings.sql``: four digits, then lower-case words.
FILE_NAME = re.compile(r"^(?P<version>\d{4})_[a-z0-9]+(?:_[a-z0-9]+)*\.sql$")

#: The first line of a file that must run outside a transaction.
NO_TRANSACTION_MARK = "-- migrate: no-transaction"

#: The advisory lock every runner takes. Advisory locks are per database, so
#: the key only has to differ from the product's other advisory locks.
LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"sec_semantic_search schema migrations").digest()[:8], "big", signed=True
)

#: The runner's own table: one row per applied file.
TABLE = sql.Identifier("public", "schema_migrations")

_PLACEHOLDERS = ("owner", "app", "maintenance")


@dataclass(frozen=True)
class Migration:
    """One migration file."""

    version: int
    name: str
    text: str
    checksum: str
    in_transaction: bool

    def statement(self, roles: Roles) -> sql.Composed:
        """The file's SQL with the role names filled in, quoted."""
        return sql.SQL(self.text).format(
            owner=sql.Identifier(roles.owner),
            app=sql.Identifier(roles.app),
            maintenance=sql.Identifier(roles.maintenance),
        )


# ---------------------------------------------------------------------------
# The files
# ---------------------------------------------------------------------------


def packaged_folder() -> Traversable:
    """The migration folder this release ships."""
    return resources.files(__package__).joinpath(MIGRATIONS_FOLDER)


def load_migrations(folder: Traversable | None = None) -> tuple[Migration, ...]:
    """Read and check every migration file, in version order.

    Refuses a ``.sql`` file with another name, a number used twice, a gap
    in the numbering, a file that is not UTF-8 and an unknown placeholder,
    before anything runs. Other files (the folder's README) are ignored.
    """
    folder = packaged_folder() if folder is None else folder
    found: dict[int, Migration] = {}
    for entry in folder.iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = FILE_NAME.match(entry.name)
        if match is None:
            raise DatabaseError(
                f"Migration file {entry.name!r} is not named NNNN_name.sql "
                "(four digits, then lower-case words joined by underscores)."
            )
        version = int(match["version"])
        if version in found:
            raise DatabaseError(
                f"Migration files {found[version].name} and {entry.name} share version {version}."
            )
        found[version] = _read(entry, version)
    migrations = tuple(found[version] for version in sorted(found))
    for expected, migration in enumerate(migrations, start=1):
        if migration.version != expected:
            raise DatabaseError(
                f"Migration {expected:04d} is missing: the files are numbered from 0001 "
                "without a gap."
            )
    return migrations


def _read(entry: Traversable, version: int) -> Migration:
    data = entry.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise DatabaseError(f"Migration file {entry.name} is not UTF-8.") from None
    migration = Migration(
        version=version,
        name=entry.name,
        text=text,
        checksum=hashlib.sha256(data).hexdigest(),
        in_transaction=text.splitlines()[0].strip() != NO_TRANSACTION_MARK if text else True,
    )
    try:
        sql.SQL(text).format(**dict.fromkeys(_PLACEHOLDERS, sql.Identifier("x")))
    except (KeyError, IndexError, ValueError):
        raise DatabaseError(
            f"Migration file {entry.name} uses a placeholder other than "
            "{owner}, {app} and {maintenance}; write a literal brace twice."
        ) from None
    return migration


def expected_version(migrations: Sequence[Migration] | None = None) -> int:
    """The schema version this release's files reach (0 without any)."""
    migrations = load_migrations() if migrations is None else migrations
    return migrations[-1].version if migrations else 0


# ---------------------------------------------------------------------------
# The runner (migrate job only)
# ---------------------------------------------------------------------------


def apply_migrations(
    conn: psycopg.Connection[tuple[Any, ...]],
    roles: Roles,
    migrations: Sequence[Migration] | None = None,
) -> list[Migration]:
    """Apply the files the database does not have yet; return them.

    ``conn`` is the owner role's own connection, with no transaction open;
    it is switched to autocommit and its ``search_path`` pinned to ``public``.
    Refuses a superuser and a role that does not own the database. Raises
    ``DatabaseError`` and stops at the first problem: files already applied
    stay applied.

    Errors name the file, the SQLSTATE and the error class only: the
    server's message can quote data (a duplicate key's value), and the
    operator finds it in PostgreSQL's own log.
    """
    migrations = load_migrations() if migrations is None else migrations
    conn.autocommit = True
    try:
        # Unqualified names in a file must not land in a schema named after
        # the role ("$user" comes first in the default search path).
        conn.execute("SET search_path TO public")
        _refuse_wrong_role(conn)
        with _advisory_lock(conn):
            with conn.transaction():
                _prepare_table(conn, roles)
            applied = {
                version: (name, checksum)
                for version, name, checksum in conn.execute(
                    sql.SQL("SELECT version, name, checksum FROM {}").format(TABLE)
                )
            }
            _refuse_changed_history(applied, migrations)
            done = []
            for migration in migrations:
                if migration.version not in applied:
                    _apply(conn, migration, roles)
                    done.append(migration)
    except psycopg.Error as exc:
        raise DatabaseError("The migration runner failed.", _error_class(exc)) from None
    return done


def _error_class(exc: psycopg.Error) -> str:
    """What an error was, without the server's text, which can quote data."""
    return f"SQLSTATE {exc.sqlstate or 'unknown'} ({type(exc).__name__})"


def _refuse_wrong_role(conn: psycopg.Connection[tuple[Any, ...]]) -> None:
    """Run only as the database's owner role, never as a superuser.

    The objects a file creates belong to the role that runs it, and a
    superuser would also run a file with rights no migration needs.
    """
    row = conn.execute(
        """
        SELECT session_role.rolsuper OR current_role_row.rolsuper,
               pg_get_userbyid(datdba) = current_user
        FROM pg_catalog.pg_roles AS session_role,
             pg_catalog.pg_roles AS current_role_row,
             pg_catalog.pg_database
        WHERE session_role.rolname = session_user
            AND current_role_row.rolname = current_user
            AND datname = current_database()
        """
    ).fetchone()
    if row is None or row[0]:
        raise DatabaseError(
            "The migration runner refuses a superuser: it runs as the database's owner role."
        )
    if not row[1]:
        raise DatabaseError(
            "The migration runner's role does not own the database: "
            "it runs as the database's owner role."
        )


@contextmanager
def _advisory_lock(conn: psycopg.Connection[tuple[Any, ...]]) -> Iterator[None]:
    """Hold the runner's lock for this session; wait for another runner.

    Only this wait has no ``lock_timeout`` (D74): the other runner may be
    building an index. The files themselves run under the connection's limit.
    """
    row = conn.execute("SELECT pg_try_advisory_lock(%s)", [LOCK_KEY]).fetchone()
    if not (row and row[0]):
        logger.info("Another migrate job holds the migration lock; waiting for it")
        conn.execute("SET lock_timeout = 0")
        conn.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
        conn.execute("RESET lock_timeout")
    try:
        yield
    finally:
        # A broken session has already lost the lock with its connection.
        if not conn.closed and not conn.broken:
            conn.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])


def _prepare_table(conn: psycopg.Connection[tuple[Any, ...]], roles: Roles) -> None:
    """Create the runner's table; the app and maintenance roles may only read it.

    Rights granted on it by hand are taken back on every run, as the role
    script does for the database: a role that could write here could make
    the app accept a schema it does not have.
    """
    readers = sql.SQL(", ").join([sql.Identifier(roles.app), sql.Identifier(roles.maintenance)])
    conn.execute(
        sql.SQL(
            """
            CREATE TABLE IF NOT EXISTS {table} (
                version integer PRIMARY KEY CHECK (version > 0),
                name text NOT NULL,
                checksum text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            );
            REVOKE ALL ON {table} FROM PUBLIC, {readers};
            GRANT SELECT ON {table} TO {readers};
            """
        ).format(table=TABLE, readers=readers)
    )


def _refuse_changed_history(
    applied: dict[int, tuple[str, str]], migrations: Sequence[Migration]
) -> None:
    shipped = {migration.version: migration for migration in migrations}
    for version, (name, checksum) in sorted(applied.items()):
        migration = shipped.get(version)
        if migration is None:
            raise DatabaseError(
                f"The database has migration {version:04d}, which this release does not ship. "
                "A release never runs on a newer schema; to go back, restore the "
                "pre-upgrade backup."
            )
        if migration.checksum != checksum:
            raise DatabaseError(
                f"Migration {migration.name} has changed since it was applied. "
                "An applied file never changes: write a new migration instead."
            )
        if migration.name != name:
            raise DatabaseError(
                f"Migration {version:04d} was applied as {name} and is shipped as "
                f"{migration.name}. An applied file is never renamed."
            )
    if applied and sorted(applied) != list(range(1, max(applied) + 1)):
        raise DatabaseError("The database's migration record has a gap; it was edited by hand.")


class _EndedItsTransaction(Exception):
    """A file ran COMMIT or ROLLBACK itself (``_apply``)."""


def _apply(conn: psycopg.Connection[tuple[Any, ...]], migration: Migration, roles: Roles) -> None:
    record = sql.SQL("INSERT INTO {} (version, name, checksum) VALUES (%s, %s, %s)").format(TABLE)
    values = (migration.version, migration.name, migration.checksum)
    try:
        if migration.in_transaction:
            _apply_in_transaction(conn, migration.statement(roles), record, values)
        else:
            conn.execute(migration.statement(roles))
            with conn.transaction():
                conn.execute(record, values)
    except _EndedItsTransaction:
        raise DatabaseError(
            f"Migration {migration.name} ended the runner's transaction itself (COMMIT or "
            "ROLLBACK in the file), so part of it may be committed and nothing was recorded. "
            "Remove that statement and check the database before running it again."
        ) from None
    except psycopg.Error as exc:
        outcome = (
            "nothing of it was applied"
            if migration.in_transaction
            else "it ran outside a transaction, so check what it left before running again"
        )
        raise DatabaseError(
            f"Migration {migration.name} failed; {outcome}.", _error_class(exc)
        ) from None
    logger.info("Applied migration %s", migration.name)


def _apply_in_transaction(
    conn: psycopg.Connection[tuple[Any, ...]],
    statement: sql.Composed,
    record: sql.Composed,
    values: tuple[int, str, str],
) -> None:
    """Run a file and its record in one transaction, and prove it stayed one.

    PostgreSQL cannot stop a COMMIT or ROLLBACK sent inside the file, so the
    runner checks afterwards, by the transaction's ID: on success the file
    must end in the same transaction (after a COMMIT, a ROLLBACK or
    ``COMMIT AND CHAIN`` the next statement runs in a new one, with a new
    ID); on failure, the connection must still be in the runner's (aborted)
    transaction, and after the rollback that ID must not have been
    committed. Not caught: a file that ends the runner's transaction with
    ``ROLLBACK AND CHAIN``, commits a change with ``COMMIT AND CHAIN`` and
    then fails. No shipped file can do any of this: a test refuses one that
    contains transaction control (``test_database_migrations.py``).
    """
    xid = None
    ended = False
    try:
        with conn.transaction():
            row = conn.execute("SELECT pg_current_xact_id()::text").fetchone()
            xid = row[0] if row else None
            try:
                conn.execute(statement)
            except psycopg.Error:
                # A failure inside the runner's transaction leaves it aborted;
                # idle means the file had ended it before failing.
                ended = conn.info.transaction_status != TransactionStatus.INERROR
                raise
            # After a COMMIT or ROLLBACK this query runs in a new transaction.
            row = conn.execute("SELECT pg_current_xact_id()::text").fetchone()
            if row is None or row[0] != xid:
                raise _EndedItsTransaction
            conn.execute(record, values)
    except psycopg.Error:
        if ended:
            raise _EndedItsTransaction from None
        if xid is not None:
            row = conn.execute("SELECT pg_xact_status(%s::xid8)", [xid]).fetchone()
            if row and row[0] == "committed":
                raise _EndedItsTransaction from None
        raise


# ---------------------------------------------------------------------------
# The app's check (every process that opens a pool)
# ---------------------------------------------------------------------------


def check_schema_version(conn: psycopg.Connection[tuple[Any, ...]], expected: int) -> None:
    """Refuse to run on any schema version but ``expected``."""
    try:
        row = conn.execute(
            sql.SQL("SELECT coalesce(max(version), 0) FROM {}").format(TABLE)
        ).fetchone()
    except (psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege):
        raise DatabaseError(
            "The database has no schema version: run this release's migrate job first."
        ) from None
    found = int(row[0]) if row else 0
    if found < expected:
        raise DatabaseError(
            f"The database schema is at version {found}; this release needs version "
            f"{expected}. Run this release's migrate job first."
        )
    if found > expected:
        raise DatabaseError(
            f"The database schema is at version {found}, newer than this release's version "
            f"{expected}. Run the release that migrated it, or restore the pre-upgrade backup."
        )
