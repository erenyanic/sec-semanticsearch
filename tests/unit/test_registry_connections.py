"""
Tests for the metadata registry's connections (D69, D126).

The registry takes a connection from the process's pool for each call and
returns it when the call's transaction ends. PostgreSQL's MVCC lets a read
run while another connection's write transaction is open, so these tests
prove that a read never waits for a write in progress (as an ingest's
several hundred segment rows), that reads see every committed write and
nothing uncommitted, that ``list_filings_page`` reads its count and page
from one snapshot, and that no call leaves its connection in a transaction.

The two SQLite connections these tests used to cover retired with the
SQLite registry (AD#54, WI-1.3).
"""

import threading
from datetime import date

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from sec_semantic_search.core.exceptions import DatabaseError
from sec_semantic_search.core.types import ContentType, FilingIdentifier, Segment
from sec_semantic_search.database.metadata import MetadataRegistry
from sec_semantic_search.database.postgres import open_pool
from tests.postgres import until

pytestmark = pytest.mark.decision("D126", "D69")


def _filing(n: int, ticker: str = "AAPL") -> FilingIdentifier:
    return FilingIdentifier(
        ticker=ticker,
        form_type="10-K",
        filing_date=date(2020 + n % 5, 1 + n % 12, 1 + n % 28),
        accession_number=f"0000320193-24-{n:06d}",
    )


def _segments(filing_id: FilingIdentifier, count: int = 3) -> list[Segment]:
    return [
        Segment(
            path="Part I > Item 1",
            content_type=ContentType.TEXT,
            content=f"Segment {i} of {filing_id.accession_number}.",
            filing_id=filing_id,
            segment_index=i,
        )
        for i in range(count)
    ]


def _run_with_timeout(fn, timeout: float = 5.0):
    """Run ``fn`` in a thread; return ``(finished, result)``."""
    out: dict = {}

    def target():
        out["result"] = fn()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    return not thread.is_alive(), out.get("result")


_UNCOMMITTED_INSERT = (
    "INSERT INTO filings (ticker, form_type, filing_date, accession_number,"
    " chunk_count, ingested_at)"
    " VALUES ('MSFT', '10-Q', '2024-05-01', '0000789019-24-000001', 1, now())"
)


class TestReadsDoNotWaitForWrites:
    """A read must finish while another connection holds a write transaction open."""

    @pytest.mark.parametrize(
        "read",
        [
            lambda r: r.count(),
            lambda r: r.get_statistics().filing_count,
            lambda r: r.list_filings_page()[1],
            lambda r: len(r.list_filings()),
            lambda r: r.get_filing(_filing(0).accession_number) is not None,
            lambda r: len(r.get_parent_segments([(_filing(0).accession_number, 0)])),
            lambda r: len(r.get_existing_accessions([_filing(0).accession_number])),
            lambda r: r.get_task_history("missing") is None,
        ],
        ids=[
            "count",
            "statistics",
            "page",
            "list",
            "get_filing",
            "parent_segments",
            "existing_accessions",
            "task_history",
        ],
    )
    def test_read_completes_during_open_write_transaction(self, registry, read):
        registry.register_filing(_filing(0), chunk_count=3, segments=_segments(_filing(0)))

        # Hold a write transaction open on another pooled connection, as an
        # ingest does while it writes several hundred segment rows.
        with registry._pool.connection() as writer:
            writer.execute(_UNCOMMITTED_INSERT)
            try:
                finished, result = _run_with_timeout(lambda: read(registry))
            finally:
                writer.rollback()

        assert finished, "read blocked behind the write transaction"
        assert result not in (None, 0, False)

    def test_uncommitted_rows_are_invisible_to_reads(self, registry):
        registry.register_filing(_filing(0), chunk_count=1)
        with registry._pool.connection() as writer:
            writer.execute(_UNCOMMITTED_INSERT)
            try:
                finished, count = _run_with_timeout(registry.count)
            finally:
                writer.rollback()
        assert finished
        assert count == 1


class TestReadYourWrites:
    def test_committed_writes_are_visible_immediately(self, registry):
        fid = _filing(1)
        registry.register_filing(fid, chunk_count=3, segments=_segments(fid))

        assert registry.count() == 1
        assert registry.get_filing(fid.accession_number).chunk_count == 3
        assert registry.get_existing_accessions([fid.accession_number]) == {fid.accession_number}
        assert len(registry.get_parent_segments([(fid.accession_number, 2)])) == 1

        registry.remove_filing(fid.accession_number)
        assert registry.count() == 0
        assert registry.get_parent_segments([(fid.accession_number, 2)]) == {}

    def test_register_if_new_sees_rows_from_the_same_registry(self, registry):
        fid = _filing(2)
        assert registry.register_filing_if_new(fid, chunk_count=1) is True
        assert registry.register_filing_if_new(fid, chunk_count=1) is False
        assert registry.count() == 1


def _statement_text(conn, query) -> str:
    return query if isinstance(query, str) else query.as_string(conn)


@pytest.fixture
def one_connection(registry_database):
    """A registry on a pool of exactly one connection, so every call reuses it."""
    pool = open_pool(registry_database.target(registry_database.roles.app), max_size=1)
    try:
        yield MetadataRegistry(pool), pool
    finally:
        pool.close()
        with registry_database.superuser() as conn:
            conn.execute("TRUNCATE filings, segments, task_history RESTART IDENTITY")


class TestPageSnapshot:
    """``total`` and the page rows come from one read transaction (AD#51)."""

    def test_commit_between_count_and_page_does_not_split_them(
        self, registry, registry_database, monkeypatch
    ):
        """Another session commits a filing after the count; the page must not show it.

        Under PostgreSQL's default ``READ COMMITTED`` the page would see it
        (each statement takes a new snapshot), and ``total`` would be one short.
        """
        for n in range(3):
            registry.register_filing(_filing(n), chunk_count=1)

        app = registry_database.target(registry_database.roles.app)
        real_execute = psycopg.Connection.execute
        committed: list[bool] = []

        def execute(self, query, params=None, **kwargs):
            result = real_execute(self, query, params, **kwargs)
            text = _statement_text(self, query)
            if text.startswith("SELECT COUNT(*) FROM filings") and not committed:
                committed.append(True)
                with psycopg.connect(**app.parameters()) as other:
                    real_execute(
                        other,
                        "INSERT INTO filings (ticker, form_type, filing_date, accession_number,"
                        " chunk_count, ingested_at) VALUES ('NEW', '10-K', '2025-01-01',"
                        " '0000000000-25-999999', 1, now())",
                    )
            return result

        monkeypatch.setattr(psycopg.Connection, "execute", execute)
        records, total = registry.list_filings_page(limit=200)
        monkeypatch.undo()

        assert committed
        assert total == len(records) == 3
        assert "NEW" not in {r.ticker for r in records}
        # The concurrent commit landed and is visible to the next read.
        assert registry.list_filings_page(limit=200)[1] == 4

    def test_the_page_is_read_only_and_repeatable_read(self, registry, monkeypatch):
        real_execute = psycopg.Connection.execute
        modes: list[str] = []

        def execute(self, query, params=None, **kwargs):
            result = real_execute(self, query, params, **kwargs)
            if _statement_text(self, query).startswith("SELECT COUNT(*) FROM filings"):
                modes.append(real_execute(self, "SHOW transaction_read_only").fetchone()[0])
                modes.append(real_execute(self, "SHOW transaction_isolation").fetchone()[0])
            return result

        monkeypatch.setattr(psycopg.Connection, "execute", execute)
        registry.list_filings_page()
        monkeypatch.undo()
        assert modes == ["on", "repeatable read"]

    def test_transaction_is_closed_after_the_page(self, one_connection):
        registry, pool = one_connection
        registry.register_filing(_filing(0), chunk_count=1)
        registry.list_filings_page()
        with pool.connection() as conn:
            assert conn.info.transaction_status == TransactionStatus.IDLE
            # The next borrower is back at the defaults.
            assert conn.execute("SHOW transaction_isolation").fetchone() == ("read committed",)

    def test_transaction_is_closed_when_a_statement_fails(self, one_connection, monkeypatch):
        registry, pool = one_connection
        real_execute = psycopg.Cursor.execute

        def execute(self, query, params=None, **kwargs):
            if _statement_text(self.connection, query).startswith("SELECT * FROM filings"):
                raise psycopg.errors.QueryCanceled("canceled")
            return real_execute(self, query, params, **kwargs)

        monkeypatch.setattr(psycopg.Cursor, "execute", execute)
        with pytest.raises(DatabaseError, match="Failed to list filings"):
            registry.list_filings_page()
        monkeypatch.undo()

        with pool.connection() as conn:
            assert conn.info.transaction_status == TransactionStatus.IDLE
        assert registry.count() == 0


def test_close_closes_its_own_pool(registry_database, monkeypatch):
    """The CLI's registry opens a pool and closes it; nothing is left connected."""
    from sec_semantic_search.database import metadata

    target = registry_database.target(registry_database.roles.app)
    monkeypatch.setattr(metadata, "app_target", lambda name: target)
    registry = MetadataRegistry()
    registry.close()
    assert registry._pool.closed

    def connected() -> int:
        with registry_database.superuser() as conn:
            row = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE usename = %s", [target.user]
            ).fetchone()
        return row[0]

    # The server ends a backend shortly after its client disconnects.
    assert until(lambda: connected() == 0)
