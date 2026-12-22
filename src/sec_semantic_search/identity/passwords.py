"""
Password rules and Argon2id hashing (D12).

The hash is a PHC string, so it carries its own salt and parameters: they
can be raised later without touching stored passwords.
"""

import os
import threading
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from sec_semantic_search.core import AccountError, SECSemanticSearchError

#: Shortest password accepted (owner, 2026-12-22): what NIST SP 800-63B-4
#: asks for when the password is the only factor. No composition rules.
MIN_PASSWORD_LENGTH = 15

#: Longest one: far above any passphrase, and a bound on the work per request.
MAX_PASSWORD_LENGTH = 256

# RFC 9106's second recommended choice: 3 passes over 64 MiB in 4 lanes.
_ITERATIONS = 3
_LANES = 4
_MEMORY_KIB = 64 * 1024
_HASH_BYTES = 32
_SALT_BYTES = 16

#: Hashes computed at once. Each takes 64 MiB, so without a bound the
#: server's 40 request threads could take 2.5 GiB for sign-ins alone.
_MAX_CONCURRENT = 4
_WAIT_SECONDS = 2.0
_slots = threading.BoundedSemaphore(_MAX_CONCURRENT)


class PasswordCheckBusyError(SECSemanticSearchError):
    """Too many passwords are being checked at once; the caller can retry."""


@contextmanager
def _slot() -> Iterator[None]:
    if not _slots.acquire(timeout=_WAIT_SECONDS):
        raise PasswordCheckBusyError("Too many sign-ins at once.")
    try:
        yield
    finally:
        _slots.release()


def _normalise(password: str) -> str:
    # The same password typed on two systems can arrive composed or decomposed.
    return unicodedata.normalize("NFC", password)


def _encode(password: str) -> bytes:
    # JSON may carry a lone surrogate, which plain UTF-8 refuses to encode.
    return _normalise(password).encode("utf-8", "surrogatepass")


def check_password_rules(password: str) -> None:
    """Raise ``AccountError`` unless the password has an accepted length."""
    length = len(_normalise(password))
    if not MIN_PASSWORD_LENGTH <= length <= MAX_PASSWORD_LENGTH:
        raise AccountError(
            "password_refused",
            f"The password must have {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters.",
        )


def hash_password(password: str) -> str:
    """The password as an Argon2id PHC string with a fresh salt."""
    with _slot():
        return Argon2id(
            salt=os.urandom(_SALT_BYTES),
            length=_HASH_BYTES,
            iterations=_ITERATIONS,
            lanes=_LANES,
            memory_cost=_MEMORY_KIB,
        ).derive_phc_encoded(_encode(password))


@cache
def _unknown_account_hash() -> str:
    """A hash of nothing anyone knows, with the current parameters."""
    return hash_password(os.urandom(32).hex())


def verify_password(password: str, stored: str | None) -> bool:
    """Whether ``password`` matches ``stored``, compared in constant time.

    ``None`` (no such account, or no password set) costs as much as a real
    check, so the answer's time does not say which usernames exist.
    """
    unknown = _unknown_account_hash()  # asked for every time: the first call hashes
    with _slot():
        try:
            Argon2id.verify_phc_encoded(_encode(password), stored or unknown)
        except InvalidKey:
            return False
    return stored is not None
