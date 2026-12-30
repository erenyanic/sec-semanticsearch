"""
Shared pytest fixtures for SEC-SemanticSearch tests.

This module provides reusable test data and temporary resources used
across both unit and integration tests:

    - sample_filing_id: A realistic FilingIdentifier
    - sample_segments: Segments covering all three ContentType variants
    - sample_chunks: Pre-built Chunk objects with sequential indices
    - tmp_chroma_path: An isolated temporary ChromaDB directory
    - sample_html: Minimal HTML that doc2dict can parse
    - postgres_database: A throwaway PostgreSQL database per session (DSN)
    - role_database: A throwaway database with the owner, app and
      maintenance roles, per test
    - roles_only: The same, before any migration file has run
    - accounts: An AccountStore on the same database as registry
    - counters: RateCounters on the pool of accounts
    - edgar_identities: An EdgarIdentityStore on the pool of accounts
    - registry: A MetadataRegistry on that kind of database, as the app
      role; one database per session, emptied after each test (WI-1.3)
"""

import os
from collections.abc import Iterator
from datetime import date

import pytest

from sec_semantic_search.core.types import (
    DELETED_USER_ID,
    Chunk,
    ContentType,
    FilingIdentifier,
    Segment,
)
from sec_semantic_search.database.metadata import MetadataRegistry
from sec_semantic_search.database.postgres import open_pool
from sec_semantic_search.database.rate_counters import RateCounters
from sec_semantic_search.identity import AccountStore, EdgarIdentityStore
from sec_semantic_search.keys import ColumnKeys, open_key_service
from tests import postgres

# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_filing_id() -> FilingIdentifier:
    """
    A realistic, reusable filing identifier.

    Uses AAPL 10-K to match the project's existing verification data,
    but with a synthetic accession number to avoid collision with real
    ingested filings.
    """
    return FilingIdentifier(
        ticker="AAPL",
        form_type="10-K",
        filing_date=date(2024, 11, 1),
        accession_number="0000320193-24-000001",
    )


@pytest.fixture
def sample_segments(sample_filing_id: FilingIdentifier) -> list[Segment]:
    """
    A small list covering all three ContentType variants.

    Three segments are enough to exercise chunking, database storage,
    and search without being slow. Each has realistic but short content
    so token counts are predictable. Indices are assigned as
    ``FilingParser.parse()`` assigns them.
    """
    return [
        Segment(
            path="Part I > Item 1 > Business",
            content_type=ContentType.TEXT,
            content=(
                "The Company designs, manufactures and markets smartphones. "
                "The Company's products include iPhone, Mac, iPad and wearables. "
                "The Company sells its products worldwide through retail and online stores."
            ),
            filing_id=sample_filing_id,
            segment_index=0,
        ),
        Segment(
            path="Part I > Item 1A > Risk Factors",
            content_type=ContentType.TEXTSMALL,
            content="See also the risk factors described in our annual report.",
            filing_id=sample_filing_id,
            segment_index=1,
        ),
        Segment(
            path="Part II > Item 8 > Financial Statements",
            content_type=ContentType.TABLE,
            content="Revenue | 394,328 | 383,285\nNet Income | 93,736 | 96,995",
            filing_id=sample_filing_id,
            segment_index=2,
        ),
    ]


@pytest.fixture
def sample_chunks(sample_filing_id: FilingIdentifier) -> list[Chunk]:
    """
    Pre-built chunks with sequential indices.

    These mirror what TextChunker would produce from sample_segments —
    useful for database and search tests that don't need to run the
    chunker themselves.
    """
    return [
        Chunk(
            content=(
                "The Company designs, manufactures and markets smartphones. "
                "The Company's products include iPhone, Mac, iPad and wearables. "
                "The Company sells its products worldwide through retail and online stores."
            ),
            path="Part I > Item 1 > Business",
            content_type=ContentType.TEXT,
            filing_id=sample_filing_id,
            chunk_index=0,
            segment_index=0,
        ),
        Chunk(
            content="See also the risk factors described in our annual report.",
            path="Part I > Item 1A > Risk Factors",
            content_type=ContentType.TEXTSMALL,
            filing_id=sample_filing_id,
            chunk_index=1,
            segment_index=1,
        ),
        Chunk(
            content="Revenue | 394,328 | 383,285\nNet Income | 93,736 | 96,995",
            path="Part II > Item 8 > Financial Statements",
            content_type=ContentType.TABLE,
            filing_id=sample_filing_id,
            chunk_index=2,
            segment_index=2,
        ),
    ]


# ---------------------------------------------------------------------------
# Temporary database paths
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_chroma_path(tmp_path) -> str:
    """
    Isolated ChromaDB storage directory.

    ChromaDB's PersistentClient writes to this directory; pytest
    cleans it up automatically after the test session.
    """
    return str(tmp_path / "test_chroma_db")


# ---------------------------------------------------------------------------
# Sample HTML for parser tests
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_html() -> str:
    """
    Minimal HTML that doc2dict can parse into segments.

    This is intentionally small — just enough structure to produce
    a few segments with titles, text, and a table. Real SEC filings
    are megabytes; test HTML should be a few hundred bytes.
    """
    return """
    <html>
    <body>
    <div>
        <h1>Part I</h1>
        <div>
            <h2>Item 1. Business</h2>
            <p>The Company designs and sells consumer electronics.</p>
            <p>Products include smartphones, tablets, and computers.</p>
        </div>
        <div>
            <h2>Item 1A. Risk Factors</h2>
            <p>The Company faces significant competition in all markets.</p>
        </div>
    </div>
    </body>
    </html>
    """


# ---------------------------------------------------------------------------
# PostgreSQL (WI-0.5, WI-1.1; D109, D69)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def postgres_database() -> Iterator[str]:
    """
    A throwaway PostgreSQL database for this test session, as a libpq DSN.

    The password, if any, comes from ``PGPASSWORD``, never the DSN.
    Skipped without a server; in CI (``TEST_POSTGRES_REQUIRED=1``) a
    missing server fails instead. Dropped at the end of the session.
    """
    name = postgres.create_database()
    try:
        yield postgres.dsn(name, os.environ)
    finally:
        postgres.drop_database(name)


@pytest.fixture
def role_database() -> Iterator[postgres.RoleDatabase]:
    """A throwaway database as the db-roles and migrate jobs leave it, dropped with its roles.

    The role script and this release's migration files have run.
    """
    database = postgres.RoleDatabase(postgres.create_database())
    try:
        database.apply()
        database.migrate()
        yield database
    finally:
        database.drop()


@pytest.fixture
def roles_only() -> Iterator[postgres.RoleDatabase]:
    """A database where the role script ran and the migrations did not.

    The runner's tests bring their own numbered files, so they start from
    here: the shipped files (``role_database``) would already hold ``0001``.
    """
    database = postgres.RoleDatabase(postgres.create_database())
    try:
        database.apply()
        yield database
    finally:
        database.drop()


@pytest.fixture(scope="session")
def registry_database() -> Iterator[postgres.RoleDatabase]:
    """One migrated throwaway database for the registry tests of a session."""
    database = postgres.RoleDatabase(postgres.create_database())
    try:
        database.apply()
        database.migrate()
        yield database
    finally:
        database.drop()


@pytest.fixture
def registry(registry_database: postgres.RoleDatabase) -> Iterator[MetadataRegistry]:
    """A ``MetadataRegistry`` on its own pool, connected as the app role, as the API's.

    The tables are emptied after the test, so each test starts from none.
    """
    pool = open_pool(registry_database.target(registry_database.roles.app), max_size=4)
    try:
        yield MetadataRegistry(pool)
    finally:
        pool.close()
        with registry_database.superuser() as conn:
            conn.execute("TRUNCATE filings, segments, task_history RESTART IDENTITY")


@pytest.fixture
def accounts(registry_database: postgres.RoleDatabase) -> Iterator[AccountStore]:
    """An ``AccountStore`` on its own pool, as the app role; no account at the start.

    ``counters`` counts on the same pool; its table is emptied too.
    """
    pool = open_pool(registry_database.target(registry_database.roles.app), max_size=4)
    try:
        yield AccountStore(pool)
    finally:
        pool.close()
        with registry_database.superuser() as conn:
            # Not `users` itself: the placeholder for deleted accounts stays (D65).
            conn.execute(
                "TRUNCATE sessions, enrolment_links, password_credentials, api_tokens,"
                " task_history RESTART IDENTITY"
            )
            conn.execute("DELETE FROM users WHERE id <> %s", [DELETED_USER_ID])
            conn.execute("ALTER TABLE users ALTER COLUMN id RESTART")
            conn.execute("TRUNCATE rate_counters")


@pytest.fixture
def counters(accounts: AccountStore) -> RateCounters:
    """``RateCounters`` on the pool of ``accounts``; nothing counted at the start."""
    return RateCounters(accounts._pool)


@pytest.fixture
def edgar_identities(
    accounts: AccountStore, registry_database: postgres.RoleDatabase, tmp_path, monkeypatch
) -> Iterator[EdgarIdentityStore]:
    """An ``EdgarIdentityStore`` on the pool of ``accounts``, with a column key of its own."""
    postgres.point_column_key_at(tmp_path, monkeypatch)
    try:
        yield EdgarIdentityStore(
            accounts._pool, ColumnKeys.open(accounts._pool, open_key_service())
        )
    finally:
        with registry_database.superuser() as conn:
            conn.execute("TRUNCATE data_keys")
