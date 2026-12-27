"""
What holds the column master key: a secret file or a cloud's key service (D61, D121).

A key service locks and unlocks the small data keys that encrypt the columns
(``keys/columns.py``). With a cloud service the master key never leaves it.

The clouds' own clients do the talking. They find their credentials
themselves, normally the identity of the virtual machine or service the
application runs on, and honour ``HTTPS_PROXY`` and ``REQUESTS_CA_BUNDLE``.
They are imported only when used.

Errors name the service and its error code, never its text or a key.
"""

import hashlib
import hmac
import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import ColumnKeyError

#: Seconds for one connection attempt and for one answer of a key service.
CONNECT_TIMEOUT_SECONDS = 5
READ_TIMEOUT_SECONDS = 10

#: A failed call is tried again, so a start survives one lost packet. Google's
#: client counts seconds instead: as many as this many attempts may take.
ATTEMPTS = 2

NONCE_BYTES = 12


class KeyService(Protocol):
    """Locks and unlocks data keys with the master key it holds.

    ``context`` says what a data key is for. Unlocking with another one, or
    with another master key, raises ``ColumnKeyError``.
    """

    @property
    def source(self) -> str:
        """Its name in ``COLUMN_KEY_SOURCE``."""
        ...

    def lock(self, data_key: bytes, context: str) -> bytes: ...

    def unlock(self, locked: bytes, context: str) -> bytes: ...


def _code(exc: Exception) -> str:
    """The error's class and, if it has one, the service's code; never its text."""
    response = getattr(exc, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    code = code or getattr(exc, "status_code", None) or getattr(exc, "code", None)
    shown = str(int(code)) if isinstance(code, int) else str(code)
    name = type(exc).__name__
    if code is None or shown == name or not re.fullmatch(r"[A-Za-z0-9.]{1,64}", shown):
        return name
    return f"{name}, {shown}"


@contextmanager
def _failures(source: str, action: str) -> Iterator[None]:
    """Any failure of a cloud's client as ``ColumnKeyError``.

    Every exception: each client raises its own kinds, and those of the HTTP
    library below it. ``from None``, because some texts name the caller.
    """
    try:
        yield
    except ColumnKeyError:
        raise
    except Exception as exc:  # noqa: BLE001 - see above
        raise ColumnKeyError(f"{source} could not {action}.", _code(exc)) from None


class KeyFile:
    """The master key in a secret file: 32 random bytes as 64 hex digits (D5)."""

    source = "file"

    def __init__(self, path: str | None) -> None:
        if not path:
            raise ColumnKeyError(
                "COLUMN_KEY_FILE is not set. The API does not run without its column key."
            )
        try:
            text = Path(path).read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            # Both exception texts can carry the path or the file's bytes.
            raise ColumnKeyError("COLUMN_KEY_FILE names a file that cannot be read.") from None
        if not re.fullmatch(r"[0-9a-fA-F]{64}", text):
            raise ColumnKeyError("COLUMN_KEY_FILE must hold exactly 64 hexadecimal digits.")
        self._cipher = AESGCM(bytes.fromhex(text))

    def lock(self, data_key: bytes, context: str) -> bytes:
        nonce = os.urandom(NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, data_key, context.encode())

    def unlock(self, locked: bytes, context: str) -> bytes:
        try:
            nonce, text = locked[:NONCE_BYTES], locked[NONCE_BYTES:]
            return self._cipher.decrypt(nonce, text, context.encode())
        except Exception:  # noqa: BLE001 - a wrong key, or no locked key at all
            raise ColumnKeyError("The key in COLUMN_KEY_FILE does not fit.") from None


class GoogleCloudKms:
    """A symmetric key in Google Cloud KMS.

    Over REST: gRPC, the client's default, ignores ``REQUESTS_CA_BUNDLE``.
    """

    source = "google-cloud-kms"

    def __init__(self, key_id: str) -> None:
        from google.api_core.retry import Retry, if_transient_error
        from google.cloud import kms_v1

        self._key_id = key_id
        with _failures(self.source, "be used"):
            self._client = kms_v1.KeyManagementServiceClient(transport="rest")
        self._limits: dict[str, Any] = {
            "timeout": READ_TIMEOUT_SECONDS,
            "retry": Retry(if_transient_error, timeout=ATTEMPTS * READ_TIMEOUT_SECONDS),
        }

    def lock(self, data_key: bytes, context: str) -> bytes:
        request = {
            "name": self._key_id,
            "plaintext": data_key,
            "additional_authenticated_data": context.encode(),
        }
        with _failures(self.source, "lock a data key"):
            return bytes(self._client.encrypt(request=request, **self._limits).ciphertext)

    def unlock(self, locked: bytes, context: str) -> bytes:
        request = {
            "name": self._key_id,
            "ciphertext": locked,
            "additional_authenticated_data": context.encode(),
        }
        with _failures(self.source, "unlock a data key"):
            return bytes(self._client.decrypt(request=request, **self._limits).plaintext)


class AwsKms:
    """A symmetric key in AWS KMS. Its ARN also names the region."""

    source = "aws-kms"

    def __init__(self, key_id: str) -> None:
        import botocore.session
        from botocore.config import Config

        # At DEBUG botocore logs whole requests, data keys included.
        logging.getLogger("botocore").setLevel(logging.INFO)
        self._key_id = key_id
        with _failures(self.source, "be used"):
            self._client = botocore.session.get_session().create_client(
                "kms",
                region_name=key_id.split(":")[3],
                config=Config(
                    connect_timeout=CONNECT_TIMEOUT_SECONDS,
                    read_timeout=READ_TIMEOUT_SECONDS,
                    retries={"total_max_attempts": ATTEMPTS, "mode": "standard"},
                ),
            )

    def lock(self, data_key: bytes, context: str) -> bytes:
        with _failures(self.source, "lock a data key"):
            answer = self._client.encrypt(
                KeyId=self._key_id, Plaintext=data_key, EncryptionContext={"context": context}
            )
            return bytes(answer["CiphertextBlob"])

    def unlock(self, locked: bytes, context: str) -> bytes:
        with _failures(self.source, "unlock a data key"):
            answer = self._client.decrypt(
                KeyId=self._key_id, CiphertextBlob=locked, EncryptionContext={"context": context}
            )
            return bytes(answer["Plaintext"])


class AzureKeyVault:
    """An RSA key in Azure Key Vault, used with RSA-OAEP-256.

    RSA takes no context beside the data key, so its hash is locked in with
    it. The locked form starts with the version of the vault's key, which
    unlocking has to name; vault and key always come from the setting, so
    nothing in the database can send a data key to another vault.
    """

    source = "azure-key-vault"

    def __init__(self, key_id: str) -> None:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.keys.crypto import CryptographyClient, KeyWrapAlgorithm

        limits: dict[str, Any] = {
            "connection_timeout": CONNECT_TIMEOUT_SECONDS,
            "read_timeout": READ_TIMEOUT_SECONDS,
            "retry_total": ATTEMPTS - 1,
        }
        self._key_id = key_id
        self._algorithm = KeyWrapAlgorithm.rsa_oaep_256
        with _failures(self.source, "be used"):
            # What a server has; the others read a developer's own sign-in.
            credential = DefaultAzureCredential(
                exclude_shared_token_cache_credential=True,
                exclude_visual_studio_code_credential=True,
                exclude_cli_credential=True,
                exclude_powershell_credential=True,
                exclude_developer_cli_credential=True,
                exclude_broker_credential=True,
                **limits,
            )
        # A new one for each use: it keeps the version of the key it saw first.
        self._client: Callable[[str], CryptographyClient] = lambda key: CryptographyClient(
            key, credential, **limits
        )

    def lock(self, data_key: bytes, context: str) -> bytes:
        with _failures(self.source, "lock a data key"):
            bound = hashlib.sha256(context.encode()).digest() + data_key
            with self._client(self._key_id) as client:
                result = client.wrap_key(self._algorithm, bound)
        version = (result.key_id or "").removeprefix(f"{self._key_id}/")
        if not re.fullmatch(r"[0-9a-f]{32}", version):
            raise ColumnKeyError(
                f"{self.source} did not say which version of the key it used.",
                "The application's identity needs the key permission 'get'.",
            )
        return version.encode() + result.encrypted_key

    def unlock(self, locked: bytes, context: str) -> bytes:
        version = locked[:32].decode("ascii", "replace")
        if not re.fullmatch(r"[0-9a-f]{32}", version):
            raise ColumnKeyError(f"{self.source} did not lock this data key.")
        with _failures(self.source, "unlock a data key"):
            with self._client(f"{self._key_id}/{version}") as client:
                bound = client.unwrap_key(self._algorithm, locked[32:]).key
        if not hmac.compare_digest(bound[:32], hashlib.sha256(context.encode()).digest()):
            raise ColumnKeyError(f"{self.source} locked this data key for something else.")
        return bytes(bound[32:])


_CLOUD_SERVICES: dict[str, Callable[[str], KeyService]] = {
    service.source: service for service in (GoogleCloudKms, AwsKms, AzureKeyVault)
}


def open_key_service() -> KeyService:
    """The key service the settings name, or ``ColumnKeyError`` if it cannot be used."""
    settings = get_settings().column_key
    if settings.source == KeyFile.source:
        return KeyFile(settings.file)
    # The catalogue's cross-check has made sure that the ID fits the service.
    return _CLOUD_SERVICES[settings.source](settings.id or "")
