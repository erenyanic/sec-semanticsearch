"""
Throwaway PostgreSQL databases for the tests (WI-0.5, WI-1.1, WI-1.2, D109).

Databases are made and dropped with the PostgreSQL client tools
(``createdb``, ``dropdb``). ``RoleDatabase`` adds the product's three roles
under throwaway names: roles belong to the whole server, so a test never
touches the real ones, or their passwords, on a server that has them.

Connection details come from libpq's own variables (``PGHOST``,
``PGPORT``, ``PGUSER``, ``PGPASSWORD``), which the client tools read
themselves. The password never appears in the DSN this module returns.

Without a reachable server the tests that need the database are skipped
locally. In CI, ``TEST_POSTGRES_REQUIRED=1`` turns the missing service
into a failure: a skipped database test would report success while the
database is database is broken (S-3.9).

The fault tests stop the server itself (WI-1.5): ``TEST_POSTGRES_CONTAINER``
names its container, ``TEST_CONTAINER_ENGINE`` the engine (``docker``).
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

import psycopg
import pytest
from psycopg import sql

from sec_semantic_search.config import get_settings
from sec_semantic_search.config.settings import DatabaseSettings
from sec_semantic_search.database import migrate
from sec_semantic_search.database import postgres as product
from sec_semantic_search.database.postgres import ConnectionTarget, Roles, apply_roles
from sec_semantic_search.database.schema import LOCK_KEY, Migration, apply_migrations

#: Set to "1" in CI: a missing PostgreSQL service fails instead of skipping.
REQUIRED_VARIABLE = "TEST_POSTGRES_REQUIRED"

#: The PostgreSQL major CI's job is named after, so a job on the wrong server fails.
MAJOR_VARIABLE = "TEST_POSTGRES_MAJOR"

#: The container the server runs in, for the tests that stop it. CI sets it.
CONTAINER_VARIABLE = "TEST_POSTGRES_CONTAINER"

#: The engine that runs it, when it is not Docker ("podman").
ENGINE_VARIABLE = "TEST_CONTAINER_ENGINE"

#: The majors the product supports and CI tests (D55).
SUPPORTED_MAJORS = ("18", "19")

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


def _roles_for(database: str) -> Roles:
    return Roles(f"{database}_owner", f"{database}_app", f"{database}_maintenance")


@dataclass
class RoleDatabase:
    """A throwaway database with the three roles; ``migrate()`` adds the schema."""

    name: str
    roles: Roles = field(init=False)
    passwords: dict[str, str] = field(init=False)

    def __post_init__(self) -> None:
        self.roles = _roles_for(self.name)
        self.passwords = {role: secrets.token_hex(16) for role in self.role_names}

    @property
    def role_names(self) -> tuple[str, str, str]:
        return (self.roles.owner, self.roles.app, self.roles.maintenance)

    def superuser(self) -> psycopg.Connection:
        """Connect as the test server's superuser (libpq's own variables)."""
        return psycopg.connect(dsn(self.name, os.environ), autocommit=True)

    def apply(self) -> None:
        """The db-roles job: the role script, as the superuser."""
        with self.superuser() as conn:
            apply_roles(conn, self.roles, self.passwords)

    def owner(self) -> psycopg.Connection:
        """Connect as the owner role, as the migrate job does."""
        return psycopg.connect(**self.target(self.roles.owner).parameters())

    def migrate(self, migrations: Sequence[Migration] | None = None) -> list[Migration]:
        """The migrate job: the migration files, as the owner.

        Without ``migrations``, the files this release ships.
        """
        with self.owner() as conn:
            return apply_migrations(conn, self.roles, migrations)

    def target(self, role: str) -> ConnectionTarget:
        return ConnectionTarget(
            host=os.environ.get("PGHOST", "localhost"),
            port=int(os.environ.get("PGPORT", "5432")),
            database=self.name,
            user=role,
            password=self.passwords[role],
            application_name="sec-test",
        )

    def drop(self) -> None:
        """Drop the database, then the roles it depended on."""
        drop_database(self.name)
        with psycopg.connect(dsn("postgres", os.environ), autocommit=True) as conn:
            for role in self.role_names:
                conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def lock_waiters(database: RoleDatabase) -> int:
    """How many sessions wait for the migration runner's lock in ``database``."""
    with database.superuser() as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
            " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            # A bigint key: high half in classid, low half in objid, objsubid 1.
            " AND classid::bigint = %s AND objid::bigint = %s AND objsubid = 1",
            [(LOCK_KEY >> 32) & 0xFFFFFFFF, LOCK_KEY & 0xFFFFFFFF],
        ).fetchone()
    return int(row[0]) if row else 0


def until(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    """Poll ``condition`` until it holds or ``timeout`` seconds pass."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def point_settings_at(
    database: RoleDatabase, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> DatabaseSettings:
    """Point the settings and the role names at ``database``; secrets as files in ``folder``."""
    settings = get_settings().database
    target = database.target(database.roles.app)
    monkeypatch.setattr(product, "ROLES", database.roles)
    monkeypatch.setattr(migrate, "ROLES", database.roles)
    values = {"host": target.host, "port": target.port, "name": target.database}
    for role, field_name in (
        (database.roles.owner, "owner_password_file"),
        (database.roles.app, "password_file"),
        (database.roles.maintenance, "maintenance_password_file"),
    ):
        path = folder / field_name
        path.write_text(database.passwords[role])
        values[field_name] = str(path)
    for field_name, value in values.items():
        monkeypatch.setattr(settings, field_name, value)
    point_column_key_at(folder, monkeypatch)
    return settings


def point_column_key_at(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A new column master key in ``folder``, which the API needs to start (D61)."""
    path = folder / "column_master_key"
    path.write_text(secrets.token_hex(32))
    for field_name, value in (("source", "file"), ("file", str(path)), ("id", None)):
        monkeypatch.setattr(get_settings().column_key, field_name, value)
    return path


#: A name that no real lookup resolves (RFC 6761).
HOST_NAME = "postgres.test"


class HostNames:
    """What ``HOST_NAME`` resolves to: the test server, or nothing for 40 s.

    The second is what Podman does with a stopped container's name.
    """

    def __init__(self) -> None:
        self.hangs = False
        self.lookups = 0
        self.ended = threading.Event()


@contextmanager
def host_names(real_host: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[HostNames]:
    """Answer lookups of ``HOST_NAME`` in this process; others go through."""
    names = HostNames()
    lookup = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host != HOST_NAME:
            return lookup(host, port, *args, **kwargs)
        names.lookups += 1
        if names.hangs:
            names.ended.wait(40)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return lookup(real_host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    try:
        yield names
    finally:
        names.ended.set()


@dataclass(frozen=True)
class ServerContainer:
    """The container the test server runs in, to stop and to freeze it."""

    engine: str
    name: str

    def run(self, *command: str) -> None:
        subprocess.run(
            [self.engine, *command, self.name],
            capture_output=True,
            timeout=_TIMEOUT_SECONDS,
            check=True,
        )

    def wait_until_ready(self, timeout: float = 60.0) -> None:
        """Return once the server accepts a connection."""

        def accepts() -> bool:
            try:
                psycopg.connect(dsn("postgres", os.environ), connect_timeout=2).close()
            except psycopg.OperationalError:
                return False
            return True

        if not until(accepts, timeout):
            raise RuntimeError("the test server did not come back")


def server_container(env: Mapping[str, str]) -> ServerContainer:
    """The server's container; skip, or fail when required, if it is not named."""
    name = env.get(CONTAINER_VARIABLE)
    if not name:
        unavailable(f"{CONTAINER_VARIABLE} does not name its container", env)
    return ServerContainer(env.get(ENGINE_VARIABLE) or "docker", name)
