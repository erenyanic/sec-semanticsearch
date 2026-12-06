"""
A throwaway PostgreSQL database per test session (WI-0.5, D109).

Nothing uses it yet; step 1 moves the registry onto it. The database is
made and dropped with the PostgreSQL client tools (``createdb``,
``dropdb``), so no Python driver is chosen before WI-1.1 picks one.

Connection details come from libpq's own variables (``PGHOST``,
``PGPORT``, ``PGUSER``, ``PGPASSWORD``), which the client tools read
themselves. The password never appears in the DSN this module returns.

Without a reachable server the tests that need the database are skipped
locally. In CI, ``TEST_POSTGRES_REQUIRED=1`` turns the missing service
into a failure: a skipped database test would report success while the
database is broken (S-3.9).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Mapping
from typing import NoReturn

import pytest

#: Set to "1" in CI: a missing PostgreSQL service fails instead of skipping.
REQUIRED_VARIABLE = "TEST_POSTGRES_REQUIRED"

#: Every throwaway database starts with this, so a leftover one is recognisable.
NAME_PREFIX = "sec_test_"

_TIMEOUT_SECONDS = 30


def required(env: Mapping[str, str]) -> bool:
    """Whether a missing PostgreSQL service must fail the run."""
    return env.get(REQUIRED_VARIABLE) == "1"


def unavailable(reason: str, env: Mapping[str, str]) -> NoReturn:
    """Fail when the service is required, otherwise skip."""
    if required(env):
        pytest.fail(f"PostgreSQL is required ({REQUIRED_VARIABLE}=1) but unavailable: {reason}")
    pytest.skip(f"PostgreSQL unavailable: {reason}")


def new_database_name() -> str:
    """A fresh name; only hex digits follow the prefix, so it needs no quoting."""
    return f"{NAME_PREFIX}{uuid.uuid4().hex[:16]}"


def dsn(name: str, env: Mapping[str, str]) -> str:
    """A libpq keyword DSN for ``name``, without the password."""
    parts = [f"dbname={name}"]
    for key, variable in (("host", "PGHOST"), ("port", "PGPORT"), ("user", "PGUSER")):
        if env.get(variable):
            parts.append(f"{key}={env[variable]}")
    return " ".join(parts)


def _run(tool: str, args: list[str], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    path = shutil.which(tool, path=env.get("PATH"))
    if path is None:
        raise FileNotFoundError(f"{tool} not found on PATH")
    return subprocess.run(
        [path, *args],
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_SECONDS,
        check=False,
    )


def create_database(env: Mapping[str, str] | None = None) -> str:
    """Create a throwaway database and return its name.

    Calls :func:`unavailable` (skip, or fail when required) if the client
    tools are missing or the server refuses.
    """
    env = dict(os.environ if env is None else env)
    name = new_database_name()
    try:
        result = _run("createdb", ["--no-password", name], env)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        unavailable(str(exc), env)
    if result.returncode != 0:
        unavailable(result.stderr.strip() or f"createdb exited {result.returncode}", env)
    return name


def drop_database(name: str, env: Mapping[str, str] | None = None) -> None:
    """Drop ``name``; ``--force`` ends sessions a test left open."""
    if not name.startswith(NAME_PREFIX):
        raise ValueError(f"refusing to drop {name!r}: not a throwaway test database")
    env = dict(os.environ if env is None else env)
    result = _run("dropdb", ["--no-password", "--if-exists", "--force", name], env)
    if result.returncode != 0:
        raise RuntimeError(f"dropdb failed for {name}: {result.stderr.strip()}")
