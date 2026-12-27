"""
Tests for ``scripts/check_image.py``: each check notices what it is for (D46, D5).

They need no container: CI's end-to-end job runs the script itself on the
built stack.
"""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from tests.helpers import load_compose

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "check_image", PROJECT_ROOT / "scripts" / "check_image.py"
)
check_image = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_image)

pytestmark = [pytest.mark.decision("D46", "D5"), pytest.mark.security]

LINUX = {
    "python_version": "3.13",
    "python_full_version": "3.13.18",
    "implementation_version": "3.13.18",
    "os_name": "posix",
    "sys_platform": "linux",
    "platform_machine": "x86_64",
    "platform_system": "Linux",
}
EXPORT = """
# a comment
psycopg[binary]==3.3.10
colorama==0.4.6 ; sys_platform == 'win32'
torch==2.15.0 ; sys_platform == 'darwin'
torch==2.15.0+cpu ; sys_platform != 'darwin'
typing-extensions==4.15.0
"""
INSTALLED = [
    ("psycopg", "3.3.10"),
    ("torch", "2.15.0+cpu"),
    ("typing_extensions", "4.15.0"),
    ("sec-semantic-search", "0.1.0"),
]
PASSWORD = "0f" * 32


def _locked() -> set[tuple[str, str]]:
    return check_image.locked_packages(EXPORT, LINUX)


def _probe(**changes) -> dict:
    healthy = {
        "tools": [],
        "credentials": [],
        "app_uid": 999,
        "uids": ["999"] * 4,
        "capabilities": {"CapEff": "0000000000000000", "CapPrm": "0000000000000000"},
    }
    return {**healthy, **changes}


class TestPackages:
    def test_the_locks_packages_for_this_platform_pass(self):
        assert check_image.package_problems(INSTALLED, _locked()) == []

    @pytest.mark.parametrize(
        ("installed", "problem"),
        [
            ([*INSTALLED, ("hatchling", "1.33.0")], "hatchling 1.33.0 is in the image, not in"),
            (INSTALLED[1:], "psycopg 3.3.10 is in the lock, not in the image"),
            ([("psycopg", "3.3.9"), *INSTALLED[1:]], "psycopg 3.3.9 is in the image, not in"),
            (INSTALLED[:-1], "does not hold exactly one sec-semantic-search"),
        ],
    )
    def test_a_difference_is_noticed(self, installed, problem):
        assert any(problem in p for p in check_image.package_problems(installed, _locked()))

    def test_an_empty_export_is_not_a_pass(self):
        ours = [("sec-semantic-search", "0.1.0")]
        assert check_image.package_problems(ours, set()) == ["the lock names no package"]

    def test_a_package_without_a_pin_stops_the_check(self):
        with pytest.raises(check_image.CheckError, match="psycopg is not pinned"):
            check_image.locked_packages("psycopg>=3", LINUX)


class TestSource:
    def test_the_checkouts_source_passes(self):
        files = check_image.source_files(PROJECT_ROOT / "src" / check_image.PACKAGE)
        assert "database/roles.sql" in files and "__init__.py" in files
        assert check_image.source_problems(files, files) == []

    @pytest.mark.parametrize(
        "packaged",
        [{"a.py": "1"}, {"a.py": "1", "b.py": "x"}, {"a.py": "1", "b.py": "2", "c": "3"}],
    )
    def test_a_missing_changed_or_added_file_is_noticed(self, packaged):
        assert len(check_image.source_problems(packaged, {"a.py": "1", "b.py": "2"})) == 1

    def test_no_source_is_not_a_pass(self):
        assert check_image.source_problems({}, {}) != []


class TestContents:
    def test_a_clean_image_passes(self):
        assert check_image.content_problems(_probe()) == []

    @pytest.mark.parametrize(
        "change",
        [
            {"tools": ["gcc"]},
            {"credentials": ["/opt/hf/hf_token"]},
            {"uids": ["0"] * 4},
            {"uids": ["999", "0", "999", "999"]},
            {"app_uid": 0, "uids": ["0"] * 4},
            {"capabilities": {"CapEff": "00000000a80425fb", "CapPrm": "0"}},
        ],
    )
    def test_each_finding_is_noticed(self, change):
        assert len(check_image.content_problems(_probe(**change))) == 1


class TestPasswords:
    def test_the_table_is_the_compose_files(self):
        services = load_compose((PROJECT_ROOT / "docker-compose.yml").read_text())["services"]
        declared = {name: set(service.get("secrets", [])) for name, service in services.items()}
        assert {name: set(files) for name, files in check_image.SECRETS.items()} == {
            name: files for name, files in declared.items() if files
        }

    def test_each_container_with_its_own_files_passes(self):
        mounted = {**check_image.SECRETS, "nginx": []}
        assert check_image.secret_problems(mounted) == []

    @pytest.mark.parametrize(
        ("service", "files"),
        [
            ("nginx", ["db_app_password"]),
            ("api", ["db_app_password", "column_master_key", "db_owner_password"]),
            ("api", ["column_master_key"]),
            ("api", ["db_app_password"]),
            ("migrate", ["db_owner_password", "column_master_key"]),
        ],
    )
    def test_a_wrong_file_is_noticed(self, service, files):
        mounted = {**check_image.SECRETS, service: files}
        assert len(check_image.secret_problems(mounted)) == 1

    def test_a_missing_container_is_noticed(self):
        mounted = {name: files for name, files in check_image.SECRETS.items() if name != "migrate"}
        assert check_image.secret_problems(mounted) == ["migrate has no container"]

    def test_a_leak_names_the_file_not_the_password(self):
        places = {"the log of api": f"connecting with {PASSWORD}", "the log of nginx": "fine"}
        found = check_image.leak_problems(places, {"db_app_password": PASSWORD})
        assert found == ["db_app_password is in the log of api"]

    @pytest.mark.parametrize("passwords", [{}, {"db_app_password": ""}])
    def test_nothing_to_look_for_is_not_a_pass(self, passwords):
        assert check_image.leak_problems({"the log of api": ""}, passwords) != []


class TestRefusals:
    def test_the_expected_refusal_passes(self):
        assert check_image.refusal_problem("x", 3, "... no schema version ...", "schema") == []

    def test_a_start_is_noticed(self):
        assert check_image.refusal_problem("x", 0, "schema", "schema") == ["the API starts x"]

    def test_an_api_that_keeps_running_is_noticed_and_removed(self, monkeypatch):
        commands = []

        def run(*command, check=True):
            commands.append(command)
            if "run" in command:
                raise check_image.TimedOut("docker compose run took over 90 s")

        monkeypatch.setattr(check_image, "_run", run)
        assert check_image._start_refused("x", "schema") == ["the API starts x"]
        assert commands[-1] == ("docker", "rm", "--force", check_image.THROWAWAY_CONTAINER)

    def test_another_reason_is_noticed(self):
        assert check_image.refusal_problem("x", 1, "cannot connect", "schema") != []


class TestExitCode:
    @pytest.fixture
    def stack(self, monkeypatch):
        monkeypatch.setattr(check_image, "containers", lambda: {"api": "a", "postgres": "p"})
        for name in ("check_contents", "check_secrets", "check_refusals"):
            monkeypatch.setattr(check_image, name, lambda argument: [])

    def test_0_when_nothing_is_found(self, stack):
        assert check_image.main() == 0

    @pytest.mark.parametrize("name", ["check_contents", "check_secrets", "check_refusals"])
    def test_1_when_any_check_finds_something(self, stack, monkeypatch, capsys, name):
        monkeypatch.setattr(check_image, name, lambda argument: ["a finding"])
        assert check_image.main() == 1
        assert "a finding" in capsys.readouterr().err

    def test_2_when_a_check_cannot_run(self, stack, monkeypatch):
        def broken(argument):
            raise check_image.CheckError("docker exited 1")

        monkeypatch.setattr(check_image, "check_contents", broken)
        assert check_image.main() == 2

    def test_the_throwaway_database_is_dropped_when_a_check_breaks(self, monkeypatch):
        commands = []

        def run(*command, check=True):
            commands.append(" ".join(command))
            if "GRANT CREATE" in commands[-1]:
                raise check_image.CheckError("broken")
            return subprocess.CompletedProcess(command, 1, "", "")

        monkeypatch.setattr(check_image, "_run", run)
        with pytest.raises(check_image.CheckError):
            check_image.check_refusals("p")
        assert "DROP DATABASE IF EXISTS sec_semantic_image_check" in commands[-1]

    def test_the_probe_is_valid_python(self):
        compile(check_image.PROBE, "probe", "exec")
        json.dumps([check_image.TOOLS, check_image.CREDENTIAL_FILES])
