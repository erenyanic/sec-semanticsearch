"""
The throwaway PostgreSQL database for tests (WI-0.5, D109).

CI runs the backend job once on PostgreSQL 18 and once on 19 (D55).
These tests check the session database itself, and the rule that a
missing server skips locally but fails in CI (S-3.9: a skipped database
test must not pass as green).
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from tests import postgres

pytestmark = pytest.mark.decision("D109")


def _psql(dsn: str, sql: str) -> str:
    psql = shutil.which("psql")
    assert psql is not None, "psql not found on PATH"
    result = subprocess.run(
        [psql, "--no-password", "-X", "-A", "-t", "-d", dsn, "-c", sql],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestSessionDatabase:
    @pytest.mark.decision("D55")
    def test_is_a_fresh_database_on_a_supported_major(self, postgres_database: str) -> None:
        """PostgreSQL 18 or 19; in CI, the one the job is named after."""
        name, version = _psql(
            postgres_database,
            "SELECT current_database(), current_setting('server_version_num')",
        ).split("|")
        assert re.fullmatch(rf"{postgres.NAME_PREFIX}[0-9a-f]{{16}}", name)
        major = str(int(version) // 10000)
        assert major in postgres.SUPPORTED_MAJORS
        assert major == os.environ.get(postgres.MAJOR_VARIABLE, major)

    def test_holds_no_tables(self, postgres_database: str) -> None:
        count = _psql(
            postgres_database,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'",
        )
        assert count == "0"


class TestAvailabilityRule:
    def test_missing_tools_skip_locally(self, tmp_path: Path) -> None:
        with pytest.raises(pytest.skip.Exception):
            postgres.create_database({"PATH": str(tmp_path)})

    def test_missing_tools_fail_when_required(self, tmp_path: Path) -> None:
        env = {"PATH": str(tmp_path), postgres.REQUIRED_VARIABLE: "1"}
        with pytest.raises(pytest.fail.Exception):
            postgres.create_database(env)

    def test_refused_connection_fails_when_required(self) -> None:
        env = {
            **os.environ,
            "PGHOST": "127.0.0.1",
            "PGPORT": str(_closed_port()),
            "PGUSER": "nobody",
            "PGCONNECT_TIMEOUT": "2",
            postgres.REQUIRED_VARIABLE: "1",
        }
        with pytest.raises(pytest.fail.Exception):
            postgres.create_database(env)

    @pytest.mark.parametrize("value", ["", "0", "true", "yes"])
    def test_only_the_value_1_requires_the_service(self, value: str) -> None:
        assert not postgres.required({postgres.REQUIRED_VARIABLE: value})
        assert postgres.required({postgres.REQUIRED_VARIABLE: "1"})

    def test_names_are_fresh_and_need_no_quoting(self) -> None:
        names = {postgres.new_database_name() for _ in range(50)}
        assert len(names) == 50
        for name in names:
            assert re.fullmatch(rf"{postgres.NAME_PREFIX}[0-9a-f]{{16}}", name)

    @pytest.mark.security
    def test_dsn_never_holds_the_password(self) -> None:
        env = {
            "PGHOST": "localhost",
            "PGPORT": "5432",
            "PGUSER": "postgres",
            "PGPASSWORD": "s3cret-value",
        }
        dsn = postgres.dsn("sec_test_0123456789abcdef", env)
        assert dsn == "dbname=sec_test_0123456789abcdef host=localhost port=5432 user=postgres"
        assert "s3cret-value" not in dsn
        assert "password" not in dsn

    @pytest.mark.parametrize("name", ["postgres", "template1", "sec_semantic", "test_sec_x"])
    def test_refuses_to_drop_a_database_it_did_not_make(self, name: str) -> None:
        with pytest.raises(ValueError, match="not a throwaway test database"):
            postgres.drop_database(name, {"PATH": ""})
