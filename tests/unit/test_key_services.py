"""
What can hold the column master key: one contract for all four (D61, D121).

The clouds' own clients run against a local HTTPS server that stands in for
the three services (``tests/key_services.py``). Real AWS and Azure
installations are gate E17, at step 7.
"""

import logging
import secrets
import socket

import pytest

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import ColumnKeyError
from sec_semantic_search.keys import open_key_service, services
from tests.key_services import (
    AZURE_KEY,
    KEY_IDS,
    OTHER_KEY_IDS,
    SERVICE_TEXT,
    fake_clouds,
)
from tests.postgres import point_column_key_at

pytestmark = [pytest.mark.security, pytest.mark.decision("D61", "D121")]

DATA_KEY = secrets.token_bytes(32)
CLOUDS = sorted(KEY_IDS)


@pytest.fixture(autouse=True)
def clouds(tmp_path, monkeypatch):
    with fake_clouds(tmp_path, monkeypatch) as state:
        yield state


@pytest.fixture
def choose(tmp_path, monkeypatch):
    """Set the settings to a source and open it, as the API's start does."""

    def open_source(source: str, *, other_key: bool = False) -> services.KeyService:
        path = tmp_path / "column_master_key"
        if other_key or not path.exists():
            point_column_key_at(tmp_path, monkeypatch)
        ids = OTHER_KEY_IDS if other_key else KEY_IDS
        monkeypatch.setattr(get_settings().column_key, "source", source)
        monkeypatch.setattr(get_settings().column_key, "id", ids.get(source))
        return open_key_service()

    return open_source


@pytest.mark.parametrize("source", ["file", *CLOUDS])
class TestTheContract:
    def test_it_unlocks_what_it_locked(self, choose, source):
        service = choose(source)
        assert service.source == source
        locked = service.lock(DATA_KEY, "purpose 1")
        assert DATA_KEY not in locked
        assert service.unlock(locked, "purpose 1") == DATA_KEY
        # A new start: nothing is kept in the first one.
        assert choose(source).unlock(locked, "purpose 1") == DATA_KEY

    def test_locking_twice_looks_different(self, choose, source):
        service = choose(source)
        assert service.lock(DATA_KEY, "purpose 1") != service.lock(DATA_KEY, "purpose 1")

    def test_another_purpose_is_refused(self, choose, source):
        service = choose(source)
        locked = service.lock(DATA_KEY, "purpose 1")
        with pytest.raises(ColumnKeyError):
            service.unlock(locked, "purpose 2")

    def test_another_master_key_is_refused(self, choose, source):
        locked = choose(source).lock(DATA_KEY, "purpose 1")
        with pytest.raises(ColumnKeyError):
            choose(source, other_key=True).unlock(locked, "purpose 1")

    @pytest.mark.parametrize("change", ["first", "last", "cut", "empty"])
    def test_a_changed_locked_key_is_refused(self, choose, source, change):
        service = choose(source)
        locked = service.lock(DATA_KEY, "purpose 1")
        changed = {
            "first": bytes([locked[0] ^ 1]) + locked[1:],
            "last": locked[:-1] + bytes([locked[-1] ^ 1]),
            "cut": locked[:40],
            "empty": b"",
        }[change]
        with pytest.raises(ColumnKeyError):
            service.unlock(changed, "purpose 1")

    def test_nothing_logs_the_data_key(self, choose, source, caplog):
        """Not even at DEBUG, where some of the clients log whole requests."""
        with caplog.at_level(logging.DEBUG):
            service = choose(source)
            service.unlock(service.lock(DATA_KEY, "purpose 1"), "purpose 1")
        import base64

        for form in (DATA_KEY.hex(), repr(DATA_KEY)[2:-1], base64.b64encode(DATA_KEY).decode()):
            assert form not in caplog.text


@pytest.mark.parametrize("source", CLOUDS)
class TestTheClouds:
    def test_a_new_version_of_the_master_key_still_unlocks(self, choose, clouds, source):
        """As when the service rotates its key on a schedule."""
        service = choose(source)
        old = service.lock(DATA_KEY, "purpose 1")
        clouds.new_version(KEY_IDS[source])
        new = service.lock(DATA_KEY, "purpose 1")
        assert service.unlock(old, "purpose 1") == service.unlock(new, "purpose 1") == DATA_KEY
        assert len(clouds.versions[KEY_IDS[source]]) == 2

    def test_a_refusal_shows_the_code_not_the_text(self, choose, clouds, source):
        service = choose(source)
        clouds.denied = True
        code = {"aws-kms": "AccessDeniedException"}.get(source, "403")
        with pytest.raises(ColumnKeyError, match=code) as raised:
            service.lock(DATA_KEY, "purpose 1")
        assert source in str(raised.value)
        assert SERVICE_TEXT not in str(raised.value)
        assert raised.value.__suppress_context__

    def test_an_unreachable_service_is_an_error_not_a_wait(
        self, choose, clouds, source, monkeypatch
    ):
        service = choose(source)

        def nothing(host, *_args, **_kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")

        monkeypatch.setattr(socket, "getaddrinfo", nothing)
        monkeypatch.setattr(services, "READ_TIMEOUT_SECONDS", 1)
        if source == "google-cloud-kms":  # its limits are fixed when it is made
            monkeypatch.setitem(service._limits, "retry", service._limits["retry"].with_timeout(1))
        with pytest.raises(ColumnKeyError, match=source):
            service.lock(DATA_KEY, "purpose 1")

    def test_a_server_that_is_not_the_service_is_refused(self, choose, clouds, source, monkeypatch):
        """Its certificate is not from an authority the machine trusts."""
        monkeypatch.delenv("REQUESTS_CA_BUNDLE")
        service = choose(source)
        if source == "google-cloud-kms":
            monkeypatch.setitem(service._limits, "retry", service._limits["retry"].with_timeout(1))
        with pytest.raises(ColumnKeyError, match=source):
            service.lock(DATA_KEY, "purpose 1")
        assert clouds.seen == []


class TestAzure:
    def test_the_database_cannot_name_another_vault(self, choose, clouds):
        """The locked key holds only a version; vault and key are the setting's."""
        service = choose("azure-key-vault")
        locked = service.lock(DATA_KEY, "purpose 1")
        assert b"vault" not in locked
        clouds.calls.clear()
        for start in (b"https://evil.vault.azure.net/keys", b"../../../keys/other/000000000000"):
            with pytest.raises(ColumnKeyError, match="did not lock this data key"):
                service.unlock(start[:32] + locked[32:], "purpose 1")
        assert clouds.calls == []

    def test_an_identity_that_may_not_read_the_key_says_so(self, choose, monkeypatch):
        service = choose("azure-key-vault")
        from azure.keyvault.keys.crypto import CryptographyClient, WrapResult

        def without_version(_client, algorithm, _key):
            return WrapResult(key_id=AZURE_KEY, algorithm=algorithm, encrypted_key=b"x")

        monkeypatch.setattr(CryptographyClient, "wrap_key", without_version)
        with pytest.raises(ColumnKeyError, match="key permission 'get'"):
            service.lock(DATA_KEY, "purpose 1")


@pytest.mark.decision("D5")
class TestTheFile:
    @pytest.mark.parametrize(
        "content",
        ["", "\n", "0f" * 31, "0f" * 33, "xy" * 32, "0f" * 16 + "\n" + "0f" * 16, "\u00e9" * 64],
    )
    def test_anything_but_a_256_bit_key_is_refused(self, choose, tmp_path, content):
        choose("file")
        (tmp_path / "column_master_key").write_text(content, encoding="utf-8")
        with pytest.raises(ColumnKeyError, match="COLUMN_KEY_FILE") as raised:
            open_key_service()
        shown = str(raised.value)
        assert str(tmp_path) not in shown
        assert not content.strip() or content.strip() not in shown

    def test_a_final_line_break_is_no_part_of_the_key(self, choose, tmp_path):
        locked = choose("file").lock(DATA_KEY, "purpose 1")
        path = tmp_path / "column_master_key"
        path.write_text(path.read_text() + "\n")
        assert open_key_service().unlock(locked, "purpose 1") == DATA_KEY

    @pytest.mark.parametrize("path", [None, "/nowhere/column_master_key"])
    def test_no_file_is_refused(self, choose, monkeypatch, path):
        choose("file")
        monkeypatch.setattr(get_settings().column_key, "file", path)
        with pytest.raises(ColumnKeyError, match="COLUMN_KEY_FILE") as raised:
            open_key_service()
        assert "nowhere" not in str(raised.value)
