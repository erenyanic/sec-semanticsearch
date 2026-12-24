"""
Limits on failed sign-ins, per username and per address (D4, D25).

An attempt is counted before the password is checked and given back unless
it failed. Counted only afterwards, a hundred guesses sent at once would
all be checked before the first one counts.

An unknown username is counted like a known one, so the answer does not say
which exist. A new password clears the username's count: an admin's link
gets a locked-out user back in at once.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg

from sec_semantic_search.database.rate_counters import (
    FAILED_WINDOW_SECONDS,
    Limit,
    RateCounters,
    clear,
    digest,
)

PER_USERNAME = Limit("failed_username", 10, FAILED_WINDOW_SECONDS)

#: The second guard, against one password tried on many usernames. Higher,
#: because a whole company can share one address.
PER_ADDRESS = Limit("failed_address", 100, FAILED_WINDOW_SECONDS)


def comparable_username(typed: str) -> str:
    """The form in which a typed username is looked up and counted.

    One function for both: a spelling that finds an account but is counted
    apart from it would get past the limit. PostgreSQL text cannot hold NUL,
    and UTF-8 no lone surrogate; no username has a ``?``.
    """
    return typed.strip().lower().encode("ascii", "replace").decode().replace("\0", "?")


class Attempt:
    """One password check; the caller says if the password was wrong."""

    failed = False


@contextmanager
def password_attempt(
    counters: RateCounters, username: str, address: str | None = None
) -> Iterator[Attempt]:
    """Count a password check for as long as it is not known to be right.

    Raises ``LimitReachedError`` before the check if too many failed. A
    check that ends in any other error, such as a busy server, is not a
    failed attempt.
    """
    limits = [(PER_USERNAME, digest(comparable_username(username)))]
    if address is not None:
        limits.append((PER_ADDRESS, digest(address)))
    counted = counters.count(*limits)
    attempt = Attempt()
    try:
        yield attempt
    finally:
        if not attempt.failed:
            counters.give_back(counted)


def clear_failed_attempts(conn: psycopg.Connection[tuple[Any, ...]], username: str) -> None:
    """Forget the username's failed attempts, with the new password's transaction."""
    clear(conn, PER_USERNAME.bucket, digest(comparable_username(username)))
