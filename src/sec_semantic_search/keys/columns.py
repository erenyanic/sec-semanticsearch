"""
Encryption of single columns with versioned data keys (D61).

Each value is encrypted with a data key (AES-256-GCM). The data keys are
rows of ``data_keys``, locked by the master key, which is outside the
database (``keys/services.py``). So a new master key means locking a few
rows again, not every value.

A stored value is one format byte, the version of its data key (4 bytes), a
nonce (12 bytes) and the encrypted text. It is bound to its table, column
and row: copied to another place, it cannot be decrypted.

A rotation runs while the application does. Whoever encrypts holds a shared
advisory lock until their transaction ends, and a new version is added under
the exclusive one. So once it exists, nothing is written with an older one,
and one pass over the rows reaches them all.
"""

import os
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg import sql
from psycopg.pq import TransactionStatus

from sec_semantic_search.core import ColumnKeyError, get_logger
from sec_semantic_search.database.postgres import AppPool, database_error
from sec_semantic_search.keys.services import NONCE_BYTES, KeyService

logger = get_logger(__name__)

type _Connection = psycopg.Connection[tuple[Any, ...]]

#: Differs from the product's other advisory locks.
_LOCK_KEY = int.from_bytes(b"sec-keys", "big", signed=True)

_FORMAT = 1
_HEADER = struct.Struct(">BI")
_DATA_KEY_BYTES = 32

#: Rows a rotation changes in one transaction.
BATCH_SIZE = 100


@dataclass(frozen=True)
class EncryptedColumn:
    """A ``bytea`` column of encrypted values, in a table with a ``bigint`` key ``id``."""

    table: str
    column: str


#: The EDGAR identity on the user's profile (D68).
EDGAR_NAME = EncryptedColumn("users", "edgar_name")
EDGAR_EMAIL = EncryptedColumn("users", "edgar_email")

#: Every encrypted column; ``encrypt()`` refuses any other, so a rotation
#: misses none. The step that adds a column adds it here.
ENCRYPTED_COLUMNS: tuple[EncryptedColumn, ...] = (EDGAR_NAME, EDGAR_EMAIL)


@dataclass(frozen=True)
class Rotation:
    """What a rotation did."""

    version: int
    values: int


def _purpose(version: int) -> str:
    """What a data key is locked for, so that two rows cannot be swapped."""
    return f"sec-semantic-search data key {version}"


def _place(column: EncryptedColumn, row_id: int, version: int) -> bytes:
    """What a value is bound to. No name holds a NUL, so no two places look alike."""
    parts = ("sec-semantic-search", column.table, column.column, str(row_id), str(version))
    return "\0".join(parts).encode()


class ColumnKeys:
    """Encrypts and decrypts column values; made by ``open()``."""

    def __init__(self, pool: AppPool, service: KeyService) -> None:
        self._pool = pool
        self._service = service
        #: Unlocked data keys, so only a start and a new version ask the service.
        self._ciphers: dict[int, AESGCM] = {}

    @classmethod
    def open(cls, pool: AppPool, service: KeyService) -> "ColumnKeys":
        """Unlock every data key, or make the first one. Raises if one cannot be (D6)."""
        keys = cls(pool, service)
        with keys._connection("Failed to read the data keys") as conn:
            rows = conn.execute(
                "SELECT version, locked_by, locked_key FROM data_keys ORDER BY version"
            ).fetchall()
        for version, locked_by, locked in rows:
            keys._ciphers[version] = AESGCM(keys._unlock(version, locked_by, locked))
        if not rows:
            # Another process may be faster; its key is the one in the table.
            keys._add_version(after=0)
            with keys._connection("Failed to read the data keys") as conn:
                keys._cipher(conn, keys._newest(conn))
        return keys

    def encrypt(self, conn: _Connection, column: EncryptedColumn, row_id: int, value: str) -> bytes:
        """``value`` as it is stored in that column of that row.

        ``conn`` is in the transaction that stores it (see the module's text).
        """
        if column not in ENCRYPTED_COLUMNS:
            raise ValueError(f"{column.table}.{column.column} is not in ENCRYPTED_COLUMNS")
        conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", [_LOCK_KEY])
        if conn.info.transaction_status != TransactionStatus.INTRANS:
            raise RuntimeError("encrypt() needs the transaction that stores the value")
        version = self._newest(conn)
        return self._seal(self._cipher(conn, version), column, row_id, version, value.encode())

    def decrypt(
        self, conn: _Connection, column: EncryptedColumn, row_id: int, stored: bytes
    ) -> str:
        """The value stored in that column of that row, or ``ColumnKeyError``."""
        return self._decrypt(conn, column, row_id, stored).decode()

    def rotate(self) -> Rotation:
        """Add a data key and encrypt every value with it again, in batches.

        If it is interrupted, both versions stay readable; run it again. A
        value that cannot be decrypted is left as it is and reported at the
        end, so one damaged row does not keep the others on the old key.
        """
        with self._connection("Failed to read the data keys") as conn:
            newest = self._newest(conn)
        self._add_version(after=newest)
        with self._connection("Failed to read the data keys") as conn:
            version = self._newest(conn)
            self._cipher(conn, version)
        changed = failed = 0
        for column in ENCRYPTED_COLUMNS:
            done, bad = self._reencrypt(column, version)
            changed, failed = changed + done, failed + bad
        if failed:
            raise ColumnKeyError(
                f"{failed} encrypted value(s) could not be read and keep their old data key; "
                f"{changed} others were encrypted again.",
                "The log names each row.",
            )
        logger.info("Data key %d is in use; %d value(s) encrypted again", version, changed)
        return Rotation(version, changed)

    def relock(self, service: KeyService) -> int:
        """Lock every data key with ``service``'s master key instead of this one's.

        No value changes. Afterwards the settings must name the new master
        key, or the next start is refused. Returns the number of data keys.
        """
        with self._connection("Failed to read the data keys") as conn:
            rows = conn.execute("SELECT version, locked_by, locked_key FROM data_keys").fetchall()
        relocked = []
        for version, locked_by, locked in rows:
            data_key = self._unlock(version, locked_by, locked)
            relocked.append((self._lock(service, version, data_key), version))
        with self._connection("Failed to store the data keys") as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", [_LOCK_KEY])
            now = conn.execute("SELECT version, locked_by, locked_key FROM data_keys").fetchall()
            if sorted(now) != sorted(rows):
                raise ColumnKeyError(
                    "The data keys changed meanwhile; nothing was done. Try again."
                )
            for locked, version in relocked:
                conn.execute(
                    "UPDATE data_keys SET locked_by = %s, locked_key = %s WHERE version = %s",
                    [service.source, locked, version],
                )
        self._service = service
        logger.info("%d data key(s) are now locked by %s", len(relocked), service.source)
        return len(relocked)

    # ── The data keys ────────────────────────────────────────────────

    @contextmanager
    def _connection(self, failure: str) -> Iterator[_Connection]:
        """A connection for one transaction; errors carry no server text (D14)."""
        try:
            with self._pool.connection() as conn:
                yield conn
        except psycopg.Error as exc:
            raise database_error(failure, exc) from None

    @staticmethod
    def _newest(conn: _Connection) -> int:
        row = conn.execute("SELECT max(version) FROM data_keys").fetchone()
        if row is None or row[0] is None:
            raise ColumnKeyError("The database holds no data key.")
        return int(row[0])

    def _cipher(self, conn: _Connection, version: int) -> AESGCM:
        """The data key of ``version``; one that another process added is read now."""
        cipher = self._ciphers.get(version)
        if cipher is None:
            row = conn.execute(
                "SELECT locked_by, locked_key FROM data_keys WHERE version = %s", [version]
            ).fetchone()
            if row is None:
                raise ColumnKeyError("An encrypted value names a data key that does not exist.")
            cipher = self._ciphers[version] = AESGCM(self._unlock(version, *row))
        return cipher

    def _unlock(self, version: int, locked_by: str, locked: bytes) -> bytes:
        if locked_by != self._service.source:
            raise ColumnKeyError(
                f"Data key {version} is locked by {locked_by}, "
                f"but COLUMN_KEY_SOURCE is {self._service.source}."
            )
        try:
            data_key = self._service.unlock(locked, _purpose(version))
        except ColumnKeyError as exc:
            raise ColumnKeyError(
                f"Data key {version} cannot be unlocked with the configured column key.", str(exc)
            ) from None
        if len(data_key) != _DATA_KEY_BYTES:
            raise ColumnKeyError(f"Data key {version} has the wrong length.")
        return data_key

    @staticmethod
    def _lock(service: KeyService, version: int, data_key: bytes) -> bytes:
        """Lock a data key, and make sure that it can be unlocked again."""
        locked = service.lock(data_key, _purpose(version))
        if service.unlock(locked, _purpose(version)) != data_key:
            raise ColumnKeyError(f"{service.source} did not return the data key it locked.")
        return locked

    def _add_version(self, *, after: int) -> None:
        """Add a data key as ``after + 1``, unless another process already has."""
        version = after + 1
        # Before the transaction: a cloud's service may take seconds.
        locked = self._lock(self._service, version, AESGCM.generate_key(8 * _DATA_KEY_BYTES))
        with self._connection("Failed to store a new data key") as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", [_LOCK_KEY])
            conn.execute(
                "INSERT INTO data_keys (version, locked_by, locked_key) VALUES (%s, %s, %s)"
                " ON CONFLICT (version) DO NOTHING",
                [version, self._service.source, locked],
            )

    # ── The values ───────────────────────────────────────────────────

    @staticmethod
    def _seal(
        cipher: AESGCM, column: EncryptedColumn, row_id: int, version: int, value: bytes
    ) -> bytes:
        nonce = os.urandom(NONCE_BYTES)
        sealed = cipher.encrypt(nonce, value, _place(column, row_id, version))
        return _HEADER.pack(_FORMAT, version) + nonce + sealed

    def _decrypt(
        self, conn: _Connection, column: EncryptedColumn, row_id: int, stored: bytes
    ) -> bytes:
        unreadable = ColumnKeyError(f"A value in {column.table}.{column.column} cannot be read.")
        start = _HEADER.size + NONCE_BYTES
        if len(stored) < start or stored[0] != _FORMAT:
            raise unreadable
        version = _HEADER.unpack_from(stored)[1]
        # Beyond the column's type no version exists, and asking would fail.
        if not 1 <= version < 2**31:
            raise unreadable
        cipher = self._cipher(conn, version)
        try:
            return cipher.decrypt(
                stored[_HEADER.size : start], stored[start:], _place(column, row_id, version)
            )
        except InvalidTag:
            raise unreadable from None

    def _reencrypt(self, column: EncryptedColumn, version: int) -> tuple[int, int]:
        """Encrypt the column's older values with ``version``: how many, and how many failed."""
        names = {"table": sql.Identifier(column.table), "column": sql.Identifier(column.column)}
        # Bytes compare in order, so this is "with a lower version", never a
        # newer one that another rotation has just written. NULL is neither.
        older = sql.SQL("substring({column} FROM 1 FOR 5) < %(header)s").format(**names)
        find = sql.SQL(
            "SELECT id FROM {table} WHERE id > %(after)s AND {older} ORDER BY id LIMIT %(limit)s"
        ).format(older=older, **names)
        # Read again under the row's lock: its owner may have changed it since.
        read = sql.SQL(
            "SELECT id, {column} FROM {table} WHERE id = ANY(%(ids)s) AND {older}"
            " ORDER BY id FOR NO KEY UPDATE"
        ).format(older=older, **names)
        write = sql.SQL("UPDATE {table} SET {column} = %s WHERE id = %s").format(**names)
        header = _HEADER.pack(_FORMAT, version)
        changed = failed = 0
        after = -(2**63)
        while True:
            with self._connection("Failed to encrypt a column again") as conn:
                found = conn.execute(find, {"after": after, "header": header, "limit": BATCH_SIZE})
                ids = [row[0] for row in found]
                if not ids:
                    return changed, failed
                after = ids[-1]
                cipher = self._cipher(conn, version)
                for row_id, stored in conn.execute(read, {"ids": ids, "header": header}).fetchall():
                    try:
                        value = self._decrypt(conn, column, row_id, stored)
                    except ColumnKeyError:
                        failed += 1
                        logger.error(
                            "%s.%s of row %d cannot be read", column.table, column.column, row_id
                        )
                        continue
                    conn.execute(
                        write, [self._seal(cipher, column, row_id, version, value), row_id]
                    )
                    changed += 1
