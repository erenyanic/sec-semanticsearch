"""
PostgreSQL in the Compose stack (D69, D5, D55; WI-1.1, WI-1.2).

Static checks of ``docker-compose.yml``: who can reach the database, which
container gets which password, and the start order. The ``end-to-end`` CI job
starts the stack for real.
"""

import copy
import re
from pathlib import Path

import pytest
import yaml

from sec_semantic_search.config.catalogue import BY_KEY
from sec_semantic_search.database.postgres import SUPERUSER
from tests.helpers import load_compose

PROJECT_ROOT = Path(__file__).resolve().parents[2]

SECRET_WORDS = re.compile(r"PASSWORD|PASSWD|PGPASS|COLUMN_KEY(?!_SOURCE|_ID)|MASTER_KEY", re.I)

#: The secret files each container gets, and no other container gets any.
SECRETS = {
    "postgres": {"postgres_superuser_password"},
    "db-roles": {
        "postgres_superuser_password",
        "db_owner_password",
        "db_app_password",
        "db_maintenance_password",
    },
    "migrate": {"db_owner_password"},
    "api": {"db_app_password", "column_master_key"},
}


@pytest.fixture(scope="module")
def compose() -> dict:
    return load_compose((PROJECT_ROOT / "docker-compose.yml").read_text())


def _environment(service: dict) -> dict[str, str]:
    return dict(item.split("=", 1) for item in service.get("environment", []))


def _networks(service: dict) -> set[str]:
    return set(service.get("networks", ["default"]))


def _problems(compose: dict) -> list[str]:
    """What is wrong with the database's isolation and its passwords."""
    problems = []
    services = compose["services"]
    postgres = services["postgres"]
    if "ports" in postgres or "network_mode" in postgres:
        problems.append("postgres is published")
    if _networks(postgres) != {"backend"}:
        problems.append("postgres is not only on the internal network")
    if (compose["networks"].get("backend") or {}).get("internal") is not True:
        problems.append("the backend network is not internal")
    if {n for n, s in services.items() if "backend" in _networks(s)} != {
        "postgres",
        "db-roles",
        "migrate",
        "api",
    }:
        problems.append("another container can reach postgres")
    # On Podman an internal network that comes up before any ordinary one stays
    # open to the other containers.
    first = [
        name
        for name, rule in postgres.get("depends_on", {}).items()
        if rule.get("condition") in ("service_started", "service_healthy")
        and "default" in _networks(services[name])
        and not services[name].get("depends_on")
    ]
    if not first or (compose["networks"].get("default") or {}).get("internal"):
        problems.append("no ordinary network is up before postgres starts")
    for name, service in services.items():
        if set(service.get("secrets", [])) != SECRETS.get(name, set()):
            problems.append(f"{name} gets the wrong password files")
        for key, value in _environment(service).items():
            if SECRET_WORDS.search(key) and not (
                key.endswith("_FILE")
                and value.removeprefix("/run/secrets/") in SECRETS.get(name, set())
            ):
                problems.append(f"{name}: {key} is not a path to one of its password files")
            if key == "POSTGRES_HOST_AUTH_METHOD":
                problems.append("postgres may accept connections without a password")
    for name, secret in compose["secrets"].items():
        if secret != {"file": f"./secrets/{name}"}:
            problems.append(f"secret {name} is not a file in ./secrets")
    return problems


_BREAKS = {
    "a published port": lambda c: c["services"]["postgres"].update(ports=["5432:5432"]),
    "postgres also on the default network": lambda c: c["services"]["postgres"].update(
        networks=["default", "backend"]
    ),
    "a backend network with a route out": lambda c: c["networks"].update(backend=None),
    "nginx on the backend network": lambda c: c["services"]["nginx"].update(networks=["backend"]),
    "postgres before any ordinary network": lambda c: c["services"]["postgres"].pop("depends_on"),
    "postgres waiting for a container that waits for it": lambda c: c["services"][
        "postgres"
    ].update(depends_on={"nginx": {"condition": "service_started"}}),
    "an inline superuser password": lambda c: c["services"]["postgres"]["environment"].append(
        "POSTGRES_PASSWORD=postgres"
    ),
    "an inline password from .env": lambda c: c["services"]["api"]["environment"].append(
        "DB_PASSWORD=${DB_PASSWORD:-}"
    ),
    "no password at all": lambda c: c["services"]["postgres"]["environment"].append(
        "POSTGRES_HOST_AUTH_METHOD=trust"
    ),
    "the API with the superuser's password": lambda c: c["services"]["api"]["secrets"].append(
        "postgres_superuser_password"
    ),
    "the API with the owner's password": lambda c: c["services"]["api"]["secrets"].append(
        "db_owner_password"
    ),
    "migrate with the superuser's password": lambda c: c["services"]["migrate"]["secrets"].append(
        "postgres_superuser_password"
    ),
    "migrate with the app's password": lambda c: c["services"]["migrate"]["secrets"].append(
        "db_app_password"
    ),
    "migrate with the column key": lambda c: c["services"]["migrate"]["secrets"].append(
        "column_master_key"
    ),
    "the API without its column key": lambda c: c["services"]["api"]["secrets"].remove(
        "column_master_key"
    ),
    "an inline column key": lambda c: c["services"]["api"]["environment"].append(
        "COLUMN_KEY=${COLUMN_KEY:-}"
    ),
    "a password from the environment": lambda c: c["secrets"].update(
        db_app_password={"environment": "DB_APP_PASSWORD"}
    ),
}


@pytest.mark.security
@pytest.mark.decision("D69", "D5")
class TestIsolationAndPasswords:
    def test_only_the_backend_reaches_it_and_passwords_are_files(self, compose):
        assert _problems(compose) == []

    @pytest.mark.parametrize("name", sorted(_BREAKS))
    def test_each_check_goes_red_when_broken(self, compose, name):
        broken = copy.deepcopy(compose)
        _BREAKS[name](broken)
        assert _problems(broken) != []


@pytest.mark.security
@pytest.mark.decision("D126", "D6")
def test_the_stack_offers_no_encryption_key(compose):
    """Encryption at rest is the disk's (D6), and nothing is left of the old store."""
    for service in compose["services"].values():
        assert not [key for key in _environment(service) if "ENCRYPTION_KEY" in key]
    assert not [name for name in compose["volumes"] if "sqlite" in name]


@pytest.mark.decision("D69")
class TestStartOrder:
    def test_postgres_then_db_roles_then_migrate_then_api(self, compose):
        services = compose["services"]
        assert services["db-roles"]["depends_on"] == {"postgres": {"condition": "service_healthy"}}
        assert services["migrate"]["depends_on"] == {
            "db-roles": {"condition": "service_completed_successfully"}
        }
        assert services["api"]["depends_on"] == {
            "migrate": {"condition": "service_completed_successfully"}
        }

    @pytest.mark.parametrize(
        ("job", "command"),
        [("db-roles", "sec-search-db-roles"), ("migrate", "sec-search-migrate")],
    )
    def test_the_jobs_run_once_from_the_apis_build(self, compose, job, command):
        """None carries an ``image:`` tag, which Compose could pull instead of building."""
        service, api = compose["services"][job], compose["services"]["api"]
        assert service["restart"] == "no"
        assert service["command"] == [command]
        assert service["build"] == api["build"]
        assert "image" not in service and "image" not in api

    def test_health_check_waits_for_the_real_server(self, compose):
        """The temporary server of a first start answers on the socket only."""
        test = compose["services"]["postgres"]["healthcheck"]["test"]
        assert test[:4] == ["CMD", "pg_isready", "-h", "127.0.0.1"]
        assert test[test.index("-U") + 1] == SUPERUSER

    def test_every_container_names_the_same_database(self, compose):
        services = compose["services"]
        name = _environment(services["postgres"])["POSTGRES_DB"]
        assert name == BY_KEY["DB_NAME"].default
        for service in ("db-roles", "migrate", "api"):
            env = _environment(services[service])
            assert (env["DB_HOST"], env["DB_NAME"]) == ("postgres", name)


@pytest.mark.decision("D55")
class TestServer:
    def test_the_data_is_on_a_named_volume(self, compose):
        """From version 18 the image keeps its data below /var/lib/postgresql."""
        assert compose["services"]["postgres"]["volumes"] == ["postgres_data:/var/lib/postgresql"]
        assert "postgres_data" in compose["volumes"]

    def test_is_the_image_ci_tests_as_18(self, compose):
        ci = yaml.safe_load((PROJECT_ROOT / ".github" / "workflows" / "ci.yml").read_text())
        legs = ci["jobs"]["backend-tests"]["strategy"]["matrix"]["postgres"]
        tested = {leg["major"]: leg["image"] for leg in legs}
        assert compose["services"]["postgres"]["image"] == tested["18"]
