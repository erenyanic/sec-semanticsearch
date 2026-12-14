"""Tests for ``scripts/create_secrets.py``: PostgreSQL's passwords as files (D5)."""

import importlib.util
import stat
import subprocess
from pathlib import Path

import pytest

from tests.helpers import load_compose

PROJECT_ROOT = Path(__file__).resolve().parents[2]

pytestmark = [pytest.mark.security, pytest.mark.decision("D5")]


@pytest.fixture(scope="module")
def script():
    path = PROJECT_ROOT / "scripts" / "create_secrets.py"
    spec = importlib.util.spec_from_file_location("create_secrets", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_makes_every_file_compose_mounts(script, tmp_path):
    compose = load_compose((PROJECT_ROOT / "docker-compose.yml").read_text())
    directory = tmp_path / "secrets"
    assert script.create_secrets(directory) == list(script.NAMES)
    assert {path.name for path in directory.iterdir()} == set(compose["secrets"])


def test_passwords_are_long_and_different(script, tmp_path):
    script.create_secrets(tmp_path / "secrets")
    values = {path.read_text() for path in (tmp_path / "secrets").iterdir()}
    assert len(values) == len(script.NAMES)
    assert all(len(bytes.fromhex(value)) == 32 for value in values)


def test_the_folder_is_private_and_the_files_read_only(script, tmp_path):
    """Containers read the files as another user; the folder keeps the host out."""
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o755)
    script.create_secrets(directory)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in directory.iterdir()} == {0o444}


def test_never_replaces_a_password(script, tmp_path):
    """A new value would lock the stack out of its own database."""
    directory = tmp_path / "secrets"
    directory.mkdir()
    (directory / "db_app_password").write_text("mine")
    assert "db_app_password" not in script.create_secrets(directory)
    assert (directory / "db_app_password").read_text() == "mine"
    assert script.create_secrets(directory) == []


def test_prints_no_password(script, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(script, "SECRETS_DIR", tmp_path / "secrets")
    assert script.main() == 0
    output = capsys.readouterr().out
    assert "created  secrets/db_app_password" in output
    for path in (tmp_path / "secrets").iterdir():
        assert path.read_text() not in output


def test_neither_git_nor_the_image_build_gets_them(script):
    path = f"{script.SECRETS_DIR.relative_to(PROJECT_ROOT)}/{script.NAMES[0]}"
    ignored = subprocess.run(["git", "check-ignore", "-q", path], cwd=PROJECT_ROOT, check=False)
    assert ignored.returncode == 0
    assert "secrets/" in (PROJECT_ROOT / ".dockerignore").read_text().splitlines()
