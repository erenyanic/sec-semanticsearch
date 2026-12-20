"""
The migration runner and the app's schema-version check (D54).

The file tests need no server. The runner tests need one (``tests/postgres.py``):
skipped without it, failed in CI, run on PostgreSQL 18 and 19 (D55). Each
test gets its own database and roles, with this release's migrations applied,
and writes its own migration folder.
"""

from __future__ import annotations

import hashlib
import re
import threading
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from sec_semantic_search.core import DatabaseError
from sec_semantic_search.database import schema
from sec_semantic_search.database.postgres import open_pool
from sec_semantic_search.database.schema import (
    LOCK_KEY,
    NO_TRANSACTION_MARK,
    apply_migrations,
    check_schema_version,
    expected_version,
    load_migrations,
)
from tests.postgres import RoleDatabase, lock_waiters, until

pytestmark = pytest.mark.decision("D54")


def _write(folder: Path, files: dict[str, str]) -> Path:
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def _recorded(database: RoleDatabase) -> list[tuple[int, str, str]]:
    with database.superuser() as conn:
        return conn.execute(
            "SELECT version, name, checksum FROM public.schema_migrations ORDER BY version"
        ).fetchall()


def _tables(database: RoleDatabase) -> set[str]:
    with database.superuser() as conn:
        return {
            name
            for (name,) in conn.execute(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace"
                " AND relkind = 'r'"
            )
        }


FIRST = {
    "0001_create_notes.sql": (
        "CREATE TABLE notes (id integer PRIMARY KEY, body text NOT NULL);\n"
        "GRANT SELECT, INSERT ON notes TO {app};\n"
    ),
}
SECOND = {
    **FIRST,
    "0002_create_tags.sql": "CREATE TABLE tags (id integer PRIMARY KEY);\n",
}


# ---------------------------------------------------------------------------
# The files
# ---------------------------------------------------------------------------


class TestFiles:
    def test_loads_in_version_order_with_their_checksums(self, tmp_path):
        folder = _write(
            tmp_path / "m",
            {
                "0002_second.sql": "SELECT 2;\n",
                "0001_first.sql": "SELECT 1;\n",
                "README.md": "not a migration",
            },
        )
        migrations = load_migrations(folder)
        assert [m.name for m in migrations] == ["0001_first.sql", "0002_second.sql"]
        assert [m.version for m in migrations] == [1, 2]
        assert migrations[0].checksum == hashlib.sha256(b"SELECT 1;\n").hexdigest()
        assert all(m.in_transaction for m in migrations)
        assert expected_version(migrations) == 2

    def test_the_mark_must_be_the_first_line(self, tmp_path):
        folder = _write(
            tmp_path / "m",
            {
                "0001_marked.sql": f"{NO_TRANSACTION_MARK}\nCREATE INDEX CONCURRENTLY i ON t (a);\n",
                "0002_late_mark.sql": f"SELECT 1;\n{NO_TRANSACTION_MARK}\n",
            },
        )
        assert [m.in_transaction for m in load_migrations(folder)] == [False, True]

    @pytest.mark.parametrize(
        ("files", "message"),
        [
            ({"001_short.sql": ""}, "not named NNNN_name.sql"),
            ({"0001-dash.sql": ""}, "not named NNNN_name.sql"),
            ({"0001_Upper.sql": ""}, "not named NNNN_name.sql"),
            ({"0001_a.sql": "", "0001_b.sql": ""}, "share version 1"),
            ({"0002_late.sql": ""}, "0001 is missing"),
            ({"0001_a.sql": "", "0003_c.sql": ""}, "0002 is missing"),
            ({"0001_brace.sql": "SELECT '{1,2}';"}, "placeholder"),
            ({"0001_other.sql": "GRANT SELECT ON t TO {admin};"}, "placeholder"),
        ],
    )
    def test_a_bad_folder_is_refused_before_anything_runs(self, tmp_path, files, message):
        with pytest.raises(DatabaseError, match=message):
            load_migrations(_write(tmp_path / "m", files))

    def test_a_file_that_is_not_utf8_is_refused(self, tmp_path):
        folder = tmp_path / "m"
        folder.mkdir()
        (folder / "0001_binary.sql").write_bytes(b"SELECT '\xff';")
        with pytest.raises(DatabaseError, match="not UTF-8"):
            load_migrations(folder)

    def test_role_names_are_filled_in_quoted_and_braces_kept(self, tmp_path):
        from sec_semantic_search.database.postgres import Roles

        (migration,) = load_migrations(
            _write(tmp_path / "m", {"0001_a.sql": "GRANT SELECT ON t TO {app}; SELECT '{{1}}';"})
        )
        text = migration.statement(Roles("o", 'a"b', "m")).as_string()
        assert text == 'GRANT SELECT ON t TO "a""b"; SELECT \'{1}\';'

    def test_the_shipped_files_load(self):
        """Every release's own folder passes the checks; the app expects its last version."""
        migrations = load_migrations()
        assert expected_version() == len(migrations)
        assert schema.packaged_folder().joinpath("README.md").is_file()


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


class TestRunner:
    def test_applies_the_files_in_order_as_the_owner(self, roles_only, tmp_path):
        migrations = load_migrations(_write(tmp_path / "m", SECOND))
        assert [m.name for m in roles_only.migrate(migrations)] == [
            "0001_create_notes.sql",
            "0002_create_tags.sql",
        ]
        assert _recorded(roles_only) == [(m.version, m.name, m.checksum) for m in migrations]
        with roles_only.superuser() as conn:
            owners = conn.execute(
                "SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class"
                " WHERE relnamespace = 'public'::regnamespace"
            ).fetchall()
        assert owners == [(roles_only.roles.owner,)]

    def test_a_second_run_applies_nothing(self, roles_only, tmp_path):
        migrations = load_migrations(_write(tmp_path / "m", SECOND))
        roles_only.migrate(migrations)
        before = _recorded(roles_only)
        assert roles_only.migrate(migrations) == []
        assert _recorded(roles_only) == before

    def test_the_role_names_reach_the_grants(self, roles_only, tmp_path):
        roles_only.migrate(load_migrations(_write(tmp_path / "m", FIRST)))
        app = roles_only.target(roles_only.roles.app)
        with psycopg.connect(**app.parameters(), autocommit=True) as conn:
            conn.execute("INSERT INTO notes VALUES (1, 'kept')")
            assert conn.execute("SELECT body FROM notes").fetchall() == [("kept",)]

    def test_a_failing_file_leaves_the_schema_unchanged(self, roles_only, tmp_path):
        roles_only.migrate(load_migrations(_write(tmp_path / "m", FIRST)))
        broken = {
            **FIRST,
            "0002_broken.sql": (
                "CREATE TABLE tags (id integer);\n"
                "ALTER TABLE notes ADD COLUMN extra integer;\n"
                "SELECT 1 / 0;\n"
            ),
        }
        before = (_tables(roles_only), _recorded(roles_only))
        with pytest.raises(DatabaseError, match="0002_broken.sql failed; nothing of it"):
            roles_only.migrate(load_migrations(_write(tmp_path / "m", broken)))
        assert (_tables(roles_only), _recorded(roles_only)) == before
        with roles_only.superuser() as conn:
            columns = conn.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = 'notes'::regclass"
                " AND attnum > 0 ORDER BY attnum"
            ).fetchall()
        assert columns == [("id",), ("body",)]

    def test_a_file_and_its_record_commit_together(self, roles_only, tmp_path):
        """If the record cannot be written, the file's change goes too.

        PostgreSQL already runs several statements sent in one query as one
        implicit transaction; only the runner's own transaction holds the
        record row too. Here the file succeeds and its record then fails.
        """
        roles_only.migrate(load_migrations(_write(tmp_path / "m", FIRST)))
        steals_the_record = {
            **FIRST,
            "0002_create_tags.sql": (
                "CREATE TABLE tags (id integer);\n"
                "INSERT INTO public.schema_migrations (version, name, checksum)"
                " VALUES (2, 'taken', 'taken');\n"
            ),
        }
        with pytest.raises(DatabaseError, match="0002_create_tags.sql failed; nothing of it"):
            roles_only.migrate(load_migrations(_write(tmp_path / "m", steals_the_record)))
        assert "tags" not in _tables(roles_only)
        assert [row[0] for row in _recorded(roles_only)] == [1]

    def test_a_fixed_file_applies_on_the_next_run(self, roles_only, tmp_path):
        folder = _write(tmp_path / "m", {**FIRST, "0002_broken.sql": "SELECT 1 / 0;"})
        with pytest.raises(DatabaseError):
            roles_only.migrate(load_migrations(folder))
        _write(folder, {"0002_broken.sql": "CREATE TABLE tags (id integer);"})
        assert [m.version for m in roles_only.migrate(load_migrations(folder))] == [2]

    @pytest.mark.security
    def test_a_changed_applied_file_is_refused(self, roles_only, tmp_path):
        folder = _write(tmp_path / "m", FIRST)
        roles_only.migrate(load_migrations(folder))
        before = (_tables(roles_only), _recorded(roles_only))
        _write(
            folder,
            {
                "0001_create_notes.sql": FIRST["0001_create_notes.sql"] + "-- edited\n",
                "0002_create_tags.sql": "CREATE TABLE tags (id integer);",
            },
        )
        with pytest.raises(DatabaseError, match="0001_create_notes.sql has changed"):
            roles_only.migrate(load_migrations(folder))
        assert (_tables(roles_only), _recorded(roles_only)) == before

    def test_a_version_this_release_does_not_ship_is_refused(self, roles_only, tmp_path):
        """An older release never runs on a newer schema (forward only)."""
        roles_only.migrate(load_migrations(_write(tmp_path / "new", SECOND)))
        with pytest.raises(DatabaseError, match="0002, which this release does not ship"):
            roles_only.migrate(load_migrations(_write(tmp_path / "old", FIRST)))

    def test_a_gap_in_the_record_is_refused(self, roles_only, tmp_path):
        migrations = load_migrations(_write(tmp_path / "m", SECOND))
        roles_only.migrate(migrations)
        with roles_only.superuser() as conn:
            conn.execute("DELETE FROM public.schema_migrations WHERE version = 1")
        with pytest.raises(DatabaseError, match="gap"):
            roles_only.migrate(migrations)

    def test_a_marked_file_runs_outside_a_transaction(self, roles_only, tmp_path):
        concurrent = "CREATE INDEX CONCURRENTLY notes_body ON notes (body);\n"
        folder = _write(
            tmp_path / "m", {**FIRST, "0002_index.sql": f"{NO_TRANSACTION_MARK}\n{concurrent}"}
        )
        assert [m.version for m in roles_only.migrate(load_migrations(folder))] == [1, 2]
        with roles_only.superuser() as conn:
            valid = conn.execute(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = 'notes_body'::regclass"
            ).fetchone()
        assert valid == (True,)
        assert [row[0] for row in _recorded(roles_only)] == [1, 2]

    def test_the_same_file_unmarked_runs_in_a_transaction_and_fails(self, roles_only, tmp_path):
        folder = _write(
            tmp_path / "m",
            {**FIRST, "0002_index.sql": "CREATE INDEX CONCURRENTLY notes_body ON notes (body);"},
        )
        with pytest.raises(DatabaseError, match="0002_index.sql failed") as raised:
            roles_only.migrate(load_migrations(folder))
        # 25001: active_sql_transaction ("cannot run inside a transaction block").
        assert "SQLSTATE 25001 (ActiveSqlTransaction)" in str(raised.value)
        assert [row[0] for row in _recorded(roles_only)] == [1]

    def test_a_marked_file_with_two_statements_fails(self, roles_only, tmp_path):
        """PostgreSQL runs statements sent together as one transaction."""
        folder = _write(
            tmp_path / "m",
            {
                **FIRST,
                "0002_index.sql": (
                    f"{NO_TRANSACTION_MARK}\n"
                    "SELECT 1;\n"
                    "CREATE INDEX CONCURRENTLY notes_body ON notes (body);\n"
                ),
            },
        )
        with pytest.raises(DatabaseError, match="ran outside a transaction"):
            roles_only.migrate(load_migrations(folder))
        assert [row[0] for row in _recorded(roles_only)] == [1]

    def test_a_new_release_applies_only_its_new_files_and_keeps_the_data(
        self, roles_only, tmp_path
    ):
        """The upgrade path: data written between releases stays."""
        folder = _write(tmp_path / "m", FIRST)
        roles_only.migrate(load_migrations(folder))
        app = roles_only.target(roles_only.roles.app)
        with psycopg.connect(**app.parameters(), autocommit=True) as conn:
            conn.execute("INSERT INTO notes VALUES (1, 'before the upgrade')")
        _write(
            folder,
            {
                "0002_add_tag.sql": (
                    "ALTER TABLE notes ADD COLUMN tag text NOT NULL DEFAULT 'none';\n"
                    "GRANT UPDATE (tag) ON notes TO {app};\n"
                )
            },
        )
        assert [m.version for m in roles_only.migrate(load_migrations(folder))] == [2]
        with psycopg.connect(**app.parameters(), autocommit=True) as conn:
            conn.execute("UPDATE notes SET tag = 'upgraded' WHERE id = 1")
            rows = conn.execute("SELECT id, body, tag FROM notes").fetchall()
        assert rows == [(1, "before the upgrade", "upgraded")]


# ---------------------------------------------------------------------------
# A file that ends the runner's transaction itself
# ---------------------------------------------------------------------------


ENDS_ITS_TRANSACTION = {
    "a trailing COMMIT": "CREATE TABLE leaked (id integer);\nCOMMIT;\n",
    "COMMIT, then a failure": "CREATE TABLE leaked (id integer);\nCOMMIT;\nSELECT 1 / 0;\n",
    "COMMIT AND CHAIN": "CREATE TABLE leaked (id integer);\nCOMMIT AND CHAIN;\nSELECT 1;\n",
    "COMMIT AND CHAIN, then a failure": (
        "CREATE TABLE leaked (id integer);\nCOMMIT AND CHAIN;\nSELECT 1 / 0;\n"
    ),
    "ROLLBACK, then a change": "ROLLBACK;\nCREATE TABLE leaked (id integer);\n",
    "ROLLBACK AND CHAIN": "CREATE TABLE early (id integer);\nROLLBACK AND CHAIN;\nSELECT 1;\n",
    "ROLLBACK, a change, COMMIT, then a failure": (
        "ROLLBACK;\nCREATE TABLE leaked (id integer);\nCOMMIT;\nSELECT 1 / 0;\n"
    ),
}


class TestFileEndsItsTransaction:
    """PostgreSQL runs a COMMIT inside a file; the runner must notice it."""

    @pytest.mark.parametrize("case", sorted(ENDS_ITS_TRANSACTION))
    def test_is_refused_and_not_recorded(self, roles_only, tmp_path, case):
        folder = _write(tmp_path / "m", {**FIRST, "0002_ends.sql": ENDS_ITS_TRANSACTION[case]})
        with pytest.raises(DatabaseError, match="0002_ends.sql ended the runner's transaction"):
            roles_only.migrate(load_migrations(folder))
        assert [row[0] for row in _recorded(roles_only)] == [1]

    def test_the_next_run_stops_there_again(self, roles_only, tmp_path):
        """No record was written, so the file runs again and is refused again."""
        folder = _write(tmp_path / "m", {**FIRST, "0002_ends.sql": "SELECT 1;\nCOMMIT;\n"})
        for _ in range(2):
            with pytest.raises(DatabaseError, match="ended the runner's transaction"):
                roles_only.migrate(load_migrations(folder))
        assert [row[0] for row in _recorded(roles_only)] == [1]

    def test_savepoints_inside_a_file_are_fine(self, roles_only, tmp_path):
        folder = _write(
            tmp_path / "m",
            {
                "0001_savepoint.sql": (
                    "CREATE TABLE notes (id integer);\nSAVEPOINT s;\n"
                    "CREATE TABLE tags (id integer);\nROLLBACK TO SAVEPOINT s;\n"
                    "RELEASE SAVEPOINT s;\n"
                )
            },
        )
        assert [m.version for m in roles_only.migrate(load_migrations(folder))] == [1]
        assert {"notes", "schema_migrations"} == _tables(roles_only)


#: Comments and quoted text, which may hold any word. A nested comment leaves
#: its tail behind: at worst a false alarm, never a miss.
_QUOTED = re.compile(
    r"""
    --[^\n]*
    | /\*.*?\*/
    | \b[eE]'(?:\\.|''|[^'\\])*'
    | '(?:''|[^'])*'
    | "(?:""|[^"])*"
    | (?<![\w$])(?P<tag>\$(?:[^\W\d]\w*)?\$).*?(?P=tag)
    """,
    re.VERBOSE | re.DOTALL,
)

#: A function body in standard SQL: its BEGIN and END are not transaction control.
_ATOMIC_BODY = re.compile(r"\bBEGIN\s+ATOMIC\b.*?;\s*END\b", re.IGNORECASE | re.DOTALL)

#: Statements that start or end a transaction. ``ROLLBACK TO`` a savepoint does not.
_CONTROL = re.compile(
    r"(?:BEGIN|START\s+TRANSACTION|COMMIT|END|ABORT|PREPARE\s+TRANSACTION"
    r"|ROLLBACK(?!(?:\s+(?:WORK|TRANSACTION))?\s+TO\b))\b",
    re.IGNORECASE,
)


def _transaction_control(text: str) -> list[str]:
    """The statements in a migration file that start or end a transaction."""
    bare = _ATOMIC_BODY.sub(" ", _QUOTED.sub(" ", text))
    statements = (" ".join(part.split()) for part in bare.split(";"))
    return [statement for statement in statements if _CONTROL.match(statement)]


class TestShippedFilesKeepTheirTransaction:
    """No release ships a file with transaction control.

    The runner can only report such a file after part of it is committed,
    and misses one case. What it runs is what CI checked here, so nothing
    has to be scanned at a customer's, where a false alarm would block an
    upgrade.
    """

    def test_the_shipped_files(self):
        found = {m.name: _transaction_control(m.text) for m in load_migrations()}
        assert found and {name for name, control in found.items() if control} == set()

    @pytest.mark.parametrize(
        "text",
        [
            *ENDS_ITS_TRANSACTION.values(),
            # The one case the runner does not notice.
            "ROLLBACK AND CHAIN;\nCREATE TABLE leaked (id integer);\n"
            "COMMIT AND CHAIN;\nSELECT 1 / 0;\n",
            "BEGIN;\nSELECT 1;\n",
            "start  transaction; SELECT 1;",
            "SELECT 1;\nend",
            "SELECT 1; ABORT;",
            "SELECT 1; ROLLBACK TRANSACTION;",
            "SELECT 1; PREPARE TRANSACTION 'x';",
            "/* why */ COMMIT;",
            "SELECT 1; -- it's done\nCOMMIT; -- it's done",
            "SELECT 'a\\'; COMMIT; SELECT 'b';",
            "SELECT E'a\\''; COMMIT; SELECT E'b';",
            "DO $$ BEGIN NULL; END $$; COMMIT; DO $$ BEGIN NULL; END $$;",
            "CREATE FUNCTION f() RETURNS integer BEGIN ATOMIC SELECT 1; END; COMMIT;",
        ],
    )
    def test_the_check_notices_it(self, text):
        assert _transaction_control(text)

    @pytest.mark.parametrize(
        "text",
        [
            "SAVEPOINT s; ROLLBACK TO SAVEPOINT s; ROLLBACK WORK TO s; RELEASE s;",
            "-- COMMIT;\n/* ROLLBACK;\nEND; */ SELECT 1;",
            "SELECT 'x; COMMIT; it''s', \"a; END;\" FROM t;",
            "DO $body$ BEGIN IF true THEN NULL; END IF; END; $body$;",
            "CREATE FUNCTION f() RETURNS integer LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END $$;",
            "CREATE FUNCTION f(a integer) RETURNS integer BEGIN ATOMIC\n"
            "SELECT CASE WHEN a > 0 THEN 1 ELSE 0 END; SELECT 2;\nEND;\nSELECT 1;",
            "CREATE TABLE ends (begin_at date, commit_id text);",
        ],
    )
    def test_the_check_allows_the_rest(self, text):
        assert _transaction_control(text) == []


# ---------------------------------------------------------------------------
# The runner's role and session
# ---------------------------------------------------------------------------


class TestRunnerRole:
    @pytest.mark.security
    def test_refuses_a_superuser(self, roles_only, tmp_path):
        migrations = load_migrations(_write(tmp_path / "m", FIRST))
        with roles_only.superuser() as conn:
            with pytest.raises(DatabaseError, match="refuses a superuser"):
                apply_migrations(conn, roles_only.roles, migrations)
        assert "notes" not in _tables(roles_only)

    @pytest.mark.security
    def test_refuses_a_superuser_acting_as_the_owner(self, roles_only, tmp_path):
        """SET ROLE keeps the superuser's session, and its rights a RESET away."""
        migrations = load_migrations(_write(tmp_path / "m", FIRST))
        with roles_only.superuser() as conn:
            conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(roles_only.roles.owner)))
            with pytest.raises(DatabaseError, match="refuses a superuser"):
                apply_migrations(conn, roles_only.roles, migrations)
        assert "notes" not in _tables(roles_only)

    @pytest.mark.security
    @pytest.mark.parametrize("role", ["app", "maintenance"])
    def test_refuses_a_role_that_does_not_own_the_database(self, roles_only, tmp_path, role):
        name = getattr(roles_only.roles, role)
        migrations = load_migrations(_write(tmp_path / "m", FIRST))
        with psycopg.connect(**roles_only.target(name).parameters()) as conn:
            with pytest.raises(DatabaseError, match="does not own the database"):
                apply_migrations(conn, roles_only.roles, migrations)

    def test_unqualified_names_land_in_public(self, roles_only, tmp_path):
        """A schema named after the owner would come first in the default search path."""
        owner = sql.Identifier(roles_only.roles.owner)
        with roles_only.superuser() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(owner, owner))
        roles_only.migrate(load_migrations(_write(tmp_path / "m", FIRST)))
        with roles_only.superuser() as conn:
            schemas = conn.execute(
                "SELECT relnamespace::regnamespace::text FROM pg_class WHERE relname = 'notes'"
            ).fetchall()
        assert schemas == [("public",)]

    def test_a_renamed_applied_file_is_refused(self, roles_only, tmp_path):
        folder = _write(tmp_path / "m", FIRST)
        roles_only.migrate(load_migrations(folder))
        (folder / "0001_create_notes.sql").rename(folder / "0001_notes_renamed.sql")
        with pytest.raises(DatabaseError, match="applied as 0001_create_notes.sql"):
            roles_only.migrate(load_migrations(folder))


# ---------------------------------------------------------------------------
# No default privileges, nothing to PUBLIC
# ---------------------------------------------------------------------------


def _open_rights(database: RoleDatabase) -> list[tuple[str, str]]:
    """Default privileges, and every right a relation in ``public`` gives PUBLIC."""
    with database.superuser() as conn:
        defaults = conn.execute(
            "SELECT 'default privileges', defaclobjtype::text FROM pg_default_acl"
        ).fetchall()
        public = conn.execute(
            "SELECT relname::text, privilege_type FROM pg_class, aclexplode(relacl)"
            " WHERE relnamespace = 'public'::regnamespace AND grantee = 0"
        ).fetchall()
    return [*defaults, *public]


@pytest.mark.security
class TestNoOpenRights:
    """A table grants each role what it needs and nothing by default (D69, D54)."""

    def test_the_shipped_migrations_open_nothing(self, role_database):
        assert _open_rights(role_database) == []

    @pytest.mark.parametrize(
        "text",
        [
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {app};",
            "CREATE TABLE notes (id integer);\nGRANT SELECT ON notes TO PUBLIC;\n",
        ],
    )
    def test_the_check_notices_an_open_right(self, roles_only, tmp_path, text):
        roles_only.migrate(load_migrations(_write(tmp_path / "m", {"0001_open.sql": text})))
        assert _open_rights(roles_only) != []


# ---------------------------------------------------------------------------
# One runner at a time
# ---------------------------------------------------------------------------


class TestLock:
    def test_a_second_runner_waits_for_the_lock(self, roles_only, tmp_path):
        roles_only.migrate([])  # the record table, empty, as before any file
        migrations = load_migrations(_write(tmp_path / "m", FIRST))
        outcome: list[object] = []

        def second_runner() -> None:
            try:
                outcome.append(roles_only.migrate(migrations))
            except Exception as exc:  # reported by the assertions below
                outcome.append(exc)

        with roles_only.owner() as holder:
            holder.autocommit = True
            holder.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
            runner = threading.Thread(target=second_runner, daemon=True)
            runner.start()
            assert until(lambda: lock_waiters(roles_only) == 1)
            assert runner.is_alive()
            assert outcome == [] and _recorded(roles_only) == []
            holder.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])
        runner.join(timeout=30)
        assert not runner.is_alive()
        assert [[m.version for m in done] for done in outcome] == [[1]]  # type: ignore[union-attr]

    def test_two_runners_at_once_apply_each_file_once(self, roles_only, tmp_path):
        slow = {
            "0001_slow.sql": "SELECT pg_sleep(1);\nCREATE TABLE notes (id integer);\n",
            "0002_tags.sql": "CREATE TABLE tags (id integer);\n",
        }
        migrations = load_migrations(_write(tmp_path / "m", slow))
        outcomes: list[object] = []

        def runner() -> None:
            try:
                outcomes.append(len(roles_only.migrate(migrations)))
            except Exception as exc:  # reported by the assertion below
                outcomes.append(exc)

        threads = [threading.Thread(target=runner, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert sorted(outcomes) == [0, 2]  # type: ignore[type-var]
        assert [row[0] for row in _recorded(roles_only)] == [1, 2]

    def test_the_lock_is_released_after_a_failure(self, roles_only, tmp_path):
        folder = _write(tmp_path / "m", {"0001_broken.sql": "SELECT 1 / 0;"})
        with roles_only.owner() as conn:
            with pytest.raises(DatabaseError):
                apply_migrations(conn, roles_only.roles, load_migrations(folder))
            row = conn.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                " AND pid = pg_backend_pid()"
            ).fetchone()
        assert row == (0,)


# ---------------------------------------------------------------------------
# The runner's table
# ---------------------------------------------------------------------------


@pytest.mark.security
class TestRecordRights:
    """A role that could write the record could make the app accept any schema."""

    @pytest.mark.parametrize("role", ["app", "maintenance"])
    def test_other_roles_may_only_read_it(self, role_database, role):
        name = getattr(role_database.roles, role)
        with psycopg.connect(**role_database.target(name).parameters(), autocommit=True) as conn:
            assert conn.execute("SELECT count(*) FROM public.schema_migrations").fetchone()
            for statement in (
                "INSERT INTO public.schema_migrations (version, name, checksum)"
                " VALUES (999, 'x', 'x')",
                "UPDATE public.schema_migrations SET version = 999",
                "DELETE FROM public.schema_migrations",
                "TRUNCATE public.schema_migrations",
                "ALTER TABLE public.schema_migrations ADD COLUMN x int",
                "DROP TABLE public.schema_migrations",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction(force_rollback=True):
                        conn.execute(statement)

    def test_rights_granted_by_hand_are_taken_back(self, role_database):
        app = sql.Identifier(role_database.roles.app)
        with role_database.superuser() as conn:
            conn.execute(sql.SQL("GRANT ALL ON public.schema_migrations TO PUBLIC, {}").format(app))
        role_database.migrate()
        with role_database.superuser() as conn:
            rights = conn.execute(
                "SELECT pg_get_userbyid(grantee), privilege_type FROM pg_class,"
                " aclexplode(relacl) WHERE oid = 'public.schema_migrations'::regclass"
                " AND grantee <> relowner ORDER BY 1"
            ).fetchall()
        assert rights == [
            (role_database.roles.app, "SELECT"),
            (role_database.roles.maintenance, "SELECT"),
        ]


# ---------------------------------------------------------------------------
# The app's check
# ---------------------------------------------------------------------------


def _app_pool(database: RoleDatabase, **kwargs):
    return open_pool(database.target(database.roles.app), timeout=5, **kwargs)


class TestAppCheck:
    def test_the_expected_version_opens_the_pool(self, roles_only, tmp_path):
        roles_only.migrate(load_migrations(_write(tmp_path / "m", SECOND)))
        _app_pool(roles_only, schema_version=2).close()

    def test_by_default_the_app_expects_its_own_files(self, role_database):
        """``role_database`` holds this release's migrations, so the pool opens."""
        _app_pool(role_database).close()

    def test_a_schema_behind_the_release_is_refused(self, roles_only, tmp_path):
        roles_only.migrate(load_migrations(_write(tmp_path / "m", FIRST)))
        with pytest.raises(DatabaseError, match="at version 1; this release needs version 2"):
            _app_pool(roles_only, schema_version=2)

    def test_a_schema_ahead_of_the_release_is_refused(self, roles_only, tmp_path):
        roles_only.migrate(load_migrations(_write(tmp_path / "m", SECOND)))
        with pytest.raises(DatabaseError, match="version 2, newer than this release's version 1"):
            _app_pool(roles_only, schema_version=1)

    def test_a_database_never_migrated_is_refused(self, roles_only):
        with pytest.raises(DatabaseError, match="no schema version: run this release's migrate"):
            _app_pool(roles_only, schema_version=0)

    def test_the_check_never_migrates(self, roles_only):
        """The app's check reads; it creates nothing, even with the owner's rights."""
        with roles_only.owner() as conn:
            with pytest.raises(DatabaseError):
                check_schema_version(conn, 0)
            conn.rollback()
            assert conn.execute("SELECT to_regclass('public.schema_migrations')").fetchone() == (
                None,
            )
