"""
Database roles, the role script and the pool, on a real PostgreSQL (D69, D5).

Needs a server (``tests/postgres.py``): skipped without one, failed in CI.
CI runs the file on PostgreSQL 18 and 19 (D55). Each test gets its own
database and its own three roles.
"""

from __future__ import annotations

import ast
import logging
import os
import socket
import threading
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DatabaseError
from sec_semantic_search.database import migrate, postgres
from sec_semantic_search.database.postgres import (
    ConnectionTarget,
    Roles,
    app_target,
    apply_roles,
    connect,
    open_pool,
    read_password,
)
from sec_semantic_search.database.schema import LOCK_KEY, expected_version, load_migrations
from tests.postgres import RoleDatabase, lock_waiters, unavailable, until

pytestmark = pytest.mark.decision("D69")

MARK = "Zq7-marked-password"


def _refused(conn: psycopg.Connection, statement: str) -> bool:
    """Whether the server refuses ``statement`` for lack of rights."""
    try:
        with conn.transaction(force_rollback=True):
            conn.execute(statement)
    except psycopg.errors.InsufficientPrivilege:
        return True
    return False


def _snapshot(database: RoleDatabase) -> list[tuple]:
    """Everything the role script decides, except the password salts."""
    names = list(database.role_names)
    with database.superuser() as conn:
        return [
            *conn.execute(
                "SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,"
                " rolreplication, rolbypassrls, rolconnlimit FROM pg_roles"
                " WHERE rolname = ANY (%s) ORDER BY rolname",
                [names],
            ),
            *conn.execute(
                "SELECT pg_get_userbyid(datdba), datacl::text FROM pg_database"
                " WHERE datname = current_database()"
            ),
            *conn.execute("SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'"),
            *conn.execute("SELECT count(*) FROM pg_auth_members"),
            *conn.execute(
                "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace"
            ),
        ]


# ---------------------------------------------------------------------------
# What each role may do
# ---------------------------------------------------------------------------

SCHEMA_AND_SERVER_STATEMENTS = (
    "CREATE TABLE sneaky (id int)",
    "CREATE TEMP TABLE sneaky (id int)",
    "CREATE SCHEMA sneaky",
    "CREATE ROLE sneaky",
    "CREATE DATABASE sneaky",
    "CREATE EXTENSION pgcrypto",
    "SELECT pg_read_file('/etc/passwd')",
    "COPY (SELECT 1) TO PROGRAM 'true'",
    "ALTER SYSTEM SET log_statement = 'all'",
)


@pytest.mark.security
class TestRoleRights:
    @pytest.mark.parametrize("role", ["app", "maintenance"])
    def test_cannot_change_the_schema_or_the_server(self, role_database, role):
        name = getattr(role_database.roles, role)
        with psycopg.connect(**role_database.target(name).parameters(), autocommit=True) as conn:
            for statement in SCHEMA_AND_SERVER_STATEMENTS:
                # These two cannot run in a transaction block, and are refused first.
                if statement.startswith(("CREATE DATABASE", "ALTER SYSTEM")):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        conn.execute(statement)
                else:
                    assert _refused(conn, statement), f"{role} may run: {statement}"

    def test_the_check_notices_a_granted_right(self, role_database):
        """The test above must fail once the right exists."""
        with role_database.superuser() as conn:
            conn.execute(
                sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(
                    sql.Identifier(role_database.roles.app)
                )
            )
        with psycopg.connect(
            **role_database.target(role_database.roles.app).parameters(), autocommit=True
        ) as conn:
            assert not _refused(conn, "CREATE TABLE sneaky (id int)")

    def test_app_gets_only_what_a_table_grants(self, role_database):
        """No default rights: data only, and only where the migration says so."""
        roles = role_database.roles
        with psycopg.connect(**role_database.target(roles.owner).parameters()) as owner:
            owner.execute("CREATE TABLE closed (id int)")
            owner.execute("CREATE TABLE append_only (id int)")
            owner.execute(
                sql.SQL("GRANT SELECT, INSERT ON append_only TO {}").format(
                    sql.Identifier(roles.app)
                )
            )
        with psycopg.connect(
            **role_database.target(roles.app).parameters(), autocommit=True
        ) as conn:
            assert _refused(conn, "SELECT * FROM closed")
            conn.execute("INSERT INTO append_only VALUES (1)")
            assert conn.execute("SELECT id FROM append_only").fetchall() == [(1,)]
            for statement in (
                "UPDATE append_only SET id = 2",
                "DELETE FROM append_only",
                "TRUNCATE append_only",
                "ALTER TABLE append_only ADD COLUMN extra int",
                "DROP TABLE append_only",
            ):
                assert _refused(conn, statement), f"app may run: {statement}"

    def test_owner_changes_the_schema_but_not_the_server(self, role_database):
        with psycopg.connect(
            **role_database.target(role_database.roles.owner).parameters(), autocommit=True
        ) as conn:
            assert not _refused(conn, "CREATE TABLE fine (id int)")
            assert _refused(conn, "CREATE ROLE sneaky")
            assert _refused(conn, "SELECT pg_read_file('/etc/passwd')")

    def test_no_other_role_may_connect(self, role_database):
        """The database is closed to PUBLIC, so another product's role stays out."""
        with role_database.superuser() as conn:
            rights = conn.execute(
                "SELECT grantee, privilege_type FROM pg_database,"
                " aclexplode(datacl) WHERE datname = current_database() AND grantee = 0"
            ).fetchall()
        assert rights == []


# ---------------------------------------------------------------------------
# The script
# ---------------------------------------------------------------------------


class TestRoleScript:
    def test_running_it_again_changes_nothing(self, role_database):
        before = _snapshot(role_database)
        role_database.apply()
        assert _snapshot(role_database) == before

    @pytest.mark.security
    def test_takes_back_rights_granted_by_hand(self, role_database):
        before = _snapshot(role_database)
        app = sql.Identifier(role_database.roles.app)
        with role_database.superuser() as conn:
            conn.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO PUBLIC, {}").format(app))
            conn.execute(
                sql.SQL("GRANT ALL ON DATABASE {} TO PUBLIC, {}").format(
                    sql.Identifier(role_database.name), app
                )
            )
        assert _snapshot(role_database) != before
        role_database.apply()
        assert _snapshot(role_database) == before

    @pytest.mark.security
    @pytest.mark.parametrize(
        "attribute", ["SUPERUSER", "CREATEDB", "CREATEROLE", "REPLICATION", "BYPASSRLS"]
    )
    def test_refuses_a_role_with_an_administrative_attribute(self, role_database, attribute):
        with role_database.superuser() as conn:
            conn.execute(
                sql.SQL("ALTER ROLE {} " + attribute).format(
                    sql.Identifier(role_database.roles.app)
                )
            )
        with pytest.raises(psycopg.errors.RaiseException, match="administrative attribute"):
            role_database.apply()

    @pytest.mark.security
    def test_refuses_a_role_that_inherits_another(self, role_database):
        """Membership in the owner role would hand the app its rights."""
        roles = role_database.roles
        with role_database.superuser() as conn:
            conn.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(roles.owner), sql.Identifier(roles.app)
                )
            )
        with pytest.raises(psycopg.errors.RaiseException, match="member of another role"):
            role_database.apply()

    def test_a_failure_changes_nothing(self, role_database):
        """One transaction: a run that stops halfway sets no password at all."""
        roles = role_database.roles
        halfway = {roles.owner: "changed", roles.app: "changed"}  # none for maintenance
        with role_database.superuser() as conn, pytest.raises(KeyError):
            apply_roles(conn, roles, halfway)
        connect(role_database.target(roles.app)).close()

    def test_names_are_quoted(self):
        script = postgres.roles_script('a"b', Roles('o"x', "a'y", "m z")).as_string()
        assert 'ALTER DATABASE "a""b" OWNER TO "o""x"' in script
        assert "'a''y'" in script
        assert '"m z"' in script

    def test_names_carry_the_product(self):
        """Roles are shared by the whole server, so a bare `app` could collide."""
        for name in (postgres.ROLES.owner, postgres.ROLES.app, postgres.ROLES.maintenance):
            assert name.startswith("sec_semantic_")


@pytest.mark.security
@pytest.mark.decision("D5")
class TestPasswords:
    def test_a_new_password_replaces_the_old_one(self, role_database):
        app = role_database.roles.app
        old = role_database.target(app)
        role_database.passwords[app] = MARK
        role_database.apply()
        connect(role_database.target(app)).close()
        with pytest.raises(DatabaseError, match="Cannot connect"):
            connect(old)

    def test_the_server_never_sees_a_password(self, role_database):
        """Only the SCRAM verifier is sent, so no statement log can hold one."""
        statements: list[str] = []

        class Recorder(psycopg.Cursor):
            def execute(self, query, params=None, **kwargs):
                statements.append(query if isinstance(query, str) else query.as_string(self))
                return super().execute(query, params, **kwargs)

        role_database.passwords = dict.fromkeys(role_database.role_names, MARK)
        with role_database.superuser() as conn:
            conn.cursor_factory = Recorder
            apply_roles(conn, role_database.roles, role_database.passwords)
            stored = conn.execute(
                "SELECT rolpassword FROM pg_authid WHERE rolname = ANY (%s)",
                [list(role_database.role_names)],
            ).fetchall()
        assert sum("PASSWORD" in s for s in statements) == 3
        assert not any(MARK in s for s in statements)
        assert len(stored) == 3 and all(p.startswith("SCRAM-SHA-256$") for (p,) in stored)

    def test_a_failed_connection_does_not_show_it(self, role_database, caplog):
        app = role_database.roles.app
        role_database.passwords[app] = MARK  # not applied, so it is wrong
        target = role_database.target(app)
        with caplog.at_level(logging.DEBUG):
            for attempt in (lambda: connect(target), lambda: open_pool(target, timeout=1)):
                with pytest.raises(DatabaseError) as raised:
                    attempt()
                error: BaseException | None = raised.value
                while error is not None:
                    assert MARK not in f"{error!s} {error!r}"
                    error = error.__cause__ or error.__context__
        assert MARK not in caplog.text
        assert MARK not in f"{target} {target!r}"

    @pytest.mark.parametrize("case", ["unset", "missing", "a folder", "binary", "empty"])
    def test_an_unusable_file_is_refused_by_setting_name(self, tmp_path, case):
        path = tmp_path / f"{MARK}-file"
        if case == "a folder":
            path.mkdir()
        elif case == "binary":
            path.write_bytes(b"\xff\xfe" + MARK.encode())
        elif case == "empty":
            path.write_text(" \n")
        with pytest.raises(DatabaseError) as raised:
            read_password("DB_PASSWORD_FILE", None if case == "unset" else str(path))
        assert "DB_PASSWORD_FILE" in str(raised.value)
        assert MARK not in str(raised.value)
        assert raised.value.__cause__ is None

    def test_a_trailing_newline_is_not_part_of_it(self, tmp_path):
        path = tmp_path / "password"
        path.write_text(f"{MARK}\n")
        assert read_password("DB_PASSWORD_FILE", str(path)) == MARK


# ---------------------------------------------------------------------------
# The pool and the two processes that connect
# ---------------------------------------------------------------------------


@pytest.fixture
def product_settings(role_database, tmp_path, monkeypatch):
    """Point the settings and the role names at the throwaway database."""
    return _point_settings_at(role_database, tmp_path, monkeypatch)


@pytest.fixture
def bare_product_settings(roles_only, tmp_path, monkeypatch):
    """The same, at a database no migration has run on (for tests with their own files)."""
    return _point_settings_at(roles_only, tmp_path, monkeypatch)


def _point_settings_at(database, tmp_path, monkeypatch):
    settings = get_settings().database
    target = database.target(database.roles.app)
    monkeypatch.setattr(postgres, "ROLES", database.roles)
    monkeypatch.setattr(migrate, "ROLES", database.roles)
    values = {"host": target.host, "port": target.port, "name": target.database}
    for role, field in (
        (database.roles.owner, "owner_password_file"),
        (database.roles.app, "password_file"),
        (database.roles.maintenance, "maintenance_password_file"),
    ):
        path = tmp_path / field
        path.write_text(database.passwords[role])
        values[field] = str(path)
    for field, value in values.items():
        monkeypatch.setattr(settings, field, value)
    return settings


class TestPool:
    @pytest.mark.security
    def test_runs_as_the_app_role_whatever_libpq_is_told(self, product_settings, monkeypatch):
        """CI sets PGUSER and PGPASSWORD to the superuser's; they must not win."""
        monkeypatch.setenv("PGUSER", "postgres")
        monkeypatch.setenv("PGPASSWORD", "not-the-app-password")
        monkeypatch.setenv("PGDATABASE", "postgres")
        pool = open_pool(app_target("sec-test-pool"))
        try:
            with pool.connection() as conn:
                row = conn.execute(
                    "SELECT session_user, current_database(), current_setting('application_name'),"
                    " (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)"
                ).fetchone()
        finally:
            pool.close()
        assert row == (postgres.ROLES.app, product_settings.name, "sec-test-pool", False)

    @pytest.mark.security
    def test_refuses_to_run_with_the_owners_rights(self, role_database):
        with pytest.raises(DatabaseError, match="administrative or schema rights"):
            open_pool(role_database.target(role_database.roles.owner), timeout=5)

    @pytest.mark.security
    @pytest.mark.parametrize(
        "change", ["ALTER ROLE {} SUPERUSER", "GRANT CREATE ON SCHEMA public TO {}"]
    )
    def test_refuses_an_app_role_with_more_rights(self, role_database, change):
        app = role_database.roles.app
        with role_database.superuser() as conn:
            conn.execute(sql.SQL(change).format(sql.Identifier(app)))
        with pytest.raises(DatabaseError, match="administrative or schema rights"):
            open_pool(role_database.target(app), timeout=5)

    def test_an_unreachable_server_is_an_error_in_bounded_time(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            target = ConnectionTarget("127.0.0.1", port, "db", "user", "password", "sec-test")
            with pytest.raises(DatabaseError, match="within 1 s"):
                open_pool(target, timeout=1)

    def test_connections_are_shared_up_to_the_limit(self, role_database):
        pool = open_pool(role_database.target(role_database.roles.app), max_size=2)
        try:
            with pool.connection() as first, pool.connection() as second:
                assert first.info.backend_pid != second.info.backend_pid
                with pytest.raises(psycopg.OperationalError):
                    with pool.connection(timeout=0.2):
                        pass
        finally:
            pool.close()


def _unchecked_connections(source: str, *, may_connect: bool = False) -> list[str]:
    """Ways a module gets a connection without ``open_pool()``'s role check."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            module, names = node.module or "", {alias.name for alias in node.names}
            if module.split(".")[0] == "psycopg_pool":
                found.append("imports psycopg_pool")
            if module.split(".")[0] == "psycopg" and names & {
                "connect",
                "Connection",
                "AsyncConnection",
            }:
                found.append("imports a psycopg connection")
            if module.endswith("database.postgres") and "connect" in names and not may_connect:
                found.append("imports connect()")
        elif isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] == "psycopg_pool" for alias in node.names):
                found.append("imports psycopg_pool")
        elif isinstance(node, ast.Attribute) and node.attr == "connect":
            if ast.unparse(node.value).split(".")[0] in ("psycopg", "postgres"):
                found.append(ast.unparse(node))
    return found


@pytest.mark.security
class TestOnlyThePoolConnects:
    """Every connection goes through ``open_pool()``, which checks the role."""

    def test_no_other_module_opens_a_connection(self):
        src = Path(postgres.__file__).parents[1]
        checked = {}
        for path in sorted(src.rglob("*.py")):
            name = path.relative_to(src).as_posix()
            if name != "database/postgres.py":
                # The db-roles and migrate jobs each connect once (as the
                # superuser, or as the owner), then exit.
                checked[name] = _unchecked_connections(
                    path.read_text(encoding="utf-8"), may_connect=name == "database/migrate.py"
                )
        assert "database/migrate.py" in checked and "api/app.py" in checked
        assert {name: found for name, found in checked.items() if found} == {}

    @pytest.mark.parametrize(
        "source",
        [
            "import psycopg\npsycopg.connect('')",
            "import psycopg\npsycopg.Connection.connect('')",
            "import psycopg\nawait_ = psycopg.AsyncConnection.connect",
            "from psycopg import connect",
            "from psycopg import Connection",
            "from psycopg_pool import ConnectionPool",
            "import psycopg_pool",
            "from sec_semantic_search.database.postgres import connect",
            "from sec_semantic_search.database import postgres\npostgres.connect(t)",
        ],
    )
    def test_the_check_notices_each_way_around(self, source):
        assert _unchecked_connections(source)

    def test_the_check_allows_the_pool_and_error_types(self):
        assert not _unchecked_connections(
            "import psycopg\n"
            "from sec_semantic_search.database.postgres import app_target, open_pool\n"
            "try: pass\nexcept psycopg.Error: pass\n"
        )


class TestApiLifespan:
    def test_the_api_holds_a_pool_as_the_app_role(
        self, product_settings, role_database, tmp_path, monkeypatch
    ):
        from fastapi.testclient import TestClient

        from sec_semantic_search.api.app import create_app

        monkeypatch.setattr(product_settings, "chroma_path", str(tmp_path / "chroma"))
        sessions = (
            "SELECT DISTINCT usename, application_name FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
            " AND backend_type = 'client backend'"
        )
        app = create_app()
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            with role_database.superuser() as conn:
                assert conn.execute(sessions).fetchall() == [
                    (role_database.roles.app, "sec-search-api")
                ]
        assert app.state.db_pool.closed

    def test_the_api_does_not_start_without_its_password(self, product_settings, monkeypatch):
        from fastapi.testclient import TestClient

        from sec_semantic_search.api.app import create_app

        monkeypatch.setattr(product_settings, "password_file", None)
        with pytest.raises(DatabaseError, match="DB_PASSWORD_FILE is not set"):
            with TestClient(create_app()):
                pass

    @pytest.mark.decision("D54")
    def test_the_api_does_not_start_on_another_schema_version(
        self, product_settings, tmp_path, monkeypatch
    ):
        """The schema is at this release's version; a release expecting the next refuses."""
        from fastapi.testclient import TestClient

        from sec_semantic_search.api.app import create_app

        monkeypatch.setattr(product_settings, "chroma_path", str(tmp_path / "chroma"))
        monkeypatch.setattr(postgres, "expected_version", lambda: expected_version() + 1)
        with pytest.raises(DatabaseError, match="Run this release's migrate job first"):
            with TestClient(create_app()):
                pass


def _package_log(caplog):
    """Attach caplog to the package logger, which does not propagate."""
    package_logger = logging.getLogger("sec_semantic_search")
    package_logger.addHandler(caplog.handler)
    return package_logger


class TestMigrate:
    """The two jobs in ``database/migrate.py``: ``db-roles`` and ``migrate``."""

    @pytest.fixture
    def superuser_file(self, product_settings, tmp_path, monkeypatch):
        if os.environ.get("PGUSER") != postgres.SUPERUSER or not os.environ.get("PGPASSWORD"):
            unavailable("the job needs PGUSER=postgres and PGPASSWORD", os.environ)
        path = tmp_path / "superuser"
        path.write_text(os.environ["PGPASSWORD"])
        monkeypatch.setattr(product_settings, "superuser_password_file", str(path))
        return path

    def test_applies_the_roles_and_passwords(self, superuser_file, product_settings, role_database):
        app = role_database.roles.app
        Path(product_settings.password_file).write_text(MARK)
        migrate.roles_main()
        role_database.passwords[app] = MARK
        connect(role_database.target(app)).close()

    @pytest.mark.security
    def test_a_failure_exits_1_without_a_password(self, superuser_file, capfd):
        superuser_file.write_text(MARK)
        with pytest.raises(SystemExit) as raised:
            migrate.roles_main()
        assert raised.value.code == 1
        output = capfd.readouterr()
        assert MARK not in output.out + output.err

    def test_a_missing_setting_exits_1(self, product_settings):
        with pytest.raises(SystemExit) as raised:
            migrate.roles_main()
        assert raised.value.code == 1

    @pytest.mark.decision("D54")
    def test_the_role_script_waits_for_a_running_job(
        self, superuser_file, product_settings, role_database
    ):
        """Two jobs never run the role script at once: concurrent DDL on roles fails."""
        app = role_database.roles.app
        old = role_database.target(app)
        Path(product_settings.password_file).write_text(MARK)
        outcome: list[object] = []

        def second_job() -> None:
            try:
                migrate.run_roles()
                outcome.append("done")
            except Exception as exc:  # reported by the assertion below
                outcome.append(exc)

        with role_database.owner() as first_job:
            first_job.autocommit = True
            first_job.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
            thread = threading.Thread(target=second_job, daemon=True)
            thread.start()
            assert until(lambda: lock_waiters(role_database) == 1)
            connect(old).close()  # the role script has not set the new password
            assert outcome == []
            first_job.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])
        thread.join(timeout=30)
        assert outcome == ["done"]
        role_database.passwords[app] = MARK
        connect(role_database.target(app)).close()
        with pytest.raises(DatabaseError, match="Cannot connect"):
            connect(old)

    @pytest.mark.decision("D54")
    def test_applies_the_migrations_as_the_owner(
        self, bare_product_settings, roles_only, tmp_path, monkeypatch
    ):
        folder = tmp_path / "migrations"
        folder.mkdir()
        (folder / "0001_create_notes.sql").write_text(
            "CREATE TABLE notes (id integer);\nGRANT SELECT ON notes TO {app};\n"
        )
        monkeypatch.setattr(migrate, "load_migrations", lambda: load_migrations(folder))
        migrate.main()
        with roles_only.superuser() as conn:
            assert conn.execute(
                "SELECT version, pg_get_userbyid(relowner) FROM public.schema_migrations,"
                " pg_class WHERE oid = 'notes'::regclass"
            ).fetchall() == [(1, roles_only.roles.owner)]
        open_pool(roles_only.target(roles_only.roles.app), timeout=5, schema_version=1).close()

    @pytest.mark.security
    @pytest.mark.decision("D54")
    def test_migrate_needs_only_the_owners_password(
        self, product_settings, role_database, monkeypatch
    ):
        """The superuser's, the app's and maintenance's password files are never read."""
        for field in ("superuser_password_file", "password_file", "maintenance_password_file"):
            monkeypatch.setattr(product_settings, field, None)
        migrate.main()
        with pytest.raises(SystemExit) as raised:
            migrate.roles_main()
        assert raised.value.code == 1

    @pytest.mark.decision("D54")
    def test_migrate_without_the_owners_password_exits_1(self, product_settings, monkeypatch):
        monkeypatch.setattr(product_settings, "owner_password_file", None)
        with pytest.raises(SystemExit) as raised:
            migrate.main()
        assert raised.value.code == 1

    @pytest.mark.security
    @pytest.mark.decision("D54")
    def test_a_failed_migration_exits_1_without_a_password(
        self, bare_product_settings, roles_only, tmp_path, monkeypatch, capfd, caplog
    ):
        owner = roles_only.roles.owner
        roles_only.passwords[owner] = MARK
        roles_only.apply()
        Path(bare_product_settings.owner_password_file).write_text(MARK)
        folder = tmp_path / "migrations"
        folder.mkdir()
        (folder / "0001_broken.sql").write_text("CREATE TABLE notes (id integer);\nSELECT 1 / 0;\n")
        monkeypatch.setattr(migrate, "load_migrations", lambda: load_migrations(folder))
        package_logger = _package_log(caplog)
        try:
            with caplog.at_level(logging.DEBUG), pytest.raises(SystemExit) as raised:
                migrate.main()
        finally:
            package_logger.removeHandler(caplog.handler)
        assert raised.value.code == 1
        output = capfd.readouterr()
        assert "0001_broken.sql failed; nothing of it was applied" in caplog.text
        assert MARK not in output.out + output.err + caplog.text
        with roles_only.owner() as conn:
            assert conn.execute("SELECT to_regclass('notes')").fetchone() == (None,)

    @pytest.mark.security
    @pytest.mark.decision("D54", "D14")
    def test_a_failed_migration_does_not_log_the_data(
        self, bare_product_settings, roles_only, tmp_path, monkeypatch, caplog
    ):
        """The server's text can quote a value; the job logs SQLSTATE and class only."""
        folder = tmp_path / "migrations"
        folder.mkdir()
        (folder / "0001_duplicate.sql").write_text(
            "CREATE TABLE filings (ticker text UNIQUE);\n"
            f"INSERT INTO filings VALUES ('{MARK}'), ('{MARK}');\n"
        )
        monkeypatch.setattr(migrate, "load_migrations", lambda: load_migrations(folder))
        package_logger = _package_log(caplog)
        try:
            with caplog.at_level(logging.DEBUG), pytest.raises(SystemExit):
                migrate.main()
        finally:
            package_logger.removeHandler(caplog.handler)
        assert "0001_duplicate.sql failed" in caplog.text
        assert "SQLSTATE 23505 (UniqueViolation)" in caplog.text
        assert MARK not in caplog.text
