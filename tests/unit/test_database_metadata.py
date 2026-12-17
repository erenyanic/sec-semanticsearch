"""
Unit tests for MetadataRegistry on PostgreSQL (D126, D69).

These tests complement the integration tests in test_pipeline.py by
adding direct coverage for get_filing() (found/not-found), verifying
that SQL injection via ticker/form_type parameters is blocked by the
parameterised query pattern, and checking the registry's use of the
pool: its own pool in the CLI, asynchronous commit for ingest only, no
server text in its errors, and times in UTC.

The ``registry`` fixture (``tests/conftest.py``) connects as the app role.
"""

import logging
import threading
import traceback
from datetime import UTC, date, datetime

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from sec_semantic_search.core.exceptions import DatabaseError
from sec_semantic_search.core.types import FilingIdentifier
from sec_semantic_search.database import metadata
from sec_semantic_search.database.metadata import MetadataRegistry
from sec_semantic_search.database.postgres import open_pool

pytestmark = pytest.mark.decision("D126")


@pytest.fixture
def stored_filing(registry, sample_filing_id) -> FilingIdentifier:
    """Register a filing and return its identifier."""
    registry.register_filing(sample_filing_id, chunk_count=42)
    return sample_filing_id


class TestGetFiling:
    """get_filing() returns a single FilingRecord or None."""

    def test_found(self, registry, stored_filing):
        record = registry.get_filing(stored_filing.accession_number)
        assert record is not None
        assert record.ticker == "AAPL"
        assert record.form_type == "10-K"
        assert record.chunk_count == 42

    def test_not_found(self, registry):
        assert registry.get_filing("NONEXISTENT") is None


class TestListFilingsOrdering:
    """list_filings() returns records in filing_date DESC order."""

    def test_descending_by_default(self, registry):
        fid_old = FilingIdentifier("AAPL", "10-K", date(2023, 1, 1), "ACC-OLD")
        fid_new = FilingIdentifier("AAPL", "10-K", date(2024, 6, 1), "ACC-NEW")
        registry.register_filing(fid_old, chunk_count=10)
        registry.register_filing(fid_new, chunk_count=20)

        filings = registry.list_filings()
        assert filings[0].filing_date > filings[1].filing_date

    def test_combined_filters(self, registry):
        fid1 = FilingIdentifier("AAPL", "10-K", date(2024, 1, 1), "ACC-1")
        fid2 = FilingIdentifier("AAPL", "10-Q", date(2024, 6, 1), "ACC-2")
        fid3 = FilingIdentifier("MSFT", "10-K", date(2024, 3, 1), "ACC-3")
        registry.register_filing(fid1, chunk_count=10)
        registry.register_filing(fid2, chunk_count=20)
        registry.register_filing(fid3, chunk_count=30)

        result = registry.list_filings(ticker="AAPL", form_type="10-K")
        assert len(result) == 1
        assert result[0].accession_number == "ACC-1"


class TestGetStatistics:
    """get_statistics() returns SQL-aggregated database statistics."""

    def test_empty_database(self, registry):
        stats = registry.get_statistics()
        assert stats.filing_count == 0
        assert stats.tickers == []
        assert stats.form_breakdown == {}
        assert stats.ticker_breakdown == []

    def test_single_filing(self, registry, stored_filing):
        stats = registry.get_statistics()
        assert stats.filing_count == 1
        assert stats.tickers == ["AAPL"]
        assert stats.form_breakdown == {"10-K": 1}
        assert len(stats.ticker_breakdown) == 1
        assert stats.ticker_breakdown[0].ticker == "AAPL"
        assert stats.ticker_breakdown[0].filings == 1
        assert stats.ticker_breakdown[0].chunks == 42
        assert stats.ticker_breakdown[0].forms == ["10-K"]

    def test_multiple_tickers_and_forms(self, registry):
        fid1 = FilingIdentifier("AAPL", "10-K", date(2024, 1, 1), "ACC-1")
        fid2 = FilingIdentifier("AAPL", "10-Q", date(2024, 6, 1), "ACC-2")
        fid3 = FilingIdentifier("MSFT", "10-K", date(2024, 3, 1), "ACC-3")
        registry.register_filing(fid1, chunk_count=10)
        registry.register_filing(fid2, chunk_count=20)
        registry.register_filing(fid3, chunk_count=30)

        stats = registry.get_statistics()
        assert stats.filing_count == 3
        assert stats.tickers == ["AAPL", "MSFT"]
        assert stats.form_breakdown == {"10-K": 2, "10-Q": 1}

        # Ticker breakdown — sorted by ticker.
        assert len(stats.ticker_breakdown) == 2
        aapl = stats.ticker_breakdown[0]
        assert aapl.ticker == "AAPL"
        assert aapl.filings == 2
        assert aapl.chunks == 30  # 10 + 20
        assert aapl.forms == ["10-K", "10-Q"]

        msft = stats.ticker_breakdown[1]
        assert msft.ticker == "MSFT"
        assert msft.filings == 1
        assert msft.chunks == 30
        assert msft.forms == ["10-K"]

    def test_chunk_sum_is_correct(self, registry):
        """Verify chunk counts are summed, not counted."""
        fid1 = FilingIdentifier("AAPL", "10-K", date(2024, 1, 1), "ACC-1")
        fid2 = FilingIdentifier("AAPL", "10-K", date(2023, 1, 1), "ACC-2")
        registry.register_filing(fid1, chunk_count=100)
        registry.register_filing(fid2, chunk_count=250)

        stats = registry.get_statistics()
        assert stats.ticker_breakdown[0].chunks == 350


class TestGetExistingAccessions:
    """get_existing_accessions() returns the subset that already exist."""

    def test_empty_input(self, registry):
        """Empty list should return empty set without hitting the database."""
        assert registry.get_existing_accessions([]) == set()

    def test_no_duplicates(self, registry):
        """None of the accession numbers exist — should return empty set."""
        result = registry.get_existing_accessions(["ACC-X", "ACC-Y", "ACC-Z"])
        assert result == set()

    def test_all_duplicates(self, registry, stored_filing):
        """All accession numbers exist — should return all of them."""
        result = registry.get_existing_accessions([stored_filing.accession_number])
        assert result == {stored_filing.accession_number}

    def test_some_duplicates(self, registry):
        """Mix of existing and non-existing accession numbers."""
        fid1 = FilingIdentifier("AAPL", "10-K", date(2024, 1, 1), "ACC-1")
        fid2 = FilingIdentifier("MSFT", "10-K", date(2024, 3, 1), "ACC-2")
        registry.register_filing(fid1, chunk_count=10)
        registry.register_filing(fid2, chunk_count=20)

        result = registry.get_existing_accessions(["ACC-1", "ACC-MISSING", "ACC-2", "ACC-NOPE"])
        assert result == {"ACC-1", "ACC-2"}

    @pytest.mark.security
    def test_sql_injection_safety(self, registry, stored_filing):
        """Malicious accession numbers should not break the query."""
        result = registry.get_existing_accessions(["' OR '1'='1", "'; DROP TABLE filings; --"])
        assert result == set()
        # Table should still be intact.
        assert registry.count() == 1


@pytest.mark.security
class TestSQLInjectionSafety:
    """Malicious inputs should not break queries or leak data."""

    def test_ticker_with_sql_injection(self, registry, stored_filing):
        """SQL injection in ticker param should match nothing, not error."""
        filings = registry.list_filings(ticker="' OR 1=1 --")
        assert filings == []

    def test_form_type_with_sql_injection(self, registry, stored_filing):
        filings = registry.list_filings(form_type="'; DROP TABLE filings; --")
        assert filings == []
        # Table should still exist — verify by counting.
        assert registry.count() == 1

    def test_accession_with_special_characters(self, registry, stored_filing):
        """Special characters in accession number should not break queries."""
        assert registry.get_existing_accessions(["' OR '1'='1"]) == set()
        assert registry.get_filing("' UNION SELECT * FROM filings --") is None

    def test_count_with_sql_injection(self, registry, stored_filing):
        """count() with malicious filters should return 0, not error."""
        assert registry.count(ticker="' OR 1=1 --") == 0
        assert registry.count(form_type="'; DROP TABLE filings; --") == 0
        # Verify table still intact.
        assert registry.count() == 1


class TestRegisterFilingIfNew:
    """register_filing_if_new() atomically checks and inserts."""

    def test_registers_new_filing(self, registry, sample_filing_id):
        """New filing should be registered and return True."""
        result = registry.register_filing_if_new(sample_filing_id, chunk_count=42)
        assert result is True
        assert registry.count() == 1

    def test_returns_false_for_existing(self, registry, sample_filing_id):
        """Existing filing should return False without error."""
        registry.register_filing(sample_filing_id, chunk_count=42)
        result = registry.register_filing_if_new(sample_filing_id, chunk_count=42)
        assert result is False
        # Should still be exactly 1 filing.
        assert registry.count() == 1

    def test_atomicity_under_contention(self, registry):
        """Only one thread should succeed when racing to register the same filing."""
        fid = FilingIdentifier("AAPL", "10-K", date(2024, 1, 1), "ACC-RACE")
        results: list[bool] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(10)

        def try_register() -> None:
            try:
                barrier.wait()  # Synchronise start
                registered = registry.register_filing_if_new(fid, chunk_count=10)
                results.append(registered)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=try_register) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Unexpected errors: {errors}"
        # Exactly one thread should have registered the filing.
        assert results.count(True) == 1
        assert results.count(False) == 9
        assert registry.count() == 1

    def test_different_filings_all_succeed(self, registry):
        """Distinct filings should all be registered concurrently."""
        results: list[bool] = []
        errors: list[Exception] = []

        def register(i: int) -> None:
            try:
                fid = FilingIdentifier(
                    "AAPL",
                    "10-K",
                    date(2020 + i, 1, 1),
                    f"ACC-ATOMIC-{i}",
                )
                registered = registry.register_filing_if_new(fid, chunk_count=i)
                results.append(registered)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=register, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Unexpected errors: {errors}"
        assert all(results)
        assert registry.count() == 10


class TestPersistentConnection:
    """The registry's pool: its own in the CLI, the API's shared one otherwise."""

    def test_close_prevents_further_operations(self, registry_database, monkeypatch):
        """A registry that opened its own pool closes it; later calls raise."""
        target = registry_database.target(registry_database.roles.app)
        monkeypatch.setattr(metadata, "app_target", lambda name: target)
        own = MetadataRegistry()
        assert own.count() == 0
        own.close()
        with pytest.raises(DatabaseError, match="Failed to count filings"):
            own.count()

    def test_close_leaves_a_shared_pool_open(self, registry):
        """The API's pool outlives the registry; the lifespan closes it."""
        registry.close()
        assert registry.count() == 0

    def test_its_own_pool_is_named_for_the_cli(self, registry_database, monkeypatch):
        names: list[str] = []
        target = registry_database.target(registry_database.roles.app)
        monkeypatch.setattr(metadata, "app_target", lambda name: names.append(name) or target)
        MetadataRegistry().close()
        assert names == ["sec-search-cli"]

    def test_thread_safety(self, registry, sample_filing_id):
        """Concurrent writes from multiple threads should not corrupt data."""
        errors: list[Exception] = []

        def register(i: int) -> None:
            try:
                fid = FilingIdentifier(
                    "AAPL",
                    "10-K",
                    date(2020 + i, 1, 1),
                    f"ACC-THREAD-{i}",
                )
                registry.register_filing(fid, chunk_count=i)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=register, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Thread errors: {errors}"
        assert registry.count() == 10


@pytest.mark.security
@pytest.mark.decision("D126", "D6")
class TestNoSilentPlaintext:
    """A SQLCipher key no longer encrypts anything, so the registry refuses it (until WI-1.4)."""

    @pytest.mark.parametrize("key", ["a-key", "k3y'; DROP TABLE filings; --"])
    def test_a_configured_key_is_refused_without_its_value(self, registry_database, key):
        from sec_semantic_search.config import get_settings

        database = get_settings().database
        pool = open_pool(registry_database.target(registry_database.roles.app), max_size=1)
        try:
            with pytest.MonkeyPatch.context() as patcher:
                patcher.setattr(database, "encryption_key", key)
                with pytest.raises(DatabaseError, match="DB_ENCRYPTION_KEY") as raised:
                    MetadataRegistry(pool)
        finally:
            pool.close()
        assert key not in str(raised.value)
        assert "disk encryption" in str(raised.value)


# ---------------------------------------------------------------------------
# Durability: asynchronous commit for ingest only (D69)
# ---------------------------------------------------------------------------


class _Recording(psycopg.Connection):
    """A connection that records every statement it is asked to execute."""

    statements: list[str] = []

    def execute(self, query, params=None, **kwargs):
        text = query if isinstance(query, str) else query.as_string(self)
        _Recording.statements.append(" ".join(text.split()))
        return super().execute(query, params, **kwargs)


@pytest.fixture
def one_connection(registry_database):
    """A registry on a pool of exactly one connection, so every call reuses it."""
    target = registry_database.target(registry_database.roles.app)
    pool = open_pool(target, max_size=1)
    try:
        yield MetadataRegistry(pool), pool
    finally:
        pool.close()
        with registry_database.superuser() as conn:
            conn.execute("TRUNCATE filings, segments, task_history RESTART IDENTITY")


@pytest.fixture
def recording_registry(registry_database):
    """A registry whose pool records the statements it runs."""
    target = registry_database.target(registry_database.roles.app)
    pool = ConnectionPool(
        kwargs=target.parameters(),
        connection_class=_Recording,
        min_size=1,
        max_size=2,
        open=True,
    )
    _Recording.statements = []
    try:
        yield MetadataRegistry(pool)
    finally:
        pool.close()
        with registry_database.superuser() as conn:
            conn.execute("TRUNCATE filings, segments, task_history RESTART IDENTITY")


@pytest.mark.decision("D69")
class TestDurability:
    """Ingest transactions commit asynchronously; nothing else does."""

    def test_the_ingest_transaction_commits_asynchronously(
        self, one_connection, sample_filing_id, sample_segments, monkeypatch
    ):
        registry, _ = one_connection
        seen: list[str] = []
        insert = MetadataRegistry._insert_segments

        def spy(conn, accession_number, segments):
            seen.append(conn.execute("SHOW synchronous_commit").fetchone()[0])
            insert(conn, accession_number, segments)

        monkeypatch.setattr(MetadataRegistry, "_insert_segments", staticmethod(spy))
        assert registry.register_filing_if_new(sample_filing_id, 5, segments=sample_segments)
        assert seen == ["off"]

    def test_the_setting_ends_with_the_transaction(self, one_connection, sample_filing_id):
        """``SET LOCAL``: the same pooled connection is synchronous again afterwards."""
        registry, pool = one_connection
        assert registry.register_filing_if_new(sample_filing_id, 5)
        with pool.connection() as conn:
            assert conn.execute("SHOW synchronous_commit").fetchone() == ("on",)

    def test_every_other_write_stays_synchronous(self, recording_registry, sample_filing_id):
        registry = recording_registry
        registry.register_filing_if_new(sample_filing_id, 5)
        ingest = list(_Recording.statements)
        _Recording.statements.clear()

        registry.save_task_history("t1", status="completed", tickers=[], form_types=[], results=[])
        registry.prune_task_history(max_age_days=1)
        registry.remove_filing(sample_filing_id.accession_number)
        registry.remove_filings_batch(["ACC-X"])
        registry.clear_all()

        assert "SET LOCAL synchronous_commit = off" in ingest
        assert not [s for s in _Recording.statements if "synchronous_commit" in s]


# ---------------------------------------------------------------------------
# Errors carry no server text (D14)
# ---------------------------------------------------------------------------


@pytest.mark.security
class TestErrorsRevealNoData:
    """A unique violation's detail quotes the row; it must not reach errors or logs."""

    def test_a_duplicate_names_no_stored_value(self, registry, caplog):
        stored = FilingIdentifier("ZQXW", "10-K", date(2024, 1, 1), "0000000001-24-000001")
        clash = FilingIdentifier("ZQXW", "10-K", date(2024, 1, 1), "0000000002-24-000002")
        registry.register_filing(stored, chunk_count=1)

        package_logger = logging.getLogger("sec_semantic_search")
        package_logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.DEBUG), pytest.raises(DatabaseError) as raised:
                registry.register_filing(clash, chunk_count=1)
        finally:
            package_logger.removeHandler(caplog.handler)

        error = raised.value
        printed = "".join(traceback.format_exception(error))
        assert error.details == "SQLSTATE 23505 (UniqueViolation)"
        assert "Key (" not in str(error) + printed
        assert "2024-01-01" not in str(error) + caplog.text + printed
        assert stored.accession_number not in str(error) + caplog.text + printed

    def test_any_other_failure_is_sqlstate_and_class(self, registry):
        """PostgreSQL quotes a value it cannot read; that text must not travel on."""
        bad = "0000320193-24-000777 is not a time"
        with pytest.raises(DatabaseError) as raised:
            registry.save_task_history(
                "t1", status="failed", tickers=[], form_types=[], results=[], started_at=bad
            )
        printed = "".join(traceback.format_exception(raised.value))
        assert raised.value.details == "SQLSTATE 22007 (InvalidDatetimeFormat)"
        assert "0000320193-24-000777" not in str(raised.value) + printed


# ---------------------------------------------------------------------------
# Times: timestamptz, read back in UTC (S-4.10)
# ---------------------------------------------------------------------------


@pytest.fixture
def new_york_registry(registry_database):
    """A registry whose sessions use another time zone than UTC."""
    app = registry_database.roles.app
    with registry_database.superuser() as conn:
        conn.execute(f"ALTER ROLE \"{app}\" SET TimeZone = 'America/New_York'")
    pool = open_pool(registry_database.target(app), max_size=2)
    try:
        yield MetadataRegistry(pool), pool
    finally:
        pool.close()
        with registry_database.superuser() as conn:
            conn.execute(f'ALTER ROLE "{app}" RESET TimeZone')
            conn.execute("TRUNCATE filings, segments, task_history RESTART IDENTITY")


class TestTimesAreUtc:
    def test_ingested_at_is_utc_whatever_the_session_zone(
        self, new_york_registry, sample_filing_id
    ):
        registry, pool = new_york_registry
        with pool.connection() as conn:
            assert conn.execute("SHOW TimeZone").fetchone() == ("America/New_York",)
        before = datetime.now(UTC)
        registry.register_filing_if_new(sample_filing_id, 1)
        record = registry.get_filing(sample_filing_id.accession_number)

        assert record is not None
        assert record.ingested_at.endswith("+00:00")
        ingested = datetime.fromisoformat(record.ingested_at)
        assert abs((ingested - before).total_seconds()) < 60
        assert record.filing_date == "2024-11-01"

    def test_task_times_round_trip_in_utc(self, new_york_registry):
        registry, _ = new_york_registry
        started = "2026-12-01T10:00:00+00:00"
        completed = "2026-12-01T05:30:00-05:00"
        registry.save_task_history(
            "t1",
            status="completed",
            tickers=[],
            form_types=["10-K"],
            results=[],
            started_at=started,
            completed_at=completed,
        )
        history = registry.get_task_history("t1")
        assert history is not None
        assert history["started_at"] == "2026-12-01T10:00:00+00:00"
        assert history["completed_at"] == "2026-12-01T10:30:00+00:00"
