"""
Tests for ``scripts/ci_signing.py``, the test-key signing chain (D112, WI-0.8).

The cryptography itself is cosign's and runs in CI's `test-signing` job, with
both negative tests (a tampered artefact, a statement signed by another root).
These tests check the script's own logic with a fake cosign whose "signature"
binds a key's identity to the signed bytes' digest: which key verifies what,
what the statement must say, how a refusal is told apart from a setup error,
and that every call is offline by construction.
"""

import base64
import datetime as dt
import hashlib
import importlib.util
import json
import secrets
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "ci_signing", PROJECT_ROOT / "scripts" / "ci_signing.py"
)
ci_signing = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_signing)

pytestmark = pytest.mark.decision("D112")


def _pem(body: bytes) -> str:
    return (
        f"-----BEGIN PUBLIC KEY-----\n{base64.b64encode(body).decode()}\n-----END PUBLIC KEY-----\n"
    )


def _key_id(public_pem: str) -> str:
    return hashlib.sha256(public_pem.encode()).hexdigest()


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


class FakeCosign:
    """Stands in for the cosign binary; records every call."""

    def __init__(self, fail_with: str | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.verified_with: list[tuple[str, str]] = []  # (key content, blob name)
        self.fail_with = fail_with

    def __call__(self, argv, env):
        argv = list(argv)
        self.calls.append((argv, dict(env)))
        command = argv[1]
        if self.fail_with is not None:
            return subprocess.CompletedProcess(argv, 1, "", self.fail_with)
        if command == "generate-key-pair":
            prefix = Path(_flag(argv, "--output-key-prefix"))
            public = _pem(secrets.token_bytes(32))
            prefix.with_suffix(".pub").write_text(public)
            prefix.with_suffix(".key").write_text(_key_id(public))
        elif command == "sign-blob":
            blob = Path(argv[-1])
            bundle = {
                "key": Path(_flag(argv, "--key")).read_text(),
                "digest": hashlib.sha256(blob.read_bytes()).hexdigest(),
            }
            Path(_flag(argv, "--bundle")).write_text(json.dumps(bundle))
        elif command == "verify-blob":
            bundle_file = Path(_flag(argv, "--bundle"))
            if not bundle_file.exists():
                return subprocess.CompletedProcess(argv, 1, "", "Error: open bundle: no such file")
            bundle = json.loads(bundle_file.read_text())
            key_content = Path(_flag(argv, "--key")).read_text()
            self.verified_with.append((key_content, Path(argv[-1]).name))
            key = _key_id(key_content)
            digest = hashlib.sha256(Path(argv[-1]).read_bytes()).hexdigest()
            if bundle != {"key": key, "digest": digest}:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    "",
                    "Error: failed to verify signature: could not verify message: invalid signature",
                )
        return subprocess.CompletedProcess(argv, 0, "", "")

    def commands(self, name: str) -> list[list[str]]:
        return [argv for argv, _env in self.calls if argv[1] == name]


@pytest.fixture
def fake() -> FakeCosign:
    return FakeCosign()


@pytest.fixture
def cosign(fake):
    return ci_signing.Cosign(Path("/opt/cosign"), runner=fake)


@pytest.fixture
def artefacts(tmp_path) -> list[Path]:
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    wheel = outputs / "pkg-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel bytes " * 64)
    frontend = outputs / "frontend-build.tar.gz"
    frontend.write_bytes(b"frontend bytes " * 64)
    return [wheel, frontend]


@pytest.fixture
def signed(cosign, tmp_path, artefacts) -> Path:
    keys = tmp_path / "test-keys"
    ci_signing.sign(cosign, keys, artefacts)
    return keys


def _verify(cosign, keys: Path, artefacts: list[Path]) -> None:
    ci_signing.verify(cosign, keys / "root.pub", keys / "statement.json", artefacts)


def _statement(**changes) -> bytes:
    statement = ci_signing.build_statement(_pem(b"release key"), dt.date(2026, 12, 1))
    statement.update(changes)
    return json.dumps(statement).encode()


TODAY = dt.date(2026, 12, 10)


class TestTheChain:
    def test_signed_outputs_verify(self, cosign, signed, artefacts):
        _verify(cosign, signed, artefacts)

    @pytest.mark.security
    def test_only_public_material_is_left(self, signed):
        """Both private keys go once signing ends; the verifier needs nothing secret."""
        assert sorted(path.name for path in signed.iterdir()) == [
            "root.pub",
            "statement.json",
            "statement.json.sigstore.json",
        ]

    @pytest.mark.security
    def test_private_keys_are_deleted_when_signing_fails(self, tmp_path, artefacts):
        class FailsOnArtefact(FakeCosign):
            def __call__(self, argv, env):
                if argv[1] == "sign-blob" and argv[-1].endswith(".whl"):
                    return subprocess.CompletedProcess(argv, 1, "", "Error: disk full")
                return super().__call__(argv, env)

        keys = tmp_path / "test-keys"
        with pytest.raises(ci_signing.SigningError):
            ci_signing.sign(ci_signing.Cosign(Path("cosign"), FailsOnArtefact()), keys, artefacts)
        assert not list(keys.glob("*.key"))

    def test_refuses_an_existing_keys_folder(self, cosign, tmp_path, artefacts):
        """Fresh keys every run: a folder left from earlier is never reused."""
        keys = tmp_path / "test-keys"
        keys.mkdir()
        with pytest.raises(FileExistsError):
            ci_signing.sign(cosign, keys, artefacts)

    def test_statement_names_the_product_and_the_release_key(self, fake, signed):
        statement = json.loads((signed / "statement.json").read_text())
        assert statement["type"] == "release-key-statement"
        assert statement["product"] == "sec-semanticsearch"
        release_key_signs = fake.commands("sign-blob")[1:]
        assert release_key_signs, "the artefacts must be signed"
        # The release key that signed the artefacts is the one in the statement.
        assert {_flag(argv, "--key") for argv in release_key_signs} == {str(signed / "release.key")}
        assert statement["release_key"].startswith("-----BEGIN PUBLIC KEY-----")

    @pytest.mark.security
    def test_root_signs_only_the_statement(self, fake, signed):
        root_signs = [
            argv for argv in fake.commands("sign-blob") if _flag(argv, "--key").endswith("root.key")
        ]
        assert [Path(argv[-1]).name for argv in root_signs] == ["statement.json"]

    @pytest.mark.security
    def test_artefacts_are_checked_against_the_stated_key_only(
        self, cosign, fake, signed, artefacts
    ):
        """A release.pub lying beside the statement is never read."""
        (signed / "release.pub").write_text(_pem(b"decoy"))
        _verify(cosign, signed, artefacts)
        stated = json.loads((signed / "statement.json").read_text())["release_key"]
        root = (signed / "root.pub").read_text()
        assert fake.verified_with == [
            (root, "statement.json"),
            *[(stated, artefact.name) for artefact in artefacts],
        ]

    def test_nothing_to_sign_or_verify(self, cosign, tmp_path):
        with pytest.raises(ci_signing.SigningError, match="nothing to sign"):
            ci_signing.sign(cosign, tmp_path / "keys", [])
        with pytest.raises(ci_signing.SigningError, match="nothing to verify"):
            ci_signing.verify(cosign, tmp_path / "root.pub", tmp_path / "statement.json", [])


class TestRefusals:
    @pytest.mark.security
    def test_a_tampered_artefact_is_refused(self, cosign, signed, artefacts):
        artefacts[1].write_bytes(artefacts[1].read_bytes() + b"x")
        with pytest.raises(ci_signing.ArtefactRejected):
            _verify(cosign, signed, artefacts)

    @pytest.mark.security
    def test_an_edited_statement_is_refused(self, cosign, signed, artefacts):
        statement = signed / "statement.json"
        statement.write_text(statement.read_text().replace("sec-semanticsearch", "other"))
        with pytest.raises(ci_signing.StatementRejected, match="not signed by the root"):
            _verify(cosign, signed, artefacts)

    @pytest.mark.security
    def test_a_statement_from_another_root_is_refused(self, cosign, signed, artefacts):
        (signed / "root.pub").write_text(_pem(b"another root"))
        with pytest.raises(ci_signing.StatementRejected, match="not signed by the root"):
            _verify(cosign, signed, artefacts)

    @pytest.mark.security
    def test_an_artefact_signed_by_another_release_key_is_refused(
        self, cosign, tmp_path, signed, artefacts
    ):
        """A second chain's signature does not pass under the first chain's statement."""
        other_outputs = tmp_path / "other"
        other_outputs.mkdir()
        copy = other_outputs / artefacts[0].name
        copy.write_bytes(artefacts[0].read_bytes())
        ci_signing.sign(cosign, tmp_path / "other-keys", [copy])
        with pytest.raises(ci_signing.ArtefactRejected):
            _verify(cosign, signed, [copy])

    def test_a_setup_problem_is_not_a_refusal(self, cosign, signed, artefacts):
        """A missing bundle is a SigningError, never mistaken for a rejected signature."""
        ci_signing.bundle_path(artefacts[0]).unlink()
        with pytest.raises(ci_signing.SigningError) as raised:
            _verify(cosign, signed, artefacts)
        assert not isinstance(
            raised.value, ci_signing.StatementRejected | ci_signing.ArtefactRejected
        )


class TestStatementContent:
    def test_a_good_statement_gives_its_release_key(self):
        assert ci_signing.release_key_from_statement(_statement(), TODAY) == _pem(b"release key")

    @pytest.mark.security
    @pytest.mark.parametrize(
        ("raw", "reason"),
        [
            (b"not json", "not JSON"),
            (b"[]", "not a JSON object"),
            (_statement(type="revocation"), "not a release-key statement"),
            (_statement(product="sec-generativesearch"), "not for sec-semanticsearch"),
            (_statement(release_key="not a key"), "no release public key"),
            (_statement(release_key=None), "no release public key"),
            (_statement(valid_from="soon"), "no valid_from date"),
            (_statement(valid_from="2026-12-11"), "not valid yet"),
        ],
        ids=[
            "not-json",
            "not-an-object",
            "wrong-type",
            "other-product",
            "bad-key",
            "no-key",
            "bad-date",
            "future-date",
        ],
    )
    def test_a_wrong_statement_is_refused(self, raw, reason):
        with pytest.raises(ci_signing.StatementRejected, match=reason):
            ci_signing.release_key_from_statement(raw, TODAY)

    @pytest.mark.security
    def test_content_is_checked_after_the_root_signature(self, cosign, fake, tmp_path, signed):
        """A root-signed statement for another product is refused on its content."""
        statement = signed / "statement.json"
        document = json.loads(statement.read_text())
        document["product"] = "sec-generativesearch"
        statement.write_text(json.dumps(document))
        # Re-sign it with the same root: the fake's root key is gone, so mint
        # a bundle the way the fake would for the root's public key.
        root_id = _key_id((signed / "root.pub").read_text())
        ci_signing.bundle_path(statement).write_text(
            json.dumps(
                {"key": root_id, "digest": hashlib.sha256(statement.read_bytes()).hexdigest()}
            )
        )
        with pytest.raises(ci_signing.StatementRejected, match="not for sec-semanticsearch"):
            ci_signing.verify(cosign, signed / "root.pub", statement, [tmp_path / "unused"])


class TestOffline:
    @pytest.mark.security
    def test_every_call_has_dead_proxies_and_no_inherited_cosign_settings(
        self, monkeypatch, fake, signed, cosign, artefacts
    ):
        monkeypatch.setenv("COSIGN_EXPERIMENTAL", "1")
        monkeypatch.setenv("SIGSTORE_REKOR_URL", "https://rekor.example")
        monkeypatch.setenv("no_proxy", "*")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
        already = len(fake.calls)
        _verify(cosign, signed, artefacts)
        assert len(fake.calls) > already
        for _argv, env in fake.calls[already:]:
            for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
                assert env[name] == "http://127.0.0.1:9"
            assert env["NO_PROXY"] == env["no_proxy"] == ""
            assert not any(key.startswith(("COSIGN_", "SIGSTORE_")) for key in env)

    @pytest.mark.security
    def test_the_password_reaches_only_key_operations(self, fake, signed):
        for argv, env in fake.calls:
            if argv[1] == "verify-blob":
                assert "COSIGN_PASSWORD" not in env
            else:
                assert env["COSIGN_PASSWORD"]

    @pytest.mark.security
    def test_signing_uses_no_service(self, fake, signed):
        """No transparency log, timestamp authority or certificate authority."""
        for argv in fake.commands("sign-blob"):
            assert "--signing-config" in argv
        config = ci_signing._OFFLINE_SIGNING_CONFIG
        for field in ("caUrls", "oidcUrls", "rekorTlogUrls", "tsaUrls"):
            assert config[field] == []

    @pytest.mark.security
    def test_verification_trusts_the_given_key_alone(self, fake, signed, cosign, artefacts):
        _verify(cosign, signed, artefacts)
        for argv in fake.commands("verify-blob"):
            assert "--insecure-ignore-tlog=true" in argv
            assert "--trusted-root" in argv
        root = ci_signing._EMPTY_TRUSTED_ROOT
        for field in ("tlogs", "certificateAuthorities", "ctlogs", "timestampAuthorities"):
            assert root[field] == []


ALL_CASES = ["tampered-artefact", "other-root", "unnamed-release-key", "altered-statement"]


class TestNegativeCases:
    """The four pipeline negatives pass only on the refusal they test, for every artefact."""

    def test_the_cases_are_the_four_pipeline_negatives(self):
        assert sorted(ci_signing.NEGATIVE_CASES) == sorted(ALL_CASES)

    @pytest.mark.security
    @pytest.mark.parametrize("case", ALL_CASES)
    def test_each_case_is_refused_for_every_artefact(self, cosign, signed, artefacts, case):
        reasons = ci_signing.expect_failure(cosign, case, signed, artefacts)
        assert len(reasons) == len(artefacts)

    @pytest.mark.security
    @pytest.mark.parametrize(
        ("case", "link"),
        [
            ("tampered-artefact", ci_signing.ArtefactRejected),
            ("other-root", ci_signing.StatementRejected),
            ("unnamed-release-key", ci_signing.ArtefactRejected),
            ("altered-statement", ci_signing.StatementRejected),
        ],
    )
    def test_each_case_is_refused_at_its_link(self, cosign, signed, artefacts, case, link):
        provoke, expected = ci_signing.NEGATIVE_CASES[case]
        assert expected is link
        with pytest.raises(link):
            provoke(cosign, signed, artefacts[0])

    @pytest.mark.security
    def test_the_altered_statement_is_otherwise_complete(self, cosign, fake, signed, artefacts):
        """The substitute key signed the artefact, so only the root's signature stops it.

        With the statement's root check skipped, the case would verify: the
        refusal must come from the root, not from a half-built forgery.
        """

        def verify_without_root_check(cosign_, root, statement, outputs):
            raw = statement.read_bytes()
            key = statement.parent / "stated.pub"
            key.write_text(ci_signing.release_key_from_statement(raw, ci_signing._today()))
            trusted_root = ci_signing._write_json(
                statement.parent / "trusted.json", ci_signing._EMPTY_TRUSTED_ROOT
            )
            for output in outputs:
                cosign_.verify(key, output, ci_signing.bundle_path(output), trusted_root)

        original = ci_signing.verify
        ci_signing.verify = verify_without_root_check
        try:
            with pytest.raises(ci_signing.SigningError, match="verification passed"):
                ci_signing.expect_failure(cosign, "altered-statement", signed, artefacts[:1])
        finally:
            ci_signing.verify = original

    @pytest.mark.security
    def test_the_cases_leave_the_real_files_alone(self, cosign, signed, artefacts):
        before = {path: path.read_bytes() for path in [*artefacts, *signed.iterdir()]}
        for case in ALL_CASES:
            ci_signing.expect_failure(cosign, case, signed, artefacts)
        assert {path: path.read_bytes() for path in before} == before
        assert sorted(path.name for path in signed.iterdir()) == [
            "root.pub",
            "statement.json",
            "statement.json.sigstore.json",
        ]
        _verify(cosign, signed, artefacts)

    @pytest.mark.security
    def test_a_case_that_verifies_fails(self, monkeypatch, cosign, signed, artefacts):
        monkeypatch.setitem(
            ci_signing.NEGATIVE_CASES,
            "tampered-artefact",
            (lambda c, k, a: None, ci_signing.ArtefactRejected),
        )
        with pytest.raises(ci_signing.SigningError, match="verification passed"):
            ci_signing.expect_failure(cosign, "tampered-artefact", signed, artefacts)

    @pytest.mark.security
    def test_one_artefact_that_verifies_fails_the_case(
        self, monkeypatch, cosign, signed, artefacts
    ):
        """Every artefact must be refused, not just one of them."""
        provoke, expected = ci_signing.NEGATIVE_CASES["tampered-artefact"]

        def only_the_first(c, k, artefact):
            if artefact == artefacts[0]:
                provoke(c, k, artefact)

        monkeypatch.setitem(
            ci_signing.NEGATIVE_CASES, "tampered-artefact", (only_the_first, expected)
        )
        with pytest.raises(ci_signing.SigningError, match="frontend-build.tar.gz"):
            ci_signing.expect_failure(cosign, "tampered-artefact", signed, artefacts)

    @pytest.mark.security
    def test_a_refusal_for_the_wrong_reason_fails(self, cosign, signed, artefacts):
        """Tampering must be caught on the artefact, not on a broken statement."""
        (signed / "root.pub").write_text(_pem(b"another root"))
        with pytest.raises(ci_signing.SigningError, match="wrong reason"):
            ci_signing.expect_failure(cosign, "tampered-artefact", signed, artefacts)

    @pytest.mark.security
    @pytest.mark.parametrize("case", ALL_CASES)
    def test_a_setup_error_fails(self, signed, artefacts, case):
        broken = ci_signing.Cosign(Path("cosign"), FakeCosign(fail_with="Error: unknown flag"))
        with pytest.raises(ci_signing.SigningError, match="wrong reason"):
            ci_signing.expect_failure(broken, case, signed, artefacts)

    def test_nothing_to_check(self, cosign, signed):
        with pytest.raises(ci_signing.SigningError, match="nothing to check"):
            ci_signing.expect_failure(cosign, "other-root", signed, [])


_IPV4_HEADER = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
)
_IPV4_ETH0 = "eth0\t00000000\t0102A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
_IPV6_LO = (
    "00000000000000000000000000000001 80 00000000000000000000000000000000 00 "
    "00000000000000000000000000000000 00000000 00000001 00000000 80200001       lo\n"
)
_IPV6_ETH0 = (
    "fe800000000000000000000000000000 40 00000000000000000000000000000000 00 "
    "00000000000000000000000000000000 00000100 00000001 00000000 00000001     eth0\n"
)


def _tables(tmp_path, ipv4: str, ipv6: str) -> tuple[Path, Path]:
    route, route6 = tmp_path / "route", tmp_path / "ipv6_route"
    route.write_text(ipv4)
    route6.write_text(ipv6)
    return route, route6


class TestNetworkIsolation:
    """Every command refuses to start while a network can be reached (fail closed)."""

    @pytest.mark.security
    @pytest.mark.parametrize(
        ("ipv4", "ipv6"),
        [("", ""), (_IPV4_HEADER, ""), (_IPV4_HEADER, _IPV6_LO)],
        ids=["empty", "header-only", "loopback-only"],
    )
    def test_an_isolated_namespace_is_accepted(self, tmp_path, ipv4, ipv6):
        ci_signing.refuse_if_online(_tables(tmp_path, ipv4, ipv6))

    @pytest.mark.security
    @pytest.mark.parametrize(
        ("ipv4", "ipv6"),
        [(_IPV4_HEADER + _IPV4_ETH0, ""), (_IPV4_HEADER, _IPV6_LO + _IPV6_ETH0)],
        ids=["ipv4-route", "ipv6-route"],
    )
    def test_any_route_off_loopback_is_refused(self, tmp_path, ipv4, ipv6):
        with pytest.raises(ci_signing.SigningError, match="network route exists \\(via eth0\\)"):
            ci_signing.refuse_if_online(_tables(tmp_path, ipv4, ipv6))

    @pytest.mark.security
    def test_unreadable_tables_are_refused(self, tmp_path):
        with pytest.raises(ci_signing.SigningError, match="cannot read the routing tables"):
            ci_signing.refuse_if_online((tmp_path / "missing", tmp_path / "missing6"))

    @pytest.mark.security
    @pytest.mark.parametrize("command", ["sign", "verify", "expect-failure"])
    def test_every_command_refuses_online_before_doing_anything(
        self, monkeypatch, tmp_path, artefacts, command
    ):
        fake = FakeCosign()
        monkeypatch.setattr(ci_signing, "_run_cosign", fake)
        monkeypatch.setattr(
            ci_signing, "ROUTE_TABLES", _tables(tmp_path, _IPV4_HEADER + _IPV4_ETH0, "")
        )
        keys = tmp_path / "keys"
        argv = [command, "--cosign", "cosign", "--keys", str(keys), str(artefacts[0])]
        if command == "expect-failure":
            argv.insert(1, "other-root")
        assert ci_signing.main(argv) == 1
        assert fake.calls == []
        assert not keys.exists()


class TestCommandLine:
    def test_exit_codes(self, monkeypatch, tmp_path, artefacts):
        monkeypatch.setattr(ci_signing, "_run_cosign", FakeCosign())
        monkeypatch.setattr(ci_signing, "ROUTE_TABLES", _tables(tmp_path, _IPV4_HEADER, _IPV6_LO))
        keys = str(tmp_path / "keys")
        names = [str(path) for path in artefacts]
        base = ["--cosign", "cosign", "--keys", keys]
        assert ci_signing.main(["sign", *base, *names]) == 0
        assert ci_signing.main(["verify", *base, *names]) == 0
        for case in ALL_CASES:
            assert ci_signing.main(["expect-failure", case, *base, *names]) == 0
        artefacts[0].write_bytes(b"changed")
        assert ci_signing.main(["verify", *base, *names]) == 1
