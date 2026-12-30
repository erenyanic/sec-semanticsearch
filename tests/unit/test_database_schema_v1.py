"""
The v1 schema: migration ``0001`` (D126, D53, D69).

Checks the tables, columns, types and constraints the SQLite registry had,
now in PostgreSQL, and the exact rights each role has on them: the app role
what ``MetadataRegistry`` uses and nothing more, the maintenance role and
``PUBLIC`` nothing (there are no default privileges, D69).
"""

import psycopg
import pytest

from sec_semantic_search.database.schema import expected_version, load_migrations

pytestmark = pytest.mark.decision("D126")

TABLES = ("filings", "segments", "task_history")

#: What the app role may do on each table, and no more.
APP_RIGHTS = {
    "filings": {"SELECT", "INSERT", "DELETE"},
    "segments": {"SELECT", "INSERT", "UPDATE", "DELETE"},
    "task_history": {"SELECT", "INSERT", "UPDATE", "DELETE"},
}


def _columns(conn, table: str) -> list[tuple[str, str, str]]:
    return conn.execute(
        "SELECT column_name::text, data_type::text, is_nullable::text"
        " FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s"
        " ORDER BY ordinal_position",
        [table],
    ).fetchall()


def _constraints(conn, table: str) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT contype::text, pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = %s::regclass AND contype IN ('p', 'u', 'f')",
        [f"public.{table}"],
    ).fetchall()
    return set(rows)


def _rights(conn) -> dict[tuple[str, str], set[str]]:
    """Every right granted on the v1 tables, by (grantee, table); PUBLIC is 'PUBLIC'."""
    rows = conn.execute(
        "SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,"
        " c.relname::text, a.privilege_type"
        " FROM pg_class AS c, aclexplode(c.relacl) AS a"
        " WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(%s)"
        " AND a.grantee <> c.relowner",
        [list(TABLES)],
    ).fetchall()
    rights: dict[tuple[str, str], set[str]] = {}
    for grantee, table, privilege in rows:
        rights.setdefault((grantee, table), set()).add(privilege)
    return rights


class TestTheFile:
    def test_0001_is_the_v1_schema(self):
        migrations = load_migrations()
        assert migrations[0].name == "0001_v1_schema.sql"
        assert expected_version() >= 1


class TestTables:
    def test_filings(self, role_database):
        with role_database.superuser() as conn:
            assert _columns(conn, "filings") == [
                ("id", "bigint", "NO"),
                ("ticker", "text", "NO"),
                ("form_type", "text", "NO"),
                ("filing_date", "date", "NO"),
                ("accession_number", "text", "NO"),
                ("chunk_count", "integer", "NO"),
                ("ingested_at", "timestamp with time zone", "NO"),
            ]
            assert _constraints(conn, "filings") == {
                ("p", "PRIMARY KEY (id)"),
                ("u", "UNIQUE (accession_number)"),
                ("u", "UNIQUE (ticker, form_type, filing_date)"),
            }
            identity = conn.execute(
                "SELECT is_identity, identity_generation FROM information_schema.columns"
                " WHERE table_name = 'filings' AND column_name = 'id'"
            ).fetchone()
            assert identity == ("YES", "ALWAYS")
            index = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_filings_ingested_at'"
            ).fetchone()
            assert index is not None and index[0].endswith("USING btree (ingested_at)")

    def test_segments(self, role_database):
        with role_database.superuser() as conn:
            assert _columns(conn, "segments") == [
                ("accession_number", "text", "NO"),
                ("segment_index", "integer", "NO"),
                ("path", "text", "NO"),
                ("content_type", "text", "NO"),
                ("content", "text", "NO"),
            ]
            # No foreign key: deletes remove a filing's segments explicitly (AD#10).
            assert _constraints(conn, "segments") == {
                ("p", "PRIMARY KEY (accession_number, segment_index)"),
            }

    def test_task_history(self, role_database):
        with role_database.superuser() as conn:
            assert _columns(conn, "task_history") == [
                ("task_id", "text", "NO"),
                ("status", "text", "NO"),
                ("tickers", "jsonb", "YES"),
                ("form_types", "jsonb", "NO"),
                ("results", "jsonb", "NO"),
                ("error", "text", "YES"),
                ("started_at", "timestamp with time zone", "YES"),
                ("completed_at", "timestamp with time zone", "YES"),
                ("filings_done", "integer", "NO"),
                ("filings_skipped", "integer", "NO"),
                ("filings_failed", "integer", "NO"),
                ("user_id", "bigint", "NO"),  # 0007 (D3), 0008 (D65)
            ]
            assert _constraints(conn, "task_history") == {
                ("p", "PRIMARY KEY (task_id)"),
                ("f", "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET DEFAULT"),
            }

    def test_every_table_belongs_to_the_owner(self, role_database):
        with role_database.superuser() as conn:
            owners = conn.execute(
                "SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class"
                " WHERE relnamespace = 'public'::regnamespace AND relname = ANY(%s)",
                [list(TABLES)],
            ).fetchall()
        assert owners == [(role_database.roles.owner,)]


@pytest.mark.security
@pytest.mark.decision("D69")
class TestRights:
    """Each role has exactly what it needs on the v1 tables (D69)."""

    def test_exact_rights(self, role_database):
        with role_database.superuser() as conn:
            rights = _rights(conn)
        assert rights == {
            (role_database.roles.app, table): wanted for table, wanted in APP_RIGHTS.items()
        }

    def test_the_check_notices_an_extra_right(self, role_database):
        """An extra grant (here TRUNCATE to maintenance) changes what the check reads."""
        with role_database.superuser() as conn:
            conn.execute(f'GRANT TRUNCATE ON filings TO "{role_database.roles.maintenance}"')
            rights = _rights(conn)
        assert rights[(role_database.roles.maintenance, "filings")] == {"TRUNCATE"}

    @pytest.mark.parametrize(
        "statement",
        [
            "TRUNCATE filings",
            "UPDATE filings SET chunk_count = 0",
            "ALTER TABLE filings ADD COLUMN x integer",
            "DROP TABLE segments",
            "CREATE INDEX ON task_history (status)",
        ],
    )
    def test_the_app_role_cannot(self, role_database, statement):
        target = role_database.target(role_database.roles.app)
        with psycopg.connect(**target.parameters()) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)

    def test_the_app_role_cannot_pass_its_rights_on(self, role_database):
        """PostgreSQL only warns on a GRANT without grant option; nothing is granted."""
        target = role_database.target(role_database.roles.app)
        with psycopg.connect(**target.parameters(), autocommit=True) as conn:
            conn.execute("GRANT SELECT ON filings TO PUBLIC")
        with role_database.superuser() as conn:
            assert ("PUBLIC", "filings") not in _rights(conn)

    @pytest.mark.parametrize("table", TABLES)
    def test_the_maintenance_role_cannot_read_yet(self, role_database, table):
        """No maintenance job exists before step 3; its grants come with it."""
        target = role_database.target(role_database.roles.maintenance)
        with psycopg.connect(**target.parameters()) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"SELECT 1 FROM {table}")
