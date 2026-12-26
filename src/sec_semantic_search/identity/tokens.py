"""
Scoped tokens for programs that call the API (D45).

An admin creates a token with one permission. It is shown once; the database
holds only its SHA-256. A token is no account: it has no password, no role
and no session, and opens only the routes whose row in the policy table
(``api/policy.py``) names its permission.
"""

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import psycopg
from psycopg.rows import class_row

from sec_semantic_search.core import AccountError
from sec_semantic_search.database.postgres import AppPool, database_error
from sec_semantic_search.identity.accounts import Account

type TokenStatus = Literal["active", "expired", "revoked"]
type _Connection = psycopg.Connection[tuple[Any, ...]]

#: Each permission and what it opens, as the administration page shows it.
#: The step that adds a route for programs adds its permission: metrics at
#: step 6 (D80), the check after an upgrade at step 7 (D116).
PERMISSIONS: dict[str, str] = {}

#: Tells our tokens from anything else in an ``Authorization`` header, such
#: as what a company's own proxy puts there, and lets secret scanners find
#: one that ended up in a repository.
TOKEN_PREFIX = "sec_search_"

_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,62}[A-Za-z0-9._-])?")

# The last use is written at most once a minute, not on every request.
_FIND = """
    WITH found AS (
        SELECT id, name, permission, token_hash, last_used_at FROM api_tokens
        WHERE token_hash = %s AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > now())
    ), used AS (
        UPDATE api_tokens SET last_used_at = now() FROM found
        WHERE api_tokens.id = found.id
          AND (found.last_used_at IS NULL OR found.last_used_at < now() - interval '1 minute')
    )
    SELECT id, name, permission, token_hash FROM found
"""


@dataclass(frozen=True)
class MachineToken:
    """The token a request acts as."""

    id: int
    name: str
    permission: str


@dataclass(frozen=True)
class TokenSummary:
    """A token as the administration page lists it, without the token itself."""

    id: int
    name: str
    permission: str
    status: TokenStatus
    #: The admin who created it, or ``None`` if the account is deleted.
    created_by: str | None
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None


@dataclass(frozen=True)
class NewToken:
    """A token just created, shown once."""

    id: int
    name: str
    token: str = field(repr=False)
    expires_at: datetime | None


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


class TokenStore:
    """The tokens, on the process's pool (D69)."""

    def __init__(self, pool: AppPool) -> None:
        self._pool = pool

    @contextmanager
    def _connection(self, failure: str) -> Iterator[_Connection]:
        """A connection for one transaction; errors carry no server text (D14)."""
        try:
            with self._pool.connection() as conn:
                yield conn
        except psycopg.Error as exc:
            raise database_error(failure, exc) from None

    def create(
        self, admin: Account, name: str, permission: str, expires_in_days: int | None
    ) -> NewToken:
        """Create a token; ``None`` days means that it does not expire."""
        name = name.strip()
        if not _NAME_RE.fullmatch(name):
            raise AccountError(
                "token_name_refused",
                "A name has 1 to 64 letters, digits, spaces, dots, hyphens or underscores, "
                "and starts with a letter or a digit.",
            )
        if permission not in PERMISSIONS:
            raise AccountError("unknown_permission", "There is no such permission.")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        with self._connection("Failed to create the token") as conn:
            # Locked and read again: someone demoted or disabled at this
            # moment must not leave a working token behind.
            still_admin = conn.execute(
                "SELECT FROM users WHERE id = %s AND role = 'admin' AND status = 'active'"
                " FOR SHARE",
                [admin.id],
            ).fetchone()
            if still_admin is None:
                raise AccountError("account_changed", "Your account is no longer an admin's.")
            row = conn.execute(
                "INSERT INTO api_tokens (name, permission, token_hash, created_by, expires_at)"
                " VALUES (%s, %s, %s, %s, now() + make_interval(days => %s))"
                " ON CONFLICT (name) WHERE revoked_at IS NULL DO NOTHING"
                " RETURNING id, expires_at",
                [name, permission, _digest(token), admin.id, expires_in_days],
            ).fetchone()
            if row is None:
                raise AccountError(
                    "token_name_taken",
                    "A token with this name exists already. Revoke it or choose another name.",
                )
        return NewToken(id=row[0], name=name, token=token, expires_at=row[1])

    def list_tokens(self) -> list[TokenSummary]:
        """Every token there ever was, the newest first."""
        with self._connection("Failed to list the tokens") as conn:
            with conn.cursor(row_factory=class_row(TokenSummary)) as cursor:
                return cursor.execute(
                    """
                    SELECT api_tokens.id, name, permission,
                           CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
                                WHEN expires_at <= now() THEN 'expired'
                                ELSE 'active' END AS status,
                           username AS created_by, api_tokens.created_at, last_used_at, expires_at
                    FROM api_tokens LEFT JOIN users ON users.id = created_by
                    ORDER BY api_tokens.id DESC
                    """
                ).fetchall()

    def revoke(self, token_id: int) -> None:
        """Refuse the token from now on, for good."""
        with self._connection("Failed to revoke the token") as conn:
            revoked = conn.execute(
                "UPDATE api_tokens SET revoked_at = coalesce(revoked_at, now()) WHERE id = %s",
                [token_id],
            )
            if revoked.rowcount == 0:
                raise AccountError("token_not_found", "No such token.")

    def find(self, token: str) -> MachineToken | None:
        """The token a program sent, unless it is unknown, expired or revoked."""
        digest = _digest(token)
        with self._connection("Failed to look up the token") as conn:
            row = conn.execute(_FIND, [digest]).fetchone()
        if row is None or not hmac.compare_digest(bytes(row[3]), digest):
            return None
        return MachineToken(*row[:3])
