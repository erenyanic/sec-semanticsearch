#!/usr/bin/env python3
"""
Check the built API image and the running Compose stack (D46, D5, D69).

The other tests read the Dockerfile and the Compose file as text. This one
looks at what they produced: CI's end-to-end job runs it on the stack it has
just built.

Usage (the stack is up; Compose finds it through its own variables, such as
COMPOSE_FILE and COMPOSE_PROJECT_NAME):
    python scripts/check_image.py

What it checks:
- the API image holds exactly the packages of uv.lock's runtime set, and
  this checkout's source, file by file;
- it holds no compiler, installer, build backend or test tool, and no token
  or .env file;
- the API runs as ``app`` with no capability;
- each container has only its own secret files, and no secret is in a
  container's log or configuration, or in an image's history or
  configuration;
- the API refuses to start without its password file or its column key, on a
  database that was never migrated, and as a role with schema rights.

The refusals run in one-off containers against a throwaway database, which
is dropped again; the stack's own database and roles are not touched. A
finding names the secret file, never its content.

Needs the locked environment (``packaging``), uv and the ``docker`` command.
Exit codes: 0 nothing found; 1 a check failed; 2 a check could not run.
"""

import hashlib
import json
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "sec_semantic_search"
PROJECT = "sec-semantic-search"

#: The secret files each container gets, and no other container gets any.
SECRETS: Mapping[str, frozenset[str]] = {
    "postgres": frozenset({"postgres_superuser_password"}),
    "db-roles": frozenset(
        {
            "postgres_superuser_password",
            "db_owner_password",
            "db_app_password",
            "db_maintenance_password",
        }
    ),
    "migrate": frozenset({"db_owner_password"}),
    "api": frozenset({"db_app_password", "column_master_key"}),
}

#: What only a build or a test needs.
TOOLS = (
    "gcc", "g++", "cc", "c++", "cpp", "ld", "make", "cmake", "cargo",
    "uv", "uvx", "hatchling", "pytest", "ruff", "mypy",
)  # fmt: skip

#: File names that would carry a credential into the image.
CREDENTIAL_FILES = ("hf_token", ".env")

THROWAWAY_DATABASE = "sec_semantic_image_check"
THROWAWAY_CONTAINER = "sec-semantic-image-check"

TIMEOUT_SECONDS = 90

#: Runs inside the API container and prints what the checks read, as JSON.
PROBE = """
import hashlib, importlib.metadata, importlib.util, json, os, platform, pwd, shutil, sys
from pathlib import Path

tools, names = json.loads(sys.argv[1]), json.loads(sys.argv[2])
root = Path(importlib.util.find_spec(sys.argv[3]).origin).parent
files = {}
for path in root.rglob("*"):
    if path.is_file() and "__pycache__" not in path.parts:
        files[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
found = []
for folder, folders, entries in os.walk("/"):
    folders[:] = [
        name for name in folders
        if os.path.join(folder, name) not in ("/proc", "/sys", "/dev", "/run/secrets")
    ]
    found += [os.path.join(folder, name) for name in entries if name in names]
status = dict(
    line.split(":", 1) for line in Path("/proc/1/status").read_text().splitlines()
)
version = platform.python_version()
print(json.dumps({
    "packages": [[d.metadata["Name"], d.version] for d in importlib.metadata.distributions()],
    "markers": {
        "python_version": ".".join(version.split(".")[:2]),
        "python_full_version": version,
        "implementation_version": version,
        "os_name": os.name,
        "sys_platform": sys.platform,
        "platform_machine": platform.machine(),
        "platform_system": platform.system(),
    },
    "files": files,
    "tools": [tool for tool in tools if shutil.which(tool, path=os.environ["PATH"] + ":/usr/bin:/bin")],
    "credentials": sorted(found),
    "app_uid": pwd.getpwnam("app").pw_uid,
    "uids": status["Uid"].split(),
    "capabilities": {name: status[name].strip() for name in ("CapEff", "CapPrm", "CapInh", "CapAmb")},
}))
"""


class CheckError(Exception):
    """A check could not run."""


class TimedOut(CheckError):
    """A command was still running at its limit."""


# ── What is wrong (no container needed) ──────────────────────────────


def locked_packages(requirements: str, markers: Mapping[str, str]) -> set[tuple[str, str]]:
    """The packages of an exported lock that apply on the image's platform."""
    locked = set()
    for line in requirements.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate(dict(markers)):
            continue
        pins = [s.version for s in requirement.specifier if s.operator == "=="]
        if len(pins) != 1:
            raise CheckError(f"{requirement.name} is not pinned in the exported lock")
        locked.add((canonicalize_name(requirement.name), pins[0]))
    return locked


def package_problems(
    installed: Iterable[tuple[str, str]], locked: set[tuple[str, str]]
) -> list[str]:
    found = {(canonicalize_name(name), version) for name, version in installed}
    ours = {entry for entry in found if entry[0] == PROJECT}
    problems = [] if len(ours) == 1 else [f"the image does not hold exactly one {PROJECT}"]
    if not locked:
        problems.append("the lock names no package")
    problems += [
        f"{n} {v} is in the image, not in the lock" for n, v in sorted(found - ours - locked)
    ]
    problems += [f"{n} {v} is in the lock, not in the image" for n, v in sorted(locked - found)]
    return problems


def source_files(package: Path) -> dict[str, str]:
    return {
        str(path.relative_to(package)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in package.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


def source_problems(packaged: Mapping[str, str], checkout: Mapping[str, str]) -> list[str]:
    if not checkout:
        return ["the checkout holds no source"]
    return [
        f"{name} differs between the image and the checkout"
        for name in sorted(packaged.keys() | checkout.keys())
        if packaged.get(name) != checkout.get(name)
    ]


def content_problems(probe: Mapping[str, Any]) -> list[str]:
    """Tools, credential files and the rights of the API's process."""
    problems = [f"the image holds {tool}" for tool in probe["tools"]]
    problems += [f"the image holds the file {path}" for path in probe["credentials"]]
    if probe["app_uid"] == 0 or {int(uid) for uid in probe["uids"]} != {probe["app_uid"]}:
        problems.append("the API does not run as app")
    problems += [
        f"the API's process has capabilities ({name})"
        for name, value in probe["capabilities"].items()
        if int(value, 16) != 0
    ]
    return problems


def secret_problems(mounted: Mapping[str, Iterable[str]]) -> list[str]:
    """``mounted``: the files below /run/secrets of each service's container."""
    problems = [f"{name} has no container" for name in sorted(SECRETS.keys() - mounted.keys())]
    for service, files in sorted(mounted.items()):
        expected = SECRETS.get(service, frozenset())
        problems += [f"{service} gets {name}" for name in sorted(set(files) - expected)]
        problems += [f"{service} does not get {name}" for name in sorted(expected - set(files))]
    return problems


def leak_problems(places: Mapping[str, str], passwords: Mapping[str, str]) -> list[str]:
    """Which password is in which text; the password itself is never named."""
    if not passwords or not all(passwords.values()):
        return ["a password file is missing or empty, so no leak could be found"]
    return [
        f"{name} is in {place}"
        for place, text in sorted(places.items())
        for name, password in sorted(passwords.items())
        if password in text
    ]


def refusal_problem(case: str, exit_code: int, output: str, reason: str) -> list[str]:
    if exit_code == 0:
        return [f"the API starts {case}"]
    if reason not in output:
        return [f"the API stops {case}, but not for that reason"]
    return []


# ── Reading the stack ────────────────────────────────────────────────


def _run(*command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TimedOut(f"{' '.join(command[:3])} took over {TIMEOUT_SECONDS} s") from None
    except OSError as exc:
        raise CheckError(f"{' '.join(command[:3])}: {type(exc).__name__}") from None
    if check and result.returncode != 0:
        # Only the last line: a command's output could hold anything.
        last = (result.stderr.strip().splitlines() or ["no message"])[-1]
        raise CheckError(f"{' '.join(command[:3])} exited {result.returncode}: {last}")
    return result


def containers() -> dict[str, str]:
    """Each service's container ID, the finished jobs' included."""
    services = _run("docker", "compose", "config", "--services").stdout.split()
    found = {}
    for service in services:
        ids = _run("docker", "compose", "ps", "--all", "--quiet", service).stdout.split()
        if len(ids) != 1:
            raise CheckError(f"{service} has {len(ids)} containers; start the stack first")
        found[service] = ids[0]
    return found


def check_contents(api: str) -> list[str]:
    arguments = (json.dumps(TOOLS), json.dumps(CREDENTIAL_FILES), PACKAGE)
    probe = json.loads(_run("docker", "exec", api, "python", "-c", PROBE, *arguments).stdout)
    export = ("uv", "export", "--quiet", "--locked", "--no-default-groups", "--no-dev")
    exported = _run(*export, "--no-emit-project", "--no-hashes", "--no-annotate").stdout
    return [
        *package_problems(probe["packages"], locked_packages(exported, probe["markers"])),
        *source_problems(probe["files"], source_files(PROJECT_ROOT / "src" / PACKAGE)),
        *content_problems(probe),
    ]


def check_secrets(stack: Mapping[str, str]) -> list[str]:
    mounted, places = {}, {}
    for service, container in stack.items():
        text = _run("docker", "inspect", container).stdout
        details = json.loads(text)[0]
        mounted[service] = [
            mount["Destination"].removeprefix("/run/secrets/")
            for mount in details.get("Mounts", [])
            if mount["Destination"].startswith("/run/secrets/")
        ]
        log = _run("docker", "logs", container)
        image = details["Image"]
        places[f"the log of {service}"] = log.stdout + log.stderr
        places[f"the configuration of {service}"] = text
        places[f"the image of {service}"] = (
            _run("docker", "image", "inspect", image).stdout
            + _run("docker", "history", "--no-trunc", image).stdout
        )
    files = {name for names in SECRETS.values() for name in names}
    passwords = {}
    for name in files:
        try:
            passwords[name] = (PROJECT_ROOT / "secrets" / name).read_text().strip()
        except OSError:
            passwords[name] = ""
    return [*secret_problems(mounted), *leak_problems(places, passwords)]


def _start_refused(case: str, reason: str, **environment: str) -> list[str]:
    # A folder of its own: an API that starts after all must not open the
    # running one's ChromaDB files.
    environment["DB_CHROMA_PATH"] = "/app/data/image_check"
    options = [part for item in environment.items() for part in ("--env", "=".join(item))]
    command = ("docker", "compose", "run", "--rm", "--no-deps", "--no-TTY")
    try:
        result = _run(*command, "--name", THROWAWAY_CONTAINER, *options, "api", check=False)
    except TimedOut:  # it runs, so it did not refuse
        _run("docker", "rm", "--force", THROWAWAY_CONTAINER)
        return refusal_problem(case, 0, "", reason)
    return refusal_problem(case, result.returncode, result.stdout + result.stderr, reason)


def check_refusals(postgres: str) -> list[str]:
    def sql(statement: str, database: str = "postgres") -> None:
        psql = ("psql", "-v", "ON_ERROR_STOP=1", "-qU", "postgres", "-d", database)
        _run("docker", "exec", postgres, *psql, "-c", statement)

    drop = f"DROP DATABASE IF EXISTS {THROWAWAY_DATABASE} WITH (FORCE)"
    problems = _start_refused(
        "without its password file",
        "DB_PASSWORD_FILE names a file that cannot be read",
        DB_PASSWORD_FILE="/run/secrets/missing",
    )
    problems += _start_refused(
        "without its column key",
        "COLUMN_KEY_FILE names a file that cannot be read",
        COLUMN_KEY_FILE="/run/secrets/missing",
    )
    sql(drop)
    sql(f"CREATE DATABASE {THROWAWAY_DATABASE}")
    try:
        problems += _start_refused(
            "on a database that was never migrated",
            "The database has no schema version",
            DB_NAME=THROWAWAY_DATABASE,
        )
        sql("GRANT CREATE ON SCHEMA public TO sec_semantic_app", THROWAWAY_DATABASE)
        problems += _start_refused(
            "as a role with schema rights",
            "The PostgreSQL role has administrative or schema rights",
            DB_NAME=THROWAWAY_DATABASE,
        )
    finally:
        sql(drop)
    return problems


def main() -> int:
    try:
        stack = containers()
        checks = {
            "contents": check_contents(stack["api"]),
            "passwords": check_secrets(stack),
            "refusals": check_refusals(stack["postgres"]),
        }
    except CheckError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    problems = [f"{name}: {problem}" for name, found in checks.items() for problem in found]
    for problem in problems:
        print(f"ERROR: {problem}", file=sys.stderr)
    if not problems:
        print(f"OK: the API image and {len(stack)} containers ({', '.join(checks)})")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
