"""
Sliding-window counters in PostgreSQL (D25).

Every API process counts in the same table, so a limit holds across
processes and restarts. The table is ``UNLOGGED``: counting costs no disk
flush, and a database crash resets the counts, which is accepted (D78).

Time is divided into fixed windows. What counts against a limit is the
current window's count plus the previous one's, weighted by how much of it
the last ``seconds`` still cover. Only what was let through is counted, so
a client that keeps asking is not locked out for longer.
"""

import hashlib
import math
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

from sec_semantic_search.core import SECSemanticSearchError
from sec_semantic_search.database.postgres import WORKER_LIMITS, AppPool, database_error

type _Connection = psycopg.Connection[tuple[Any, ...]]

#: The window of the failed sign-in limits, whose buckets start with
#: ``failed_``. Every other bucket counts requests per minute.
FAILED_WINDOW_SECONDS = 15 * 60
REQUEST_WINDOW_SECONDS = 60

_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"sec-semantic-search rate counters").digest()[:8], signed=True
)

# One statement, so two requests at once cannot both take the last place:
# the second waits for the first one's row and then sees its count. The time
# is the server's, the same for every process.
_COUNT = """
    WITH clock AS (
        SELECT date_bin(make_interval(secs => %(seconds)s), now(), 'epoch') AS start
    ), seen AS (
        SELECT start,
               extract(epoch FROM now() - start)::float8 AS elapsed,
               coalesce((SELECT count FROM rate_counters
                         WHERE bucket = %(bucket)s AND subject = %(subject)s
                           AND window_start = start - make_interval(secs => %(seconds)s)), 0)
                   AS before,
               coalesce((SELECT count FROM rate_counters
                         WHERE bucket = %(bucket)s AND subject = %(subject)s
                           AND window_start = start), 0) AS current
        FROM clock
    ), weighted AS (
        SELECT before * (1 - elapsed / %(seconds)s) AS before FROM seen
    ), counted AS (
        INSERT INTO rate_counters AS counter (bucket, subject, window_start, count)
        SELECT %(bucket)s, %(subject)s, start, 1 FROM seen, weighted
        WHERE weighted.before + 1 <= %(most)s
        ON CONFLICT (bucket, subject, window_start) DO UPDATE SET count = counter.count + 1
        WHERE (SELECT before FROM weighted) + counter.count + 1 <= %(most)s
        RETURNING window_start
    )
    SELECT (SELECT window_start FROM counted), before, current, elapsed FROM seen
"""


@dataclass(frozen=True, slots=True)
class Limit:
    """At most ``most`` per ``seconds`` for each subject."""

    bucket: str
    most: int
    seconds: int = REQUEST_WINDOW_SECONDS


@dataclass(frozen=True, slots=True)
class Counted:
    """One count, so it can be given back."""

    bucket: str
    subject: str
    window_start: datetime


class LimitReachedError(SECSemanticSearchError):
    """The subject has used up its limit; nothing was counted."""

    def __init__(self, limit: Limit, retry_after: int) -> None:
        super().__init__(f"The limit {limit.bucket} is used up.")
        self.limit = limit
        #: Seconds until the next one is let through.
        self.retry_after = retry_after


def digest(text: str) -> str:
    """A username or an address as a subject (see the migration)."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def clear(conn: _Connection, bucket: str, subject: str) -> None:
    """Forget what was counted, inside the caller's transaction."""
    conn.execute("DELETE FROM rate_counters WHERE bucket = %s AND subject = %s", [bucket, subject])


def _retry_after(limit: Limit, before: int, current: int, elapsed: float) -> int:
    """Seconds until one more fits, if nothing else is counted meanwhile."""
    if before and current < limit.most:
        # Within this window, once enough of the previous one has passed.
        wait = limit.seconds * (1 - (limit.most - 1 - current) / before) - elapsed
    else:
        # In the next one. ``current`` can be a moment old, hence ``max``.
        full = max(current, limit.most)
        wait = limit.seconds - elapsed + limit.seconds * (1 - (limit.most - 1) / full)
    # Rounded first, so that 20.000000001 is not 21.
    return max(1, math.ceil(round(wait, 6)))


class RateCounters:
    """The counters, on the process's pool (D69)."""

    def __init__(self, pool: AppPool) -> None:
        self._pool = pool

    @contextmanager
    def _connection(self, failure: str) -> Iterator[_Connection]:
        try:
            with self._pool.connection() as conn:
                yield conn
        except psycopg.Error as exc:
            raise database_error(failure, exc) from None

    def count(self, *limits: tuple[Limit, str]) -> list[Counted]:
        """Count one against each ``(limit, subject)``, or against none of them.

        Raises ``LimitReachedError`` for the first one that is used up. Give
        several in the same order everywhere: each keeps its row until all
        are counted.
        """
        done = []
        with self._connection("Failed to count against a limit") as conn:
            for limit, subject in limits:
                row = conn.execute(
                    _COUNT,
                    {
                        "bucket": limit.bucket,
                        "subject": subject,
                        "most": limit.most,
                        "seconds": limit.seconds,
                    },
                ).fetchone()
                assert row is not None  # ``seen`` always has one
                window_start, before, current, elapsed = row
                if window_start is None:
                    # Leaving with an exception undoes the earlier ones.
                    raise LimitReachedError(limit, _retry_after(limit, before, current, elapsed))
                done.append(Counted(limit.bucket, subject, window_start))
        return done

    def give_back(self, counted: Sequence[Counted]) -> None:
        """Undo counts; one that was cleared or deleted meanwhile is skipped."""
        with self._connection("Failed to undo a count") as conn:
            for one in counted:
                conn.execute(
                    "UPDATE rate_counters SET count = count - 1"
                    " WHERE bucket = %s AND subject = %s AND window_start = %s AND count > 0",
                    [one.bucket, one.subject, one.window_start],
                )

    def delete_old(self) -> int:
        """Delete the windows that no longer count; 0 if another process is at it."""
        with self._connection("Failed to delete old rate counters") as conn:
            # Forged addresses can leave many rows behind.
            conn.execute(WORKER_LIMITS.set_local())
            row = conn.execute("SELECT pg_try_advisory_xact_lock(%s)", [_LOCK_KEY]).fetchone()
            if row is None or not row[0]:
                return 0
            return conn.execute(
                "DELETE FROM rate_counters WHERE window_start < now() - 2 * make_interval("
                "secs => CASE WHEN starts_with(bucket, 'failed_') THEN %s ELSE %s END)",
                [FAILED_WINDOW_SECONDS, REQUEST_WINDOW_SECONDS],
            ).rowcount
