"""
The EDGAR identity on a user's profile (D68).

SEC wants a name and an email address with every request, in the
``User-Agent`` header. Each user keeps their own on their profile, encrypted
with the column key (D61). It is read when they start an ingest; admins see
only whether it is set.

It is personal data: no log line, error message or ``repr`` holds it.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import psycopg

from sec_semantic_search.core import AccountError
from sec_semantic_search.database.postgres import AppPool, database_error
from sec_semantic_search.keys import EDGAR_EMAIL, EDGAR_NAME, ColumnKeys

type _Connection = psycopg.Connection[tuple[Any, ...]]

_MIN_NAME_LENGTH = 2
_MAX_NAME_LENGTH = 200
_MAX_EMAIL_LENGTH = 254
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


@dataclass(frozen=True)
class EdgarIdentity:
    """The name and email address SEC gets with a request."""

    name: str = field(repr=False)
    email: str = field(repr=False)

    @classmethod
    def checked(cls, name: str, email: str) -> "EdgarIdentity":
        """An identity that can be sent to SEC, or ``AccountError``.

        Only plain ASCII without control characters: an HTTP header takes
        nothing else, so an accented name would fail in the middle of an
        ingest, and a line break could add a header of its own.
        """
        name, email = name.strip(), email.strip()
        if not (_MIN_NAME_LENGTH <= len(name) <= _MAX_NAME_LENGTH and _is_plain(name)):
            raise AccountError(
                "edgar_name_refused",
                f"The name needs {_MIN_NAME_LENGTH} to {_MAX_NAME_LENGTH} characters, without "
                "accents or other special letters: a request to SEC can carry only plain ones.",
            )
        if not (
            len(email) <= _MAX_EMAIL_LENGTH and _is_plain(email) and _EMAIL_RE.fullmatch(email)
        ):
            raise AccountError("edgar_email_refused", "This is not a valid email address.")
        return cls(name, email)


def _is_plain(text: str) -> bool:
    return text.isascii() and text.isprintable()


class EdgarIdentityStore:
    """Reads and writes the identities, on the process's pool (D69)."""

    def __init__(self, pool: AppPool, keys: ColumnKeys) -> None:
        self._pool = pool
        self._keys = keys

    @contextmanager
    def _connection(self, failure: str) -> Iterator[_Connection]:
        """A connection for one transaction; errors carry no server text (D14)."""
        try:
            with self._pool.connection() as conn:
                yield conn
        except psycopg.Error as exc:
            raise database_error(failure, exc) from None

    def get(self, account_id: int) -> EdgarIdentity | None:
        """The account's identity, or ``None`` if it has none."""
        with self._connection("Failed to read the EDGAR identity") as conn:
            row = conn.execute(
                "SELECT edgar_name, edgar_email FROM users WHERE id = %s", [account_id]
            ).fetchone()
            if row is None or row[0] is None:
                return None
            return EdgarIdentity(
                self._keys.decrypt(conn, EDGAR_NAME, account_id, row[0]),
                self._keys.decrypt(conn, EDGAR_EMAIL, account_id, row[1]),
            )

    def set(self, account_id: int, identity: EdgarIdentity) -> None:
        """Store the identity in place of an earlier one.

        Refused if an admin disabled or deleted the account at this moment.
        """
        with self._connection("Failed to store the EDGAR identity") as conn:
            stored = conn.execute(
                "UPDATE users SET edgar_name = %s, edgar_email = %s"
                " WHERE id = %s AND status = 'active'",
                [
                    self._keys.encrypt(conn, EDGAR_NAME, account_id, identity.name),
                    self._keys.encrypt(conn, EDGAR_EMAIL, account_id, identity.email),
                    account_id,
                ],
            )
            if stored.rowcount == 0:
                raise AccountError(
                    "account_changed", "The account changed at the same moment. Try again."
                )

    def delete(self, account_id: int) -> None:
        """Remove the identity; nothing happens if there is none."""
        with self._connection("Failed to delete the EDGAR identity") as conn:
            conn.execute(
                "UPDATE users SET edgar_name = NULL, edgar_email = NULL WHERE id = %s",
                [account_id],
            )
