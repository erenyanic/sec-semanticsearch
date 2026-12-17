"""
The metadata registry for ingested SEC filings, in PostgreSQL (D126).

This module is the relational layer beside ChromaDB: duplicate detection,
listing with filters, aggregation statistics, the filing limit, the parent
segments shown around a search hit, and the history of finished ingest
tasks. Its tables are created by the migration files
(``database/migrations/``), never here (D54).

Every query runs on the process's one pool, as the app role (D69). Ingest
transactions commit asynchronously (``SET LOCAL synchronous_commit =
off``): a crash can lose the last fraction of a second of finished
filings, which are re-ingestible. Every other write is fully synchronous.

Usage:
    from sec_semantic_search.database import MetadataRegistry

    registry = MetadataRegistry(pool)  # or MetadataRegistry() in the CLI
    registry.register_filing_if_new(filing_id, chunk_count=59, segments=segments)
    filings = registry.list_filings(ticker="AAPL")
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import (
    DatabaseError,
    FilingIdentifier,
    FilingLimitExceededError,
    Segment,
    get_logger,
)
from sec_semantic_search.database.postgres import AppPool, app_target, open_pool

logger = get_logger(__name__)

type _Connection = psycopg.Connection[tuple[Any, ...]]


def _check_segment_indices(segments: list[Segment]) -> None:
    """Reject segments that cannot be stored under their own key.

    Rows are keyed by ``(accession_number, segment_index)`` and written with
    ``ON CONFLICT ... DO UPDATE``, so a missing or repeated index would drop
    or overwrite another segment's text without an error.
    """
    indices = [s.segment_index for s in segments if s.segment_index is not None]
    missing = len(segments) - len(indices)
    repeated = len(indices) - len(set(indices))
    if missing or repeated:
        raise DatabaseError(
            "Segments need unique segment_index values",
            details="Segments are numbered by FilingParser.parse(); "
            f"got {missing} without an index and {repeated} repeated.",
        )


def _error_class(exc: psycopg.Error) -> str:
    """What an error was, without the server's text.

    A PostgreSQL error's message and detail can quote the row (a unique
    violation names the accession number), so only the SQLSTATE and the
    class reach ``DatabaseError.details``, and the registry raises ``from
    None`` so that no traceback (the API logs some) carries the original.
    PostgreSQL's own log keeps the detail.
    """
    return f"SQLSTATE {exc.sqlstate or 'unknown'} ({type(exc).__name__})"


def _iso_timestamp(value: datetime | None) -> str | None:
    """A ``timestamptz`` as an ISO string in UTC, whatever the session's time zone."""
    return value.astimezone(UTC).isoformat() if value is not None else None


# SEC accession number pattern: NNNNNNNNNN-NN-NNNNNN (with or without dashes).
_ACCESSION_RE = re.compile(r"\b\d{10}-?\d{2}-?\d{6}\b")


def _scrub_error_message(
    error: str | None,
    tickers: list[str],
) -> str | None:
    """Remove ticker symbols and accession numbers from an error message.

    Replaces known ticker symbols (case-insensitive, word-boundary match)
    with ``[TICKER]`` and SEC accession numbers with ``[ACCESSION]``.
    This prevents research-target identifiers from leaking into persisted
    task history even when the error itself is stored.

    Args:
        error: The raw error message (may be ``None``).
        tickers: Ticker symbols associated with the task.

    Returns:
        The scrubbed message, or ``None`` if *error* was ``None``.
    """
    if not error:
        return error

    scrubbed = error

    # Build a single alternation regex for all tickers and apply once,
    # instead of recompiling a separate pattern per ticker.
    valid_tickers = [t for t in tickers if t]
    if valid_tickers:
        alternatives = "|".join(re.escape(t) for t in valid_tickers)
        ticker_pattern = re.compile(
            rf"\b(?:{alternatives})\b",
            re.IGNORECASE,
        )
        scrubbed = ticker_pattern.sub("[TICKER]", scrubbed)

    # Replace accession numbers (NNNNNNNNNN-NN-NNNNNN format).
    scrubbed = _ACCESSION_RE.sub("[ACCESSION]", scrubbed)

    return scrubbed


@dataclass
class TickerStatistics:
    """
    Aggregated statistics for a single ticker.

    Produced by ``MetadataRegistry.get_statistics()`` from a SQL
    ``GROUP BY`` query. Avoids fetching full rows just to count them.

    Attributes:
        ticker: Stock ticker symbol (e.g., "AAPL").
        filings: Total number of filings for this ticker.
        chunks: Total chunks across all filings for this ticker.
        forms: Sorted list of distinct form types (e.g., ["10-K", "10-Q"]).
    """

    ticker: str
    filings: int
    chunks: int
    forms: list[str]


@dataclass
class DatabaseStatistics:
    """
    Aggregated database statistics computed entirely in SQL.

    Produced by ``MetadataRegistry.get_statistics()``. Replaces the
    pattern of fetching all filing rows and iterating in Python.

    Attributes:
        filing_count: Total number of ingested filings.
        tickers: Sorted list of unique ticker symbols.
        form_breakdown: Filing count per form type (e.g., {"10-K": 5}).
        ticker_breakdown: Per-ticker aggregated statistics.
    """

    filing_count: int
    tickers: list[str]
    form_breakdown: dict[str, int]
    ticker_breakdown: list[TickerStatistics]


@dataclass
class FilingRecord:
    """
    A single row from the filings table.

    Provides typed access to filing metadata rather than raw tuples or dicts.
    Used by the CLI ``manage list`` and ``manage status`` commands.

    Attributes:
        id: Identity primary key.
        ticker: Stock ticker symbol (e.g., "AAPL").
        form_type: SEC form type (e.g., "10-K").
        filing_date: Filing date as ISO string (YYYY-MM-DD).
        accession_number: SEC accession number (unique).
        chunk_count: Number of chunks stored in ChromaDB.
        ingested_at: ISO timestamp, in UTC, of when the filing was ingested.
    """

    id: int
    ticker: str
    form_type: str
    filing_date: str
    accession_number: str
    chunk_count: int
    ingested_at: str


_INSERT_FILING = """
    INSERT INTO filings (ticker, form_type, filing_date,
                         accession_number, chunk_count, ingested_at)
    VALUES (%s, %s, %s, %s, %s, now())
"""


class MetadataRegistry:
    """
    The PostgreSQL registry of ingested SEC filings.

    Records which filings have been ingested, their chunk counts and
    ingestion times, their parent segments, and the history of finished
    ingest tasks. Provides duplicate detection, listing, statistics and
    filing limit enforcement.

    The tables come from the migration files; the registry never creates
    or changes them. It is safe to share between threads: each call takes
    a connection from the pool for the length of one transaction.

    Example:
        >>> registry = MetadataRegistry(pool)
        >>> registry.register_filing_if_new(filing_id, chunk_count=59)
        True
        >>> print(registry.count())
        1
    """

    def __init__(
        self,
        pool: AppPool | None = None,
        *,
        application_name: str = "sec-search-cli",
    ) -> None:
        """
        Initialise the metadata registry.

        Args:
            pool: The process's pool, opened as the app role (the API opens
                it in its lifespan). If None, the registry opens one under
                ``application_name`` and closes it in ``close()``: the CLI
                does this, one registry per command.
            application_name: The name PostgreSQL shows for the pool the
                registry opens itself. Ignored when ``pool`` is given.

        Raises:
            DatabaseError: If a SQLCipher key is still configured, or if the
                registry opens its own pool and cannot (PostgreSQL
                unreachable, a privileged role, or a schema at another
                version).
        """
        database = get_settings().database
        if database.encryption_key:
            # Bridge until WI-1.4 deletes the SQLCipher settings: a key that
            # nothing uses would let an operator believe the data is
            # encrypted (D6: no silent plaintext).
            raise DatabaseError(
                "DB_ENCRYPTION_KEY or DB_ENCRYPTION_KEY_FILE is set, but the registry is "
                "in PostgreSQL and SQLCipher is gone. Encryption at rest is disk "
                "encryption (D6): unset both."
            )
        self._max_filings = database.max_filings
        self._owns_pool = pool is None
        self._pool: AppPool = pool if pool is not None else open_pool(app_target(application_name))
        logger.debug("MetadataRegistry initialised (own pool: %s)", self._owns_pool)

    def close(self) -> None:
        """Close the pool if the registry opened it; a shared pool stays open."""
        if self._owns_pool:
            self._pool.close()
            logger.debug("MetadataRegistry closed its pool")

    @contextmanager
    def _connection(self, failure: str) -> Iterator[_Connection]:
        """A pooled connection; its transaction commits when the block ends.

        A PostgreSQL error becomes ``DatabaseError(failure)`` carrying only
        the SQLSTATE and class (``_error_class``).
        """
        try:
            with self._pool.connection() as conn:
                yield conn
        except psycopg.Error as e:
            raise DatabaseError(failure, details=_error_class(e)) from None

    # ------------------------------------------------------------------
    # Pre-ingestion checks
    # ------------------------------------------------------------------

    def check_filing_limit(self) -> None:
        """
        Raise FilingLimitExceededError if the filing limit is reached.

        This should be called before ingesting a new filing to prevent
        exceeding the configured maximum.

        Raises:
            FilingLimitExceededError: If current count >= max_filings.
            DatabaseError: If the query fails.
        """
        current = self.count()
        if current >= self._max_filings:
            raise FilingLimitExceededError(current, self._max_filings)

    def get_existing_accessions(
        self,
        accession_numbers: list[str],
    ) -> set[str]:
        """
        Return the subset of accession numbers that already exist in the registry.

        One query with the list bound as an array, so a batch costs one
        round-trip.

        Args:
            accession_numbers: Accession numbers to check.

        Returns:
            Set of accession numbers that are already registered.

        Raises:
            DatabaseError: If the query fails.
        """
        if not accession_numbers:
            return set()

        query = "SELECT accession_number FROM filings WHERE accession_number = ANY(%s)"
        with self._connection("Failed to check for existing accessions") as conn:
            rows = conn.execute(query, [list(accession_numbers)]).fetchall()
        return {row[0] for row in rows}

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def register_filing(
        self,
        filing_id: FilingIdentifier,
        chunk_count: int,
        segments: list[Segment] | None = None,
    ) -> None:
        """
        Register a newly ingested filing in the metadata registry.

        When ``segments`` is provided, the filing row and all segment rows
        are inserted atomically inside the same transaction — either both
        land or neither does. This preserves the dual-store invariant
        (segments must always be resolvable for every registered filing)
        without introducing a separate failure mode.

        Args:
            filing_id: Identifier of the ingested filing.
            chunk_count: Number of chunks stored in ChromaDB.
            segments: Optional parent segments to persist for parent-context
                resolution at search time. ``None`` is accepted so the
                method stays usable in tests that do not exercise the
                segment-storage path.

        Raises:
            DatabaseError: If the insert fails (e.g., duplicate).
        """
        if segments:
            _check_segment_indices(segments)

        try:
            with self._pool.connection() as conn, conn.transaction():
                conn.execute("SET LOCAL synchronous_commit = off")
                conn.execute(_INSERT_FILING, self._filing_values(filing_id, chunk_count))
                if segments:
                    self._insert_segments(conn, filing_id.accession_number, segments)
        except psycopg.errors.UniqueViolation as e:
            raise DatabaseError(
                f"Filing already exists: {filing_id.accession_number}",
                details=_error_class(e),
            ) from None
        except psycopg.Error as e:
            raise DatabaseError(
                "Failed to register filing",
                details=_error_class(e),
            ) from None
        logger.info(
            "Registered filing: %s %s (%s) — %d chunks, %d segments",
            filing_id.ticker,
            filing_id.form_type,
            filing_id.date_str,
            chunk_count,
            len(segments) if segments else 0,
        )

    def register_filing_if_new(
        self,
        filing_id: FilingIdentifier,
        chunk_count: int,
        segments: list[Segment] | None = None,
    ) -> bool:
        """
        Atomically check for duplicate and register a filing if new.

        One ``INSERT ... ON CONFLICT DO NOTHING``: when two ingests race on
        the same filing, PostgreSQL makes the second wait for the first and
        then insert nothing, so exactly one registers it. A conflict on any
        unique constraint counts as a duplicate, as before.

        When ``segments`` is provided, the filing row and segment rows
        are inserted in the same transaction so the parent-context store
        is consistent with the filings table at all times.

        Args:
            filing_id: Identifier of the filing to register.
            chunk_count: Number of chunks stored in ChromaDB.
            segments: Optional parent segments to persist alongside the
                filing row. See ``register_filing`` for details.

        Returns:
            True if the filing was registered, False if it already existed.

        Raises:
            DatabaseError: If the query or insert fails.
        """
        # Before the transaction, so a bad segment list writes nothing.
        if segments:
            _check_segment_indices(segments)

        with (
            self._connection("Failed to register filing atomically") as conn,
            conn.transaction(),
        ):
            # Ingest only (D69); SET LOCAL ends with this transaction, so
            # the pooled connection's next borrower commits synchronously.
            conn.execute("SET LOCAL synchronous_commit = off")
            inserted = conn.execute(
                _INSERT_FILING + " ON CONFLICT DO NOTHING RETURNING id",
                self._filing_values(filing_id, chunk_count),
            ).fetchone()
            if inserted is None:
                logger.debug(
                    "Filing already registered (atomic check): %s",
                    filing_id.accession_number,
                )
                return False
            if segments:
                self._insert_segments(conn, filing_id.accession_number, segments)

        logger.info(
            "Registered filing: %s %s (%s) — %d chunks, %d segments",
            filing_id.ticker,
            filing_id.form_type,
            filing_id.date_str,
            chunk_count,
            len(segments) if segments else 0,
        )
        return True

    def remove_filing(self, accession_number: str) -> bool:
        """
        Remove a filing (and its stored segments) from the registry.

        Args:
            accession_number: SEC accession number of the filing to remove.

        Returns:
            True if a filing was removed, False if not found.

        Raises:
            DatabaseError: If the delete fails.
        """
        with self._connection("Failed to remove filing") as conn, conn.transaction():
            cursor = conn.execute(
                "DELETE FROM filings WHERE accession_number = %s", [accession_number]
            )
            removed = cursor.rowcount > 0
            # Always purge segments — even on a stale row where the
            # filing entry is gone, leaving orphans behind would
            # confuse the next ingest with the same accession.
            conn.execute("DELETE FROM segments WHERE accession_number = %s", [accession_number])
        if removed:
            logger.info("Removed filing from registry: %s", accession_number)
        else:
            logger.warning("Filing not found in registry: %s", accession_number)
        return removed

    def remove_filings_batch(self, accession_numbers: list[str]) -> int:
        """
        Remove multiple filings, and their segments, in one transaction.

        The accession numbers are bound as one array, so the batch costs
        two statements whatever its size.

        Args:
            accession_numbers: Accession numbers to delete.

        Returns:
            Total number of rows removed.

        Raises:
            DatabaseError: If the delete fails.
        """
        if not accession_numbers:
            return 0

        batch = [list(accession_numbers)]
        with self._connection("Failed to remove filings batch") as conn, conn.transaction():
            cursor = conn.execute("DELETE FROM filings WHERE accession_number = ANY(%s)", batch)
            removed = cursor.rowcount
            conn.execute("DELETE FROM segments WHERE accession_number = ANY(%s)", batch)

        if removed:
            logger.info("Batch-removed %d filing(s) from registry", removed)
        return removed

    def clear_all(self) -> int:
        """
        Delete every filing and every segment, in one transaction.

        Fetches nothing into memory.

        Returns:
            Number of filings deleted.

        Raises:
            DatabaseError: If the delete fails.
        """
        with self._connection("Failed to clear all filings") as conn, conn.transaction():
            removed = conn.execute("DELETE FROM filings").rowcount
            conn.execute("DELETE FROM segments")
        if removed:
            logger.info("Cleared all filings from registry: %d removed", removed)
        return removed

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def get_filing(self, accession_number: str) -> FilingRecord | None:
        """
        Retrieve a single filing record by accession number.

        Args:
            accession_number: SEC accession number.

        Returns:
            FilingRecord if found, None otherwise.

        Raises:
            DatabaseError: If the query fails.
        """
        rows = self._select_filings(
            "Failed to retrieve filing",
            sql.SQL("WHERE accession_number = %s"),
            [accession_number],
        )
        return rows[0] if rows else None

    def get_filings_by_accessions(
        self,
        accession_numbers: list[str],
    ) -> list[FilingRecord]:
        """
        Retrieve multiple filing records in a single query.

        Args:
            accession_numbers: Accession numbers to look up.

        Returns:
            List of FilingRecord objects for accession numbers that
            exist.  Order is not guaranteed.  Accession numbers not
            found are silently omitted.

        Raises:
            DatabaseError: If the query fails.
        """
        if not accession_numbers:
            return []
        return self._select_filings(
            "Failed to retrieve filings batch",
            sql.SQL("WHERE accession_number = ANY(%s)"),
            [list(accession_numbers)],
        )

    def list_filings(
        self,
        ticker: str | None = None,
        form_type: str | None = None,
    ) -> list[FilingRecord]:
        """
        List ingested filings with optional filters.

        Args:
            ticker: Filter by ticker symbol (case-insensitive).
            form_type: Filter by form type (case-insensitive).

        Returns:
            List of FilingRecord objects, ordered by filing_date descending.

        Raises:
            DatabaseError: If the query fails.
        """
        where, params = self._filters(ticker, form_type)
        return self._select_filings(
            "Failed to list filings",
            sql.SQL("{} ORDER BY filing_date DESC").format(where),
            params,
        )

    # Columns ``list_filings_page`` may order by. ``ORDER BY`` takes no bound
    # parameters, so the column and direction are checked against these
    # before being written into the SQL.
    SORTABLE_COLUMNS = frozenset(
        {"filing_date", "ticker", "form_type", "chunk_count", "ingested_at"}
    )

    def list_filings_page(
        self,
        ticker: str | None = None,
        form_type: str | None = None,
        *,
        sort_by: str = "filing_date",
        order: str = "desc",
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[FilingRecord], int]:
        """
        Return one sorted page of filings and the total matching the filters.

        Sorting and slicing happen in PostgreSQL; ``id`` breaks ties so
        pages never overlap or skip rows. The count and the page are read
        in one ``REPEATABLE READ`` transaction, so ``total`` always
        describes the same snapshot as the page (under PostgreSQL's
        default ``READ COMMITTED`` each statement takes its own).

        Args:
            ticker: Filter by ticker symbol (case-insensitive).
            form_type: Filter by form type (case-insensitive).
            sort_by: One of ``SORTABLE_COLUMNS``.
            order: ``"asc"`` or ``"desc"``.
            limit: Page size (≥ 1).
            offset: Rows to skip (≥ 0).

        Returns:
            ``(records, total)``.

        Raises:
            ValueError: If the sort column, order, limit or offset is invalid.
            DatabaseError: If the query fails.
        """
        if sort_by not in self.SORTABLE_COLUMNS:
            raise ValueError(f"Cannot sort filings by {sort_by!r}")
        if order not in ("asc", "desc"):
            raise ValueError(f"Sort order must be 'asc' or 'desc', not {order!r}")
        if limit < 1 or offset < 0:
            raise ValueError("limit must be ≥ 1 and offset ≥ 0")

        where, params = self._filters(ticker, form_type)
        direction = sql.SQL("ASC" if order == "asc" else "DESC")
        page_query = sql.SQL(
            "SELECT * FROM filings {where} ORDER BY {column} {direction}, id {direction}"
            " LIMIT %s OFFSET %s"
        ).format(where=where, column=sql.Identifier(sort_by), direction=direction)

        with self._connection("Failed to list filings") as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            count_row = conn.execute(
                sql.SQL("SELECT COUNT(*) FROM filings {}").format(where), params
            ).fetchone()
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(page_query, [*params, limit, offset]).fetchall()
        total = int(count_row[0]) if count_row else 0
        return [self._row_to_record(row) for row in rows], total

    def list_oldest_filings(self, limit: int) -> list[FilingRecord]:
        """
        Return the oldest filings ordered by ingestion time (ascending).

        Used by FIFO eviction in demo mode to identify which filings
        to delete when the database approaches its capacity limit.

        Args:
            limit: Maximum number of filings to return.

        Returns:
            List of FilingRecord objects, ordered by ``ingested_at`` ASC.

        Raises:
            DatabaseError: If the query fails.
        """
        return self._select_filings(
            "Failed to list oldest filings",
            sql.SQL("ORDER BY ingested_at ASC, id ASC LIMIT %s"),
            [limit],
        )

    def count(
        self,
        ticker: str | None = None,
        form_type: str | None = None,
    ) -> int:
        """
        Count ingested filings with optional filters.

        Args:
            ticker: Filter by ticker symbol.
            form_type: Filter by form type.

        Returns:
            Number of matching filings.

        Raises:
            DatabaseError: If the query fails.
        """
        where, params = self._filters(ticker, form_type)
        with self._connection("Failed to count filings") as conn:
            result = conn.execute(
                sql.SQL("SELECT COUNT(*) FROM filings {}").format(where), params
            ).fetchone()
        return int(result[0]) if result else 0

    # ------------------------------------------------------------------
    # Aggregation
    # ------------------------------------------------------------------

    def get_statistics(self) -> DatabaseStatistics:
        """
        Return aggregated database statistics computed in SQL.

        Runs a single ``GROUP BY ticker, form_type`` query and derives
        all aggregates from the result. Much more efficient than fetching
        all rows and iterating in Python.

        Returns:
            DatabaseStatistics with filing count, tickers, form breakdown,
            and per-ticker breakdown.

        Raises:
            DatabaseError: If the query fails.
        """
        query = """
            SELECT ticker, form_type, COUNT(*) AS filings,
                   SUM(chunk_count) AS chunks
            FROM filings
            GROUP BY ticker, form_type
            ORDER BY ticker, form_type
        """
        with self._connection("Failed to retrieve database statistics") as conn:
            rows = conn.execute(query).fetchall()

        # Derive all aggregates from the grouped rows.
        filing_count = 0
        form_breakdown: dict[str, int] = {}
        ticker_data: dict[str, dict[str, Any]] = {}

        for ticker, form_type, filings_value, chunks_value in rows:
            filings = int(filings_value)
            chunks = int(chunks_value)

            filing_count += filings
            form_breakdown[form_type] = form_breakdown.get(form_type, 0) + filings

            if ticker not in ticker_data:
                ticker_data[ticker] = {"filings": 0, "chunks": 0, "forms": []}
            ticker_data[ticker]["filings"] += filings
            ticker_data[ticker]["chunks"] += chunks
            ticker_data[ticker]["forms"].append(form_type)

        # ticker_data is already sorted by ticker because the SQL
        # query uses ORDER BY ticker, form_type and Python 3.7+ dicts
        # preserve insertion order.  No need to re-sort.
        ticker_breakdown = [
            TickerStatistics(
                ticker=ticker,
                filings=data["filings"],
                chunks=data["chunks"],
                forms=sorted(data["forms"]),
            )
            for ticker, data in ticker_data.items()
        ]

        return DatabaseStatistics(
            filing_count=filing_count,
            tickers=list(ticker_data.keys()),
            form_breakdown=dict(sorted(form_breakdown.items())),
            ticker_breakdown=ticker_breakdown,
        )

    def storage_summary(self) -> dict[str, int]:
        """Filing and segment counts, and the bytes the registry's tables use.

        For ``scripts/measure_store.py``: the bytes include each table's
        indexes and TOAST data (``pg_total_relation_size``).

        Raises:
            DatabaseError: If the query fails.
        """
        query = """
            SELECT (SELECT COUNT(*) FROM filings),
                   (SELECT COUNT(*) FROM segments),
                   pg_total_relation_size('filings')
                   + pg_total_relation_size('segments')
                   + pg_total_relation_size('task_history')
        """
        with self._connection("Failed to measure the registry") as conn:
            row = conn.execute(query).fetchone()
        filings, segments, size = row if row else (0, 0, 0)
        return {"filings": int(filings), "segments": int(segments), "bytes": int(size)}

    # ------------------------------------------------------------------
    # Task history (persistence for completed/failed/cancelled tasks)
    # ------------------------------------------------------------------

    def save_task_history(
        self,
        task_id: str,
        *,
        status: str,
        tickers: list[str],
        form_types: list[str],
        results: list[dict[str, Any]],
        error: str | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
        filings_done: int = 0,
        filings_skipped: int = 0,
        filings_failed: int = 0,
    ) -> None:
        """Persist a completed task's metadata to PostgreSQL.

        Called by ``TaskManager`` just before pruning the in-memory entry.
        Re-saving the same task replaces its row, so it is idempotent.

        Privacy controls applied here:

        - **Ticker stripping:** When ``TASK_HISTORY_PERSIST_TICKERS`` is
          ``false`` (the default), the ``tickers`` column stores ``null``
          instead of the actual ticker list.  This prevents research-target
          patterns from being persisted to disk.
        - **Error scrubbing:** Ticker symbols and accession numbers are
          removed from ``error`` text before storage, regardless of the
          ticker-persist setting (error messages can leak identifiers even
          when tickers are stripped).
        """
        settings = get_settings()
        persist_tickers = settings.database.task_history_persist_tickers

        # Privacy: strip tickers when not explicitly opted in.
        stored_tickers = Jsonb(tickers) if persist_tickers else None

        # Privacy: scrub error messages of ticker/accession references.
        scrubbed_error = _scrub_error_message(error, tickers) if error else None

        query = """
            INSERT INTO task_history
                (task_id, status, tickers, form_types, results, error,
                 started_at, completed_at,
                 filings_done, filings_skipped, filings_failed)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (task_id) DO UPDATE SET
                status = EXCLUDED.status,
                tickers = EXCLUDED.tickers,
                form_types = EXCLUDED.form_types,
                results = EXCLUDED.results,
                error = EXCLUDED.error,
                started_at = EXCLUDED.started_at,
                completed_at = EXCLUDED.completed_at,
                filings_done = EXCLUDED.filings_done,
                filings_skipped = EXCLUDED.filings_skipped,
                filings_failed = EXCLUDED.filings_failed
        """
        with self._connection("Failed to save task history") as conn:
            conn.execute(
                query,
                [
                    task_id,
                    status,
                    stored_tickers,
                    Jsonb(form_types),
                    Jsonb(results),
                    scrubbed_error,
                    started_at,
                    completed_at,
                    filings_done,
                    filings_skipped,
                    filings_failed,
                ],
            )
        logger.debug("Persisted task history: %s", task_id[:8])

    def get_task_history(self, task_id: str) -> dict[str, Any] | None:
        """Retrieve a persisted task by ID.

        Returns a dict matching the ``TaskStatus`` schema fields, or
        ``None`` if the task was never persisted. Times are ISO strings
        in UTC.
        """
        with (
            self._connection("Failed to retrieve task history") as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            row = cur.execute("SELECT * FROM task_history WHERE task_id = %s", [task_id]).fetchone()
        if row is None:
            return None
        return {
            "task_id": row["task_id"],
            "status": row["status"],
            "tickers": row["tickers"] or [],
            "form_types": row["form_types"],
            "results": row["results"],
            "error": row["error"],
            "started_at": _iso_timestamp(row["started_at"]),
            "completed_at": _iso_timestamp(row["completed_at"]),
            "filings_done": row["filings_done"],
            "filings_skipped": row["filings_skipped"],
            "filings_failed": row["filings_failed"],
        }

    def prune_task_history(self, max_age_days: int | None = None) -> int:
        """Remove task history entries older than *max_age_days*.

        When *max_age_days* is ``None`` (the default), the value is read
        from ``TASK_HISTORY_RETENTION_DAYS``.  When the effective value
        is ``0``, pruning is skipped entirely (keep indefinitely).

        The cutoff is computed in SQL against the database clock, on
        ``timestamptz`` values, so an entry goes once it is exactly
        *max_age_days* old (S-4.10).

        Returns the number of entries removed (``0`` when skipped).
        """
        if max_age_days is None:
            max_age_days = get_settings().database.task_history_retention_days

        if max_age_days <= 0:
            return 0  # 0 = keep indefinitely

        query = """
            DELETE FROM task_history
            WHERE completed_at IS NOT NULL
              AND completed_at < now() - make_interval(days => %s)
        """
        with self._connection("Failed to prune task history") as conn:
            removed = conn.execute(query, [max_age_days]).rowcount
        if removed:
            logger.info(
                "Pruned %d task history entries older than %d days",
                removed,
                max_age_days,
            )
        return removed

    # ------------------------------------------------------------------
    # Segments (parent-context store)
    # ------------------------------------------------------------------

    @staticmethod
    def _insert_segments(
        conn: _Connection,
        accession_number: str,
        segments: list[Segment],
    ) -> None:
        """Insert all segments for a filing, inside the caller's transaction.

        ``ON CONFLICT ... DO UPDATE`` replaces a stale segment row, so one
        left behind by an aborted ingest never blocks a fresh registration
        on the same accession.
        """
        query = """
            INSERT INTO segments
                (accession_number, segment_index, path, content_type, content)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (accession_number, segment_index) DO UPDATE SET
                path = EXCLUDED.path,
                content_type = EXCLUDED.content_type,
                content = EXCLUDED.content
        """
        rows = [
            (
                accession_number,
                seg.segment_index,
                seg.path,
                seg.content_type.value,
                seg.content,
            )
            for seg in segments
        ]
        with conn.cursor() as cur:
            cur.executemany(query, rows)

    def get_parent_segments(
        self,
        accession_segment_pairs: list[tuple[str, int]],
    ) -> dict[tuple[str, int], str]:
        """Bulk-fetch parent segment text for a set of chunk locations.

        Used by the search engine to attach the broader paragraph to each
        ChromaDB result before returning it to the caller. One query, the
        pairs bound as two arrays, replaces O(N) point lookups.

        Args:
            accession_segment_pairs: Tuples of (accession_number,
                segment_index) identifying the segments to fetch.

        Returns:
            Mapping from each requested ``(accession, segment_index)``
            pair to its segment content. Missing keys indicate a chunk
            whose parent could not be resolved (e.g. legacy data
            ingested before the segments table was populated) — callers
            should fall back to the chunk text in that case.

        Raises:
            DatabaseError: If the query fails.
        """
        if not accession_segment_pairs:
            return {}

        # Deduplicate so we never bind the same pair twice — saves work
        # when multiple top-k results share a parent segment.
        unique_pairs = list(set(accession_segment_pairs))
        accessions = [accession for accession, _ in unique_pairs]
        indices = [segment_index for _, segment_index in unique_pairs]

        query = """
            SELECT s.accession_number, s.segment_index, s.content
            FROM segments AS s
            JOIN unnest(%s::text[], %s::integer[]) AS wanted (accession_number, segment_index)
              ON s.accession_number = wanted.accession_number
             AND s.segment_index = wanted.segment_index
        """
        with self._connection("Failed to fetch parent segments") as conn:
            rows = conn.execute(query, [accessions, indices]).fetchall()
        return {(accession, segment_index): content for accession, segment_index, content in rows}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _filing_values(filing_id: FilingIdentifier, chunk_count: int) -> list[Any]:
        return [
            filing_id.ticker,
            filing_id.form_type,
            filing_id.filing_date,
            filing_id.accession_number,
            chunk_count,
        ]

    @staticmethod
    def _filters(ticker: str | None, form_type: str | None) -> tuple[sql.Composable, list[Any]]:
        """The ``WHERE`` clause for the optional ticker and form filters."""
        conditions: list[sql.Composable] = []
        params: list[Any] = []
        if ticker:
            conditions.append(sql.SQL("ticker = %s"))
            params.append(ticker.upper())
        if form_type:
            conditions.append(sql.SQL("form_type = %s"))
            params.append(form_type.upper())
        if not conditions:
            return sql.SQL(""), params
        return sql.SQL("WHERE ") + sql.SQL(" AND ").join(conditions), params

    def _select_filings(
        self, failure: str, clause: sql.Composable, params: list[Any]
    ) -> list[FilingRecord]:
        """``SELECT * FROM filings`` followed by ``clause``, as records."""
        query = sql.SQL("SELECT * FROM filings {}").format(clause)
        with self._connection(failure) as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(query, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> FilingRecord:
        """Convert a ``filings`` row to a FilingRecord dataclass."""
        filing_date: date = row["filing_date"]
        return FilingRecord(
            id=row["id"],
            ticker=row["ticker"],
            form_type=row["form_type"],
            filing_date=filing_date.isoformat(),
            accession_number=row["accession_number"],
            chunk_count=row["chunk_count"],
            ingested_at=_iso_timestamp(row["ingested_at"]) or "",
        )
