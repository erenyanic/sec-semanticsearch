"""
The three clouds' key services as one local HTTPS server (D121).

The clouds' own clients run unchanged against it, with their real host
names: ``socket.getaddrinfo`` leads those names here, and the test's
certificate authority reaches the clients through ``REQUESTS_CA_BUNDLE``, as
a company's own will (WI-7.1). Any other name is refused, so no test can
reach the real services.

It keeps to what the contract tests need: the calls, their credentials, and
the refusal of a wrong key, context or caller.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

GOOGLE_KEY = "projects/acme/locations/europe-west3/keyRings/search/cryptoKeys/column"
AWS_KEY = "arn:aws:kms:eu-central-1:123456789012:key/1b2c3d4e-0000-4000-8000-000000000001"
AZURE_KEY = "https://acme-vault.vault.azure.net/keys/column"

KEY_IDS = {"google-cloud-kms": GOOGLE_KEY, "aws-kms": AWS_KEY, "azure-key-vault": AZURE_KEY}
#: Another key each service has, which nothing was locked with.
OTHER_KEY_IDS = {
    source: key[:-1] + ("2" if source == "aws-kms" else "x") for source, key in KEY_IDS.items()
}

HOSTS = (
    "cloudkms.googleapis.com",
    "kms.eu-central-1.amazonaws.com",
    "acme-vault.vault.azure.net",
    "login.microsoftonline.com",
)
TENANT = "11111111-2222-3333-4444-555555555555"
GOOGLE_CALLER = "search@acme.iam.gserviceaccount.com"
AZURE_TOKEN = "azure-access-token"

#: In every refusal, as a service's own text may name the caller and more.
SERVICE_TEXT = "the caller jane@example.com is not allowed"

_OAEP = padding.OAEP(padding.MGF1(hashes.SHA256()), hashes.SHA256(), None)


class Refused(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status, self.code = status, code


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _from_b64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class CloudState:
    """The keys of all three services, and how they behave."""

    def __init__(self) -> None:
        self.denied = False
        self.calls: list[str] = []
        #: Every plaintext data key a service was sent.
        self.seen: list[bytes] = []
        self.versions = {key: [self._material(key)] for key in self._all_keys()}

    @staticmethod
    def _all_keys() -> list[str]:
        return [*KEY_IDS.values(), *OTHER_KEY_IDS.values()]

    @staticmethod
    def _material(key: str) -> bytes | rsa.RSAPrivateKey:
        if key.startswith("https"):
            return rsa.generate_private_key(65537, 2048)
        return AESGCM.generate_key(256)

    def new_version(self, key: str) -> None:
        """The service rotates its master key, as each cloud can on a schedule."""
        self.versions[key].append(self._material(key))

    def seal(self, key: str, plaintext: bytes, aad: bytes) -> bytes:
        self.seen.append(plaintext)
        number = len(self.versions[key]) - 1
        nonce = os.urandom(12)
        return (
            bytes([number]) + nonce + AESGCM(self.versions[key][-1]).encrypt(nonce, plaintext, aad)
        )

    def open(self, key: str, sealed: bytes, aad: bytes, error: Refused) -> bytes:
        try:
            material = self.versions[key][sealed[0]]
            return AESGCM(material).decrypt(sealed[1:13], sealed[13:], aad)
        except Exception:
            raise error from None


def _vault_version(number: int) -> str:
    return f"{number:032x}"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: CloudState

    def log_message(self, *_args: object) -> None:
        pass

    def _answer(self, status: int, body: dict, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", **(headers or {})}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        host = (self.headers.get("Host") or "").split(":")[0]
        self.state.calls.append(f"{self.command} {host}{urlsplit(self.path).path}")
        try:
            if host == "login.microsoftonline.com":
                self._microsoft()
            elif host == "cloudkms.googleapis.com":
                self._google(json.loads(body))
            elif host == "kms.eu-central-1.amazonaws.com":
                self._aws(json.loads(body))
            else:
                self._azure(json.loads(body) if body else {})
        except Refused as refused:
            error = {"code": refused.code, "message": SERVICE_TEXT}
            if host == "cloudkms.googleapis.com":
                error = {"code": refused.status, "message": SERVICE_TEXT, "status": refused.code}
            aws = {"__type": refused.code, "message": SERVICE_TEXT}
            self._answer(refused.status, {"error": error, **aws})

    do_GET = do_POST = _handle

    def _microsoft(self) -> None:
        base = f"https://login.microsoftonline.com/{TENANT}"
        if self.path.endswith("/token"):
            self._answer(
                200, {"token_type": "Bearer", "expires_in": 3600, "access_token": AZURE_TOKEN}
            )
        else:  # the two discovery documents
            self._answer(
                200,
                {
                    "tenant_discovery_endpoint": f"{base}/v2.0/.well-known/openid-configuration",
                    "issuer": f"{base}/v2.0",
                    "authorization_endpoint": f"{base}/oauth2/v2.0/authorize",
                    "token_endpoint": f"{base}/oauth2/v2.0/token",
                    "metadata": [],
                },
            )

    def _google(self, body: dict) -> None:
        # A service account's client signs its own token, a JWT.
        parts = (self.headers.get("Authorization") or "").removeprefix("Bearer ").split(".")
        if len(parts) != 3 or json.loads(_from_b64url(parts[1])).get("iss") != GOOGLE_CALLER:
            raise Refused(401, "UNAUTHENTICATED")
        if self.state.denied:
            raise Refused(403, "PERMISSION_DENIED")
        key, action = self.path.split("?")[0].removeprefix("/v1/").split(":")
        aad = base64.b64decode(body.get("additionalAuthenticatedData", ""))
        if action == "encrypt":
            sealed = self.state.seal(key, base64.b64decode(body["plaintext"]), aad)
            self._answer(200, {"name": key, "ciphertext": base64.b64encode(sealed).decode()})
        else:
            sealed = base64.b64decode(body.get("ciphertext", ""))
            plaintext = self.state.open(key, sealed, aad, Refused(400, "INVALID_ARGUMENT"))
            self._answer(200, {"plaintext": base64.b64encode(plaintext).decode()})

    def _aws(self, body: dict) -> None:
        signed = self.headers.get("Authorization") or ""
        if not re.match(r"AWS4-HMAC-SHA256 Credential=AKIATEST/\d{8}/eu-central-1/kms/", signed):
            raise Refused(400, "UnrecognizedClientException")
        if self.state.denied:
            raise Refused(400, "AccessDeniedException")
        key, action = body["KeyId"], self.headers["X-Amz-Target"].split(".")[1]
        aad = json.dumps(body.get("EncryptionContext", {}), sort_keys=True).encode()
        if action == "Encrypt":
            sealed = self.state.seal(key, base64.b64decode(body["Plaintext"]), aad)
            self._answer(200, {"KeyId": key, "CiphertextBlob": base64.b64encode(sealed).decode()})
        else:
            sealed = base64.b64decode(body["CiphertextBlob"])
            error = Refused(400, "InvalidCiphertextException")
            plaintext = self.state.open(key, sealed, aad, error)
            self._answer(200, {"KeyId": key, "Plaintext": base64.b64encode(plaintext).decode()})

    def _azure(self, body: dict) -> None:
        if self.headers.get("Authorization") != f"Bearer {AZURE_TOKEN}":
            challenge = (
                f'Bearer authorization="https://login.microsoftonline.com/{TENANT}",'
                ' resource="https://vault.azure.net"'
            )
            self._answer(401, {"error": {}}, {"WWW-Authenticate": challenge})
            return
        if self.state.denied:
            raise Refused(403, "Forbidden")
        _, _, name, *rest = (
            urlsplit(self.path).path.strip("/").replace("keys/", "/keys/").split("/")
        )
        version, action = (rest + ["", ""])[:2]
        key = f"https://acme-vault.vault.azure.net/keys/{name}"
        number = int(version, 16) if version else len(self.state.versions[key]) - 1
        private = self.state.versions[key][number]
        kid = f"{key}/{_vault_version(number)}"
        if not action:
            public = private.public_key().public_numbers()
            jwk = {
                "kid": kid,
                "kty": "RSA",
                "key_ops": ["wrapKey", "unwrapKey"],
                "n": _b64url(public.n.to_bytes(256, "big")),
                "e": _b64url(public.e.to_bytes(3, "big")),
            }
            self._answer(200, {"key": jwk, "attributes": {"enabled": True}})
            return
        value = _from_b64url(body["value"])
        try:
            if action == "wrapkey":
                self.state.seen.append(value)
                result = private.public_key().encrypt(value, _OAEP)
            else:
                result = private.decrypt(value, _OAEP)
        except ValueError:
            raise Refused(400, "BadParameter") from None
        self._answer(200, {"kid": kid, "value": _b64url(result)})


def _certificates(folder: Path) -> tuple[Path, Path]:
    """A certificate for the clouds' names, which is its own authority; and its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Test clouds")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in HOSTS]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256())
    )
    pem, private = folder / "clouds.pem", folder / "clouds.key"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return pem, private


def _credentials(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The credentials each client looks for first, so none asks the real machine."""
    key = rsa.generate_private_key(65537, 2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    account = folder / "google.json"
    account.write_text(
        json.dumps(
            {
                "type": "service_account",
                "client_email": GOOGLE_CALLER,
                "token_uri": "https://oauth2.googleapis.com/token",
                "private_key": key.decode(),
                "private_key_id": "1",
            }
        )
    )
    for variable in list(os.environ):
        if re.match(r"(AWS|AZURE|GOOGLE|CLOUDSDK)_|(HTTPS?|ALL|NO)_PROXY$", variable, re.I):
            monkeypatch.delenv(variable)
    for variable, value in {
        "GOOGLE_APPLICATION_CREDENTIALS": str(account),
        "AWS_ACCESS_KEY_ID": "AKIATEST",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "AWS_CONFIG_FILE": str(folder / "none"),
        "AWS_SHARED_CREDENTIALS_FILE": str(folder / "none"),
        "AZURE_TENANT_ID": TENANT,
        "AZURE_CLIENT_ID": "22222222-2222-3333-4444-555555555555",
        "AZURE_CLIENT_SECRET": "secret",
    }.items():
        monkeypatch.setenv(variable, value)


@contextmanager
def fake_clouds(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[CloudState]:
    """The three services on this machine, and the clients' way to them."""
    pem, private = _certificates(folder)
    _credentials(folder, monkeypatch)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pem))
    state = CloudState()
    handler = type("Handler", (_Handler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, private)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    lookup = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name in HOSTS:
            return lookup("127.0.0.1", server.server_port, *args, **kwargs)
        if name in ("127.0.0.1", "localhost"):
            return lookup(host, port, *args, **kwargs)
        raise socket.gaierror(socket.EAI_NONAME, f"no test may reach {name}")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
