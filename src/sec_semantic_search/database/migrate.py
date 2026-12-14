"""
The ``migrate`` job: prepares the database, then exits (D69, D54).

A one-shot process that runs before the API starts. Today it applies the
role script; the numbered schema migrations join it at WI-1.2. It is the
only process that gets the superuser's and the owner's passwords.

Usage:
    sec-search-migrate
"""

import sys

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

logger = get_logger(__name__)

APPLICATION_NAME = "sec-search-migrate"


def run() -> None:
    """Apply the role script as the superuser."""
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
        application_name=APPLICATION_NAME,
    )
    with connect(superuser) as conn:
        try:
            apply_roles(conn, ROLES, passwords)
        except psycopg.Error as exc:
            raise DatabaseError("The role script failed.", str(exc)) from exc
    logger.info("Database roles are in place in %s", database.name)


def main() -> None:
    """Entry point: exit 1 with one log line on failure."""
    try:
        run()
    except DatabaseError as exc:
        logger.error("Migrate failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
