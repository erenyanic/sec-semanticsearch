"""
Accounts, one-time links and sessions in PostgreSQL (D1, D2, D11, D12).

Proving who someone is and opening a session are two steps:
``verify_password()`` returns the account, ``open_session()`` takes one. A
later way to sign in (single sign-on, D120) adds its own first step.

Tokens (links, sessions) are 256 random bits. The database holds only their
SHA-256, so a copy of it opens no session and uses no link.

Methods that change accounts take one advisory lock, so two of them never
interleave: two admins who demote each other at the same moment cannot
leave the installation without one.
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

from sec_semantic_search.core import DELETED_USER_ID, AccountError
from sec_semantic_search.database.postgres import AppPool, database_error
from sec_semantic_search.identity.attempts import clear_failed_attempts, comparable_username
from sec_semantic_search.identity.passwords import (
    check_password_rules,
    hash_password,
    verify_password,
)

type Role = Literal["admin", "user"]
type Status = Literal["active", "disabled"]
type _Connection = psycopg.Connection[tuple[Any, ...]]

#: How long an enrolment or reset link can be used (owner, 2026-12-22).
LINK_LIFETIME_HOURS = 72

_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"sec-semantic-search accounts").digest()[:8], signed=True
)

_USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._@-]{1,63}")

#: An admin who can sign in. One who never used their link does not count:
#: otherwise the only working admin could step down in favour of them.
_WORKING_ADMINS = """
    SELECT FROM users JOIN password_credentials ON user_id = id
    WHERE role = 'admin' AND status = 'active'
"""


@dataclass(frozen=True)
class Account:
    """Who a request acts as."""

    id: int
    username: str
    role: Role
    #: When the account last changed; ``open_session()`` compares it.
    updated_at: datetime

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass(frozen=True)
class AccountSummary:
    """An account as the administration page lists it."""

    id: int
    username: str
    role: Role
    status: Status
    #: Whether the user has set a password.
    enrolled: bool
    #: Never what it is: that is for the user alone (D68).
    edgar_identity_set: bool
    created_at: datetime
    #: Until when an unused link is valid, or ``None``.
    link_expires_at: datetime | None


@dataclass(frozen=True)
class OneTimeLink:
    """A link's token, shown once."""

    username: str
    token: str = field(repr=False)
    expires_at: datetime


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _digest(token: str) -> bytes:
    # Any text a client can send, not only ASCII, must give a digest.
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest()


def normalise_username(username: str) -> str:
    """The username as stored, or ``AccountError``."""
    name = username.strip().lower()
    if not _USERNAME_RE.fullmatch(name):
        raise AccountError(
            "username_refused",
            "A username has 2 to 64 letters, digits, dots, hyphens, underscores or @ signs, "
            "and starts with a letter or a digit.",
        )
    return name


class AccountStore:
    """Accounts, links and sessions, on the process's pool (D69)."""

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

    @contextmanager
    def _changing(self, failure: str) -> Iterator[_Connection]:
        """The same, alone among the methods that change accounts."""
        with self._connection(failure) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", [_LOCK_KEY])
            yield conn

    # ── Setup ────────────────────────────────────────────────────────

    def setup_complete(self) -> bool:
        """Whether an admin exists who can sign in."""
        with self._connection("Failed to look for an admin") as conn:
            return self._has_working_admin(conn)

    def create_first_admin(self, username: str) -> OneTimeLink:
        """Create the first admin; refused for good once one can sign in.

        Until then it can be repeated: it replaces an admin who never used
        their link, so an expired or lost link does not block the setup.
        """
        name = normalise_username(username)
        with self._changing("Failed to create the first admin") as conn:
            if self._has_working_admin(conn):
                raise AccountError(
                    "setup_complete",
                    "An admin exists already. Admins invite others in the app.",
                )
            conn.execute(
                "DELETE FROM users WHERE id <> %s AND NOT EXISTS"
                " (SELECT FROM password_credentials WHERE user_id = id)",
                [DELETED_USER_ID],
            )
            return self._new_link(conn, self._insert(conn, name, "admin"), name)

    # ── Accounts ─────────────────────────────────────────────────────

    def list_accounts(self) -> list[AccountSummary]:
        """Every account; not the placeholder for deleted ones, which is none."""
        with self._connection("Failed to list the accounts") as conn:
            with conn.cursor(row_factory=class_row(AccountSummary)) as cursor:
                return cursor.execute(
                    """
                    SELECT id, username, role, status, created_at,
                           edgar_name IS NOT NULL AS edgar_identity_set,
                           EXISTS (SELECT FROM password_credentials WHERE user_id = users.id)
                               AS enrolled,
                           (SELECT max(expires_at) FROM enrolment_links
                            WHERE user_id = users.id AND used_at IS NULL AND expires_at > now())
                               AS link_expires_at
                    FROM users WHERE id <> %s ORDER BY username
                    """,
                    [DELETED_USER_ID],
                ).fetchall()

    def invite(self, username: str, role: Role) -> OneTimeLink:
        """Create an account and the link its owner sets a password with."""
        name = normalise_username(username)
        with self._changing("Failed to create the account") as conn:
            return self._new_link(conn, self._insert(conn, name, role), name)

    def renew_link(self, user_id: int) -> OneTimeLink:
        """A new link to set the password; earlier unused ones stop working.

        The current password keeps working until the link is used.
        """
        with self._changing("Failed to create the link") as conn:
            row = conn.execute(
                "SELECT id, username, status FROM users WHERE id = %s", [user_id]
            ).fetchone()
            return self._renew(conn, row)

    def renew_link_for(self, username: str) -> OneTimeLink:
        """``renew_link()`` by username, for the command run on the server."""
        name = normalise_username(username)
        with self._changing("Failed to create the link") as conn:
            row = conn.execute(
                "SELECT id, username, status FROM users WHERE username = %s", [name]
            ).fetchone()
            return self._renew(conn, row)

    def set_role(self, user_id: int, role: Role) -> None:
        with self._changing("Failed to change the role") as conn:
            self._update(conn, "UPDATE users SET role = %s, updated_at = now()", role, user_id)

    def enable(self, user_id: int) -> None:
        with self._changing("Failed to enable the account") as conn:
            self._update(
                conn, "UPDATE users SET status = %s, updated_at = now()", "active", user_id
            )

    def disable(self, user_id: int) -> None:
        """Refuse the account from now on; its sessions and unused links go with it.

        Its EDGAR identity stays, for when it is enabled again. The caller
        cancels its ingest tasks afterwards (``TaskManager.cancel_all_of()``).
        """
        with self._changing("Failed to disable the account") as conn:
            self._update(
                conn, "UPDATE users SET status = %s, updated_at = now()", "disabled", user_id
            )
            self._end_sessions(conn, user_id)
            self._cancel_links(conn, user_id)

    def delete(self, user_id: int) -> None:
        """Remove the account for good (D65).

        Its password, links, sessions and EDGAR identity go with the row.
        What else refers to it passes to the placeholder, which the foreign
        keys see to (``ON DELETE SET DEFAULT``, migration 0008).
        """
        with self._changing("Failed to delete the account") as conn:
            deleted = conn.execute(
                "DELETE FROM users WHERE id = %s AND id <> %s", [user_id, DELETED_USER_ID]
            )
            if deleted.rowcount == 0:
                raise _not_found()
            self._keep_an_admin(conn)

    # ── Proving who you are ──────────────────────────────────────────

    def set_password(self, token: str, password: str) -> str:
        """Use a one-time link: set the password and return the username.

        Every session the account had ends, and its failed sign-ins are forgotten.
        """
        check_password_rules(password)
        digest = _digest(token)
        # Looked up first, so an invalid link does not cost a password hash.
        with self._connection("Failed to check the link") as conn:
            row = conn.execute(
                "SELECT token_hash FROM enrolment_links JOIN users ON id = user_id"
                " WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()"
                " AND status = 'active'",
                [digest],
            ).fetchone()
        if row is None or not hmac.compare_digest(bytes(row[0]), digest):
            raise _invalid_link()
        password_hash = hash_password(password)
        with self._changing("Failed to set the password") as conn:
            user = conn.execute(
                "UPDATE enrolment_links SET used_at = now()"
                " WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()"
                " RETURNING user_id",
                [digest],
            ).fetchone()
            if user is None:
                raise _invalid_link()
            name = conn.execute(
                "UPDATE users SET updated_at = now() WHERE id = %s AND status = 'active'"
                " RETURNING username",
                user,
            ).fetchone()
            if name is None:
                raise _invalid_link()
            conn.execute(
                "INSERT INTO password_credentials (user_id, password_hash) VALUES (%s, %s)"
                " ON CONFLICT (user_id) DO UPDATE"
                " SET password_hash = excluded.password_hash, updated_at = now()",
                [user[0], password_hash],
            )
            self._end_sessions(conn, user[0])
            clear_failed_attempts(conn, name[0])
        return str(name[0])

    def change_password(self, account: Account, current: str, new: str) -> str:
        """Replace the password of a signed-in user who knows the current one.

        Ends every session the account had, cancels an unused link and
        returns the token of a new session, all in one transaction: the
        browser that made the change is never left signed out.
        """
        check_password_rules(new)
        proven = self.verify_password(account.username, current)
        if proven is None or proven.id != account.id:
            raise AccountError("wrong_password", "The current password is wrong.")
        password_hash = hash_password(new)
        with self._changing("Failed to change the password") as conn:
            unchanged = conn.execute(
                "UPDATE users SET updated_at = now()"
                " WHERE id = %s AND status = 'active' AND updated_at = %s RETURNING id",
                [proven.id, proven.updated_at],
            ).fetchone()
            if unchanged is None:
                raise AccountError(
                    "account_changed", "The account changed at the same moment. Try again."
                )
            conn.execute(
                "UPDATE password_credentials SET password_hash = %s, updated_at = now()"
                " WHERE user_id = %s",
                [password_hash, proven.id],
            )
            self._cancel_links(conn, proven.id)
            self._end_sessions(conn, proven.id)
            clear_failed_attempts(conn, proven.username)
            return self._new_session(conn, proven.id)

    def verify_password(self, username: str, password: str) -> Account | None:
        """The active account these belong to, or ``None`` without a reason."""
        with self._connection("Failed to look up the account") as conn:
            row = conn.execute(
                "SELECT id, username, role, users.updated_at, password_hash FROM users"
                " LEFT JOIN password_credentials ON user_id = id"
                " WHERE username = %s AND status = 'active'",
                [comparable_username(username)],
            ).fetchone()
        # Outside the connection: hashing takes about 0.1 s.
        if not verify_password(password, row[4] if row else None) or row is None:
            return None
        return Account(*row[:4])

    def account_id(self, username: str) -> int | None:
        """The account a typed username means, for the log.

        The username itself is never logged: people type passwords there.
        """
        with self._connection("Failed to look up the account") as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE username = %s", [comparable_username(username)]
            ).fetchone()
        return None if row is None else int(row[0])

    # ── Sessions ─────────────────────────────────────────────────────

    def open_session(self, account: Account) -> str | None:
        """Open a session and return its token.

        ``None`` if the account changed since it was proven: a session
        opened while an admin disables the account, or with a password that
        a reset replaces at that moment, must not survive the change.
        """
        with self._connection("Failed to open the session") as conn:
            unchanged = conn.execute(
                "SELECT FROM users WHERE id = %s AND status = 'active' AND updated_at = %s"
                " FOR SHARE",
                [account.id, account.updated_at],
            ).fetchone()
            if unchanged is None:
                return None
            return self._new_session(conn, account.id)

    @contextmanager
    def while_active(self, account: Account) -> Iterator[None]:
        """Do something that a disable or delete at this moment must not miss.

        The account was active when the request began; it is read again and
        locked until the block ends. Whoever disables it waits that long and
        then finds what the block did. Keep the block short.
        """
        with self._connection("Failed to check the account") as conn:
            active = conn.execute(
                "SELECT FROM users WHERE id = %s AND status = 'active' FOR SHARE", [account.id]
            ).fetchone()
            if active is None:
                raise AccountError("account_changed", "The account was disabled or deleted.")
            yield

    def session_account(self, token: str) -> Account | None:
        """The account a session belongs to, with its role as it is now."""
        digest = _digest(token)
        with self._connection("Failed to look up the session") as conn:
            row = conn.execute(
                "SELECT id, username, role, updated_at, token_hash"
                " FROM sessions JOIN users ON id = user_id"
                " WHERE token_hash = %s AND status = 'active'",
                [digest],
            ).fetchone()
        if row is None or not hmac.compare_digest(bytes(row[4]), digest):
            return None
        return Account(*row[:4])

    def close_session(self, token: str) -> None:
        with self._connection("Failed to close the session") as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = %s", [_digest(token)])

    def close_all_sessions(self, account: Account) -> None:
        """Sign the account out in every browser. Other accounts keep theirs."""
        with self._connection("Failed to close the sessions") as conn:
            self._end_sessions(conn, account.id)

    # ── Inside a transaction ─────────────────────────────────────────

    @staticmethod
    def _has_working_admin(conn: _Connection) -> bool:
        return conn.execute(_WORKING_ADMINS + " LIMIT 1").fetchone() is not None

    def _keep_an_admin(self, conn: _Connection) -> None:
        """Undo the transaction if it leaves no admin who can sign in."""
        if not self._has_working_admin(conn):
            raise AccountError(
                "last_admin",
                "This is the last admin who can sign in, so the change is refused.",
            )

    def _update(
        self,
        conn: _Connection,
        statement: Literal[
            "UPDATE users SET role = %s, updated_at = now()",
            "UPDATE users SET status = %s, updated_at = now()",
        ],
        value: str,
        user_id: int,
    ) -> None:
        changed = conn.execute(
            statement + " WHERE id = %s AND id <> %s", [value, user_id, DELETED_USER_ID]
        )
        if changed.rowcount == 0:
            raise _not_found()
        self._keep_an_admin(conn)

    @staticmethod
    def _insert(conn: _Connection, username: str, role: Role) -> int:
        row = conn.execute(
            "INSERT INTO users (username, role) VALUES (%s, %s)"
            " ON CONFLICT DO NOTHING RETURNING id",
            [username, role],
        ).fetchone()
        if row is None:
            raise AccountError("username_taken", "An account with this username exists already.")
        return int(row[0])

    @staticmethod
    def _new_session(conn: _Connection, user_id: int) -> str:
        token = _new_token()
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id) VALUES (%s, %s)", [_digest(token), user_id]
        )
        return token

    @staticmethod
    def _end_sessions(conn: _Connection, user_id: int) -> None:
        conn.execute("DELETE FROM sessions WHERE user_id = %s", [user_id])

    @staticmethod
    def _cancel_links(conn: _Connection, user_id: int) -> None:
        conn.execute(
            "DELETE FROM enrolment_links WHERE user_id = %s AND used_at IS NULL", [user_id]
        )

    def _renew(self, conn: _Connection, row: tuple[Any, ...] | None) -> OneTimeLink:
        """A new link for the account in ``row`` (id, username, status)."""
        if row is None:
            raise _not_found()
        user_id, username, status = row
        if status != "active":
            raise AccountError("account_disabled", "The account is disabled. Enable it first.")
        return self._new_link(conn, user_id, username)

    def _new_link(self, conn: _Connection, user_id: int, username: str) -> OneTimeLink:
        token = _new_token()
        self._cancel_links(conn, user_id)
        row = conn.execute(
            "INSERT INTO enrolment_links (token_hash, user_id, expires_at)"
            " VALUES (%s, %s, now() + make_interval(hours => %s)) RETURNING expires_at",
            [_digest(token), user_id, LINK_LIFETIME_HOURS],
        ).fetchone()
        assert row is not None  # INSERT ... RETURNING always gives the row
        return OneTimeLink(username=username, token=token, expires_at=row[0])


def _not_found() -> AccountError:
    return AccountError("account_not_found", "No such account.")


def _invalid_link() -> AccountError:
    return AccountError("invalid_link", "The link is invalid, was used already, or has expired.")
