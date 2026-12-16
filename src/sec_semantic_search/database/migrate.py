"""
The two one-shot jobs that prepare the database, then exit (D69, D54).

Both run before the API starts, in this order:

- ``db-roles`` (``sec-search-db-roles``) applies the role script and the
  three role passwords, as the superuser. It is the only process that gets
  the superuser's password. Against an external PostgreSQL the database
  administrator runs the same script instead, and the installer leaves this
  job out (step 7).
- ``migrate`` (``sec-search-migrate``) applies the numbered schema
  migrations (``database/schema.py``) as the owner role, so the owner owns
  every table. It gets only the owner's password, and it is the only process
  that changes the schema.

Usage:
    sec-search-db-roles
    sec-search-migrate
"""

import sys
from collections.abc import Callable

import psycopg

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DatabaseError, get_logger
from sec_semantic_search.database.postgres import (
    ROLES,
    SUPERUSER,
    ConnectionTarget,
    apply_roles,
    connect,
    read_password,
)
from sec_semantic_search.database.schema import (
    apply_migrations,
    expected_version,
    load_migrations,
)

logger = get_logger(__name__)

ROLES_APPLICATION_NAME = "sec-search-db-roles"
APPLICATION_NAME = "sec-search-migrate"


def run_roles() -> None:
    """Apply the role script and the role passwords, as the superuser."""
    database = get_settings().database
    passwords = {
        ROLES.owner: read_password("DB_OWNER_PASSWORD_FILE", database.owner_password_file),
        ROLES.app: read_password("DB_PASSWORD_FILE", database.password_file),
        ROLES.maintenance: read_password(
            "DB_MAINTENANCE_PASSWORD_FILE", database.maintenance_password_file
        ),
    }
    superuser = ConnectionTarget(
        host=database.host,
        port=database.port,
        database=database.name,
        user=SUPERUSER,
        password=read_password("DB_SUPERUSER_PASSWORD_FILE", database.superuser_password_file),
        application_name=ROLES_APPLICATION_NAME,
    )
    with connect(superuser) as conn:
        try:
            apply_roles(conn, ROLES, passwords)
        except psycopg.Error as exc:
            raise DatabaseError("The role script failed.", str(exc)) from exc
    logger.info("Database roles are in place in %s", database.name)


def run() -> None:
    """Apply the migration files as the owner role."""
    database = get_settings().database
    migrations = load_migrations()
    owner = ConnectionTarget(
        host=database.host,
        port=database.port,
        database=database.name,
        user=ROLES.owner,
        password=read_password("DB_OWNER_PASSWORD_FILE", database.owner_password_file),
        application_name=APPLICATION_NAME,
    )
    with connect(owner) as conn:
        applied = apply_migrations(conn, ROLES, migrations)
    logger.info(
        "Schema at version %d in %s (%d migration(s) applied now)",
        expected_version(migrations),
        database.name,
        len(applied),
    )


def _exit_on_failure(job: Callable[[], None], name: str) -> None:
    try:
        job()
    except DatabaseError as exc:
        logger.error("%s failed: %s", name, exc)
        sys.exit(1)


def roles_main() -> None:
    """Entry point of ``db-roles``: exit 1 with one log line on failure."""
    _exit_on_failure(run_roles, "db-roles")


def main() -> None:
    """Entry point of ``migrate``: exit 1 with one log line on failure."""
    _exit_on_failure(run, "Migrate")


if __name__ == "__main__":
    main()
