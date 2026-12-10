#!/usr/bin/env python3
"""Sign CI build outputs with throwaway test keys and verify the chain offline.

D112, WI-0.8. Each CI run makes a test root key and a test release key. The
root signs one statement, "this release key is valid for this product from
this date", and the release key signs the build outputs with cosign. The
verifier trusts only the root's public key: it checks the statement against
the root, takes the release key from the statement it has just checked, and
checks every output against that key. Nothing in the chain uses a network
service (no transparency log, no timestamp authority, no certificate
authority), so the same check works on a machine with no network.

Every command refuses to start while the process can reach a network (any
route on an interface other than loopback), so it runs in an isolated network
namespace: CI uses `sudo unshare --net` and drops back to the runner user;
locally, prefix the command with `unshare -rn`. Standard library only. Usage:

    python scripts/ci_signing.py sign --cosign PATH --keys DIR ARTEFACT...
    python scripts/ci_signing.py verify --cosign PATH --keys DIR ARTEFACT...
    python scripts/ci_signing.py expect-failure CASE --cosign PATH --keys DIR ARTEFACT...

`sign` writes `root.pub`, `statement.json` and its signature bundle to the
keys folder (which must not exist yet), writes `<artefact>.sigstore.json`
beside each output, and deletes both private keys before it returns. The
`expect-failure` cases are the negative tests, each run on every artefact
given: `tampered-artefact` (a byte flipped), `other-root` (the statement
signed by a second root), `unnamed-release-key` (the artefact signed by a key
the statement does not name), `altered-statement` (the statement edited to
name another key, which signed the artefact). Each passes only when the
verification refuses at the link under test.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import datetime as dt
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

#: The product every statement must name (D105: each product has its own release key).
PRODUCT = "sec-semanticsearch"
#: Marks the document as a key statement, so no other root-signed document passes as one.
STATEMENT_TYPE = "release-key-statement"

ROOT_PUBLIC_KEY = "root.pub"
STATEMENT = "statement.json"
BUNDLE_SUFFIX = ".sigstore.json"

#: No certificate authority, no transparency log, no timestamp authority: cosign
#: signs with the key alone and never asks Sigstore's update service for a config.
_OFFLINE_SIGNING_CONFIG = {
    "mediaType": "application/vnd.dev.sigstore.signingconfig.v0.2+json",
    "caUrls": [],
    "oidcUrls": [],
    "rekorTlogUrls": [],
    "rekorTlogConfig": {"selector": "ANY"},
    "tsaUrls": [],
    "tsaConfig": {"selector": "ANY"},
}
#: An empty trusted root: verification trusts the given key and nothing else.
_EMPTY_TRUSTED_ROOT = {
    "mediaType": "application/vnd.dev.sigstore.trustedroot+json;version=0.1",
    "tlogs": [],
    "certificateAuthorities": [],
    "ctlogs": [],
    "timestampAuthorities": [],
}

#: Every proxy variable points at a closed local port, so any HTTP request cosign
#: makes fails the command: a check that silently went online would turn red.
_DEAD_PROXY = "http://127.0.0.1:9"
_PROXY_VARIABLES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")

#: cosign 3's message when a signature does not match the key and the content.
_SIGNATURE_REJECTED = "failed to verify signature"

_PEM_HEADER = "-----BEGIN PUBLIC KEY-----"
_PEM_FOOTER = "-----END PUBLIC KEY-----"


class SigningError(Exception):
    """Signing or verification could not run as intended (a setup problem)."""


class StatementRejected(SigningError):
    """The key statement is not signed by the root, or does not say what it must."""


class ArtefactRejected(SigningError):
    """A build output does not match the signature made with the stated release key."""


class _SignatureRejected(SigningError):
    """cosign ran and the signature did not verify."""


CosignRunner = Callable[[Sequence[str], Mapping[str, str]], "subprocess.CompletedProcess[str]"]


def _run_cosign(argv: Sequence[str], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), env=dict(env), capture_output=True, text=True, check=False)


def offline_environment(password: str | None = None) -> dict[str, str]:
    """The environment for every cosign call: no proxy escape, no inherited cosign settings."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in _PROXY_VARIABLES
        and not key.upper().startswith(("COSIGN_", "SIGSTORE_", "TUF_"))
    }
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        env[name] = env[name.lower()] = _DEAD_PROXY
    env["NO_PROXY"] = env["no_proxy"] = ""
    if password is not None:
        env["COSIGN_PASSWORD"] = password
    return env


class Cosign:
    """The cosign calls the chain needs, each with the offline environment."""

    def __init__(self, binary: Path, runner: CosignRunner | None = None) -> None:
        self.binary = binary
        self.runner = runner or _run_cosign

    def _call(self, args: Sequence[str], password: str | None = None) -> None:
        result = self.runner([str(self.binary), *args], offline_environment(password))
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            if _SIGNATURE_REJECTED in detail:
                raise _SignatureRejected(detail)
            raise SigningError(f"cosign {args[0]} failed: {detail}")

    def generate_key_pair(self, prefix: Path, password: str) -> None:
        self._call(["generate-key-pair", "--output-key-prefix", str(prefix)], password)

    def sign(self, key: Path, blob: Path, password: str, config: Path) -> Path:
        bundle = bundle_path(blob)
        self._call(
            [
                "sign-blob",
                "--yes",
                "--key",
                str(key),
                "--signing-config",
                str(config),
                "--bundle",
                str(bundle),
                str(blob),
            ],
            password,
        )
        return bundle

    def verify(self, public_key: Path, blob: Path, bundle: Path, trusted_root: Path) -> None:
        self._call(
            [
                "verify-blob",
                "--key",
                str(public_key),
                "--bundle",
                str(bundle),
                "--trusted-root",
                str(trusted_root),
                # No transparency log offline; the key and the signature decide.
                "--insecure-ignore-tlog=true",
                str(blob),
            ]
        )


def bundle_path(blob: Path) -> Path:
    return blob.with_name(blob.name + BUNDLE_SUFFIX)


def _write_json(path: Path, document: Mapping[str, object]) -> Path:
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    return path


def _is_public_key_pem(text: str) -> bool:
    lines = text.strip().splitlines()
    if len(lines) < 3 or lines[0] != _PEM_HEADER or lines[-1] != _PEM_FOOTER:
        return False
    try:
        base64.b64decode("".join(lines[1:-1]), validate=True)
    except (binascii.Error, ValueError):
        return False
    return True


def build_statement(release_public_key: str, valid_from: dt.date) -> dict[str, str]:
    """The document the root signs: this release key is valid for PRODUCT from valid_from."""
    return {
        "type": STATEMENT_TYPE,
        "product": PRODUCT,
        "release_key": release_public_key,
        "valid_from": valid_from.isoformat(),
    }


def release_key_from_statement(raw: bytes, today: dt.date) -> str:
    """Check a root-verified statement's content and return the release key it names."""
    try:
        statement = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StatementRejected("the statement is not JSON") from exc
    if not isinstance(statement, dict):
        raise StatementRejected("the statement is not a JSON object")
    if statement.get("type") != STATEMENT_TYPE:
        raise StatementRejected("the document is not a release-key statement")
    if statement.get("product") != PRODUCT:
        raise StatementRejected(f"the statement is not for {PRODUCT}")
    release_key = statement.get("release_key")
    if not isinstance(release_key, str) or not _is_public_key_pem(release_key):
        raise StatementRejected("the statement names no release public key")
    try:
        valid_from = dt.date.fromisoformat(str(statement.get("valid_from")))
    except ValueError as exc:
        raise StatementRejected("the statement has no valid_from date") from exc
    if valid_from > today:
        raise StatementRejected("the statement is not valid yet")
    return release_key


def _today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


def sign(cosign: Cosign, keys: Path, artefacts: Sequence[Path]) -> None:
    """Make the throwaway keys, the root-signed statement and one bundle per artefact."""
    if not artefacts:
        raise SigningError("nothing to sign")
    for artefact in artefacts:
        if not artefact.is_file():
            raise SigningError(f"{artefact} is not a file")
    keys.mkdir(parents=True, exist_ok=False)
    # Held in memory only; the keys it protects are deleted below.
    password = secrets.token_urlsafe(32)
    root, release = keys / "root", keys / "release"
    try:
        with tempfile.TemporaryDirectory() as scratch:
            config = _write_json(Path(scratch) / "signing-config.json", _OFFLINE_SIGNING_CONFIG)
            cosign.generate_key_pair(root, password)
            cosign.generate_key_pair(release, password)
            release_public_key = release.with_suffix(".pub").read_text()
            statement = _write_json(keys / STATEMENT, build_statement(release_public_key, _today()))
            cosign.sign(root.with_suffix(".key"), statement, password, config)
            for artefact in artefacts:
                cosign.sign(release.with_suffix(".key"), artefact, password, config)
    finally:
        # The verifier needs the root's public key and the statement, nothing else.
        for leftover in (root.with_suffix(".key"), release.with_suffix(".key")):
            leftover.unlink(missing_ok=True)
        release.with_suffix(".pub").unlink(missing_ok=True)


def verify(
    cosign: Cosign, root_public_key: Path, statement: Path, artefacts: Sequence[Path]
) -> None:
    """Check the statement against the root, then every artefact against the stated key."""
    if not artefacts:
        raise SigningError("nothing to verify")
    with tempfile.TemporaryDirectory() as scratch_dir:
        scratch = Path(scratch_dir)
        trusted_root = _write_json(scratch / "trusted-root.json", _EMPTY_TRUSTED_ROOT)
        # Check and read the same bytes: a copy is verified, and that copy is parsed.
        raw = statement.read_bytes()
        checked = scratch / STATEMENT
        checked.write_bytes(raw)
        try:
            cosign.verify(root_public_key, checked, bundle_path(statement), trusted_root)
        except _SignatureRejected as exc:
            raise StatementRejected("the statement is not signed by the root key") from exc
        release_public_key = scratch / "release.pub"
        release_public_key.write_text(release_key_from_statement(raw, _today()))
        for artefact in artefacts:
            try:
                cosign.verify(release_public_key, artefact, bundle_path(artefact), trusted_root)
            except _SignatureRejected as exc:
                raise ArtefactRejected(f"{artefact.name} does not match its signature") from exc


class _ThrowawayKey:
    """A key pair made for one negative case; its private half lives in a scratch folder."""

    def __init__(self, cosign: Cosign, scratch: Path, name: str) -> None:
        self.cosign = cosign
        self.password = secrets.token_urlsafe(32)
        self.config = _write_json(scratch / "signing-config.json", _OFFLINE_SIGNING_CONFIG)
        prefix = scratch / name
        cosign.generate_key_pair(prefix, self.password)
        self.private, self.public = prefix.with_suffix(".key"), prefix.with_suffix(".pub")

    def sign(self, blob: Path) -> None:
        self.cosign.sign(self.private, blob, self.password, self.config)


def _copy_with_bundle(artefact: Path, folder: Path) -> Path:
    copy = folder / artefact.name
    shutil.copyfile(artefact, copy)
    shutil.copyfile(bundle_path(artefact), bundle_path(copy))
    return copy


def _tampered_artefact(cosign: Cosign, keys: Path, artefact: Path) -> None:
    """One byte of a copy flipped; its genuine bundle kept."""
    with tempfile.TemporaryDirectory() as scratch_dir:
        copy = _copy_with_bundle(artefact, Path(scratch_dir))
        data = bytearray(copy.read_bytes())
        if not data:
            raise SigningError(f"{artefact} is empty")
        data[len(data) // 2] ^= 0x01
        copy.write_bytes(bytes(data))
        verify(cosign, keys / ROOT_PUBLIC_KEY, keys / STATEMENT, [copy])


def _other_root(cosign: Cosign, keys: Path, artefact: Path) -> None:
    """The genuine statement, signed by a second root instead of the pinned one."""
    with tempfile.TemporaryDirectory() as scratch_dir:
        scratch = Path(scratch_dir)
        other_root = _ThrowawayKey(cosign, scratch, "other-root")
        statement = scratch / STATEMENT
        shutil.copyfile(keys / STATEMENT, statement)
        other_root.sign(statement)
        verify(cosign, keys / ROOT_PUBLIC_KEY, statement, [artefact])


def _unnamed_release_key(cosign: Cosign, keys: Path, artefact: Path) -> None:
    """The artefact signed by a release key the genuine statement does not name."""
    with tempfile.TemporaryDirectory() as scratch_dir:
        scratch = Path(scratch_dir)
        unnamed = _ThrowawayKey(cosign, scratch, "unnamed-release")
        copy = _copy_with_bundle(artefact, scratch)
        unnamed.sign(copy)
        verify(cosign, keys / ROOT_PUBLIC_KEY, keys / STATEMENT, [copy])


def _altered_statement(cosign: Cosign, keys: Path, artefact: Path) -> None:
    """The statement edited to name another key, which signed the artefact; root bundle kept."""
    with tempfile.TemporaryDirectory() as scratch_dir:
        scratch = Path(scratch_dir)
        substitute = _ThrowawayKey(cosign, scratch, "substitute-release")
        statement = scratch / STATEMENT
        document = json.loads((keys / STATEMENT).read_text())
        document["release_key"] = substitute.public.read_text()
        _write_json(statement, document)
        shutil.copyfile(bundle_path(keys / STATEMENT), bundle_path(statement))
        copy = _copy_with_bundle(artefact, scratch)
        substitute.sign(copy)
        verify(cosign, keys / ROOT_PUBLIC_KEY, statement, [copy])


#: case: (how to provoke it, the refusal it must produce). Each runs once per artefact.
NEGATIVE_CASES: dict[str, tuple[Callable[[Cosign, Path, Path], None], type[SigningError]]] = {
    "tampered-artefact": (_tampered_artefact, ArtefactRejected),
    "other-root": (_other_root, StatementRejected),
    "unnamed-release-key": (_unnamed_release_key, ArtefactRejected),
    "altered-statement": (_altered_statement, StatementRejected),
}


def expect_failure(cosign: Cosign, case: str, keys: Path, artefacts: Sequence[Path]) -> list[str]:
    """Run a negative case on each artefact; return the refusals, or raise on any other outcome."""
    if not artefacts:
        raise SigningError("nothing to check")
    provoke, expected = NEGATIVE_CASES[case]
    reasons = []
    for artefact in artefacts:
        try:
            provoke(cosign, keys, artefact)
        except expected as exc:
            reasons.append(str(exc))
            continue
        except SigningError as exc:
            raise SigningError(
                f"{case} ({artefact.name}): refused for the wrong reason: {exc}"
            ) from exc
        raise SigningError(f"{case} ({artefact.name}): verification passed, but it must fail")
    return reasons


#: The routing tables of the network namespace this process runs in.
ROUTE_TABLES = (Path("/proc/net/route"), Path("/proc/net/ipv6_route"))


def network_interfaces_with_routes(tables: Sequence[Path] | None = None) -> set[str]:
    """Every interface other than loopback that has a route, IPv4 or IPv6."""
    ipv4, ipv6 = tables or ROUTE_TABLES
    interfaces = set()
    for line in ipv4.read_text().splitlines()[1:]:  # the first line is a header
        if line.split():
            interfaces.add(line.split()[0])
    for line in ipv6.read_text().splitlines():
        if line.split():
            interfaces.add(line.split()[-1])
    return interfaces - {"lo"}


def refuse_if_online(tables: Sequence[Path] | None = None) -> None:
    """Fail closed: the chain runs only where no network can be reached.

    CI runs every command in a network namespace of its own (`unshare --net`);
    locally, run it under `unshare -rn`. If that isolation is ever dropped, this
    turns the step red instead of letting it pass with a network present.
    """
    try:
        online = network_interfaces_with_routes(tables)
    except OSError as exc:
        raise SigningError(f"cannot read the routing tables to confirm isolation: {exc}") from exc
    if online:
        raise SigningError(
            "a network route exists (via " + ", ".join(sorted(online)) + "); "
            "run this in a network namespace with no network, such as `unshare -rn`"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("sign", "verify", "expect-failure"):
        command = commands.add_parser(name)
        if name == "expect-failure":
            command.add_argument("case", choices=sorted(NEGATIVE_CASES))
        command.add_argument("--cosign", type=Path, required=True)
        command.add_argument("--keys", type=Path, required=True)
        command.add_argument("artefacts", type=Path, nargs="+")
    args = parser.parse_args(argv)
    cosign = Cosign(args.cosign)
    try:
        refuse_if_online()
        if args.command == "sign":
            sign(cosign, args.keys, args.artefacts)
            print(f"Signed {len(args.artefacts)} artefact(s) with a throwaway test release key.")
        elif args.command == "verify":
            verify(cosign, args.keys / ROOT_PUBLIC_KEY, args.keys / STATEMENT, args.artefacts)
            print(f"Verified offline: the statement and {len(args.artefacts)} artefact(s).")
        else:
            for artefact, reason in zip(
                args.artefacts,
                expect_failure(cosign, args.case, args.keys, args.artefacts),
                strict=True,
            ):
                print(f"{args.case} ({artefact.name}): refused as expected ({reason}).")
    except (SigningError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
