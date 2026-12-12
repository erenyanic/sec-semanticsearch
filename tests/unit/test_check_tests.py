"""
Tests for ``scripts/check_tests.py`` and the registers it checks.

The negative cases run on throwaway git repositories, with real commits,
because the check reads the manifest's history.
"""

import importlib.util
import subprocess
from pathlib import Path

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "check_tests", PROJECT_ROOT / "scripts" / "check_tests.py"
)
check_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_tests)

TWO_TESTS = """
import pytest

@pytest.mark.security
class TestGuard:
    def test_a(self): ...
    def test_b(self): ...
"""
ONE_TEST = TWO_TESTS.replace("    def test_b(self): ...\n", "")
FILE = "tests/test_guard.py"
TEST_B = f"{FILE}::TestGuard::test_b"


VERIFIED = 'verified = "2026-12-02: read the test; the design is gone"\n'


def _retired(test: str, status: str, verified: str = VERIFIED) -> str:
    return (
        f'[[retired]]\ntest = "{test}"\ndecisions = ["D1"]\nstep = 1\nstatus = "{status}"\n'
        + verified
    )


FRONTEND = "frontend/src/a.test.ts"
VITEST = """
describe("a", () => {
  it("[D1][security] never allows eval'd scripts", () => {});
  it.each(["/", "/x"])("[security] runs for %s", (p) => {});
  it.each([
    "/api",
  ])("[security] skips %s", (p) => {});
  it("plain", () => {});
});
"""


class Repo:
    """A small repository with one security-marked test file."""

    def __init__(self, root: Path):
        self.root = root
        self.git("init", "-q")
        self.write(FILE, TWO_TESTS)
        self.write("tests/registers/retire_list.toml", "")
        self.write("tests/registers/security_tests.list", "# header\n")
        check_tests.main(["update"], root)
        self.commit()

    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
            + ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
        )

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")

    def check(self) -> int:
        return check_tests.main(["security"], self.root)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


@pytest.mark.security
@pytest.mark.decision("D106", "D125")
class TestSecurityCheck:
    def test_passes_when_nothing_changed(self, repo):
        assert repo.check() == 0

    def test_removed_test_fails(self, repo, capsys):
        repo.write(FILE, ONE_TEST)
        assert repo.check() == 1
        assert f"{TEST_B}: security test disappeared" in capsys.readouterr().out

    def test_removing_the_manifest_line_does_not_hide_it(self, repo):
        """Also across commits: a later push must not turn the check green."""
        repo.write(FILE, ONE_TEST)
        repo.write("tests/registers/security_tests.list", f"{FILE}::TestGuard::test_a\n")
        repo.commit()
        repo.git("commit", "-q", "--allow-empty", "-m", "later")
        assert repo.check() == 1

    def test_removed_file_fails(self, repo):
        (repo.root / FILE).unlink()
        assert repo.check() == 1

    def test_lost_marker_fails(self, repo, capsys):
        repo.write(FILE, TWO_TESTS.replace("@pytest.mark.security\n", ""))
        assert repo.check() == 1
        assert "lost its security marker" in capsys.readouterr().out

    def test_planned_entry_excuses_nothing(self, repo):
        repo.write(FILE, ONE_TEST)
        repo.write("tests/registers/retire_list.toml", _retired(TEST_B, "planned"))
        assert repo.check() == 1

    def test_removed_entry_accounts_for_the_test(self, repo):
        repo.write(FILE, ONE_TEST)
        repo.write("tests/registers/retire_list.toml", _retired(TEST_B, "removed"))
        assert repo.check() == 0

    @pytest.mark.parametrize("verified", ["", 'verified = ""\n', 'verified = "yes"\n'])
    def test_removal_without_a_dated_verification_fails(self, repo, verified, capsys):
        repo.write(FILE, ONE_TEST)
        repo.write("tests/registers/retire_list.toml", _retired(TEST_B, "removed", verified))
        assert repo.check() == 1
        assert "needs verified" in capsys.readouterr().out

    def test_rename_without_a_dated_verification_fails(self, repo):
        repo.write(FILE, TWO_TESTS.replace("test_b", "test_new"))
        new = f"{FILE}::TestGuard::test_new"
        repo.write(
            "tests/registers/retire_list.toml", f'[[renamed]]\nold = "{TEST_B}"\nnew = "{new}"\n'
        )
        check_tests.main(["update"], repo.root)
        assert repo.check() == 1

    def test_removed_entry_for_an_existing_test_fails(self, repo):
        repo.write("tests/registers/retire_list.toml", _retired(TEST_B, "removed"))
        assert repo.check() == 1

    def test_unlisted_security_test_fails(self, repo):
        repo.write(FILE, TWO_TESTS + "    def test_c(self): ...\n")
        assert repo.check() == 1

    @pytest.mark.parametrize(("marked", "expected"), [(True, 0), (False, 1)])
    def test_rename_needs_a_marked_target(self, repo, marked, expected):
        source = TWO_TESTS.replace("test_b", "test_new")
        if not marked:
            source = ONE_TEST + "\nclass TestOther:\n    def test_new(self): ...\n"
        new = f"{FILE}::{'TestGuard' if marked else 'TestOther'}::test_new"
        repo.write(FILE, source)
        repo.write(
            "tests/registers/retire_list.toml",
            f'[[renamed]]\nold = "{TEST_B}"\nnew = "{new}"\n{VERIFIED}',
        )
        if marked:
            check_tests.main(["update"], repo.root)
        assert repo.check() == expected

    def test_shallow_clone_is_refused(self, repo, tmp_path_factory):
        repo.git("commit", "-q", "--allow-empty", "-m", "second")
        clone = tmp_path_factory.mktemp("clone") / "c"
        repo.git("clone", "-q", "--depth", "1", f"file://{repo.root}", str(clone))
        assert check_tests.main(["security"], clone) == 2

    def test_missing_register_is_an_error(self, repo):
        (repo.root / "tests/registers/security_tests.list").unlink()
        assert repo.check() == 2


@pytest.mark.security
@pytest.mark.decision("D106", "D125")
class TestFrontendSecurityCheck:
    @pytest.fixture
    def repo(self, repo):
        repo.write(FRONTEND, VITEST)
        check_tests.main(["update"], repo.root)
        repo.commit()
        return repo

    def test_reads_every_title_form(self, repo):
        tests = check_tests.vitest_tests(repo.root)
        assert {t for t, (security, _) in tests.items() if security} == {
            f"{FRONTEND}::never allows eval'd scripts",
            f"{FRONTEND}::runs for %s",
            f"{FRONTEND}::skips %s",
        }
        assert repo.check() == 0

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ('  it.each(["/", "/x"])("[security] runs for %s", (p) => {});\n', ""),
            ("[security] runs", "runs"),
            ('  it("[D1]', '  // it("[D1]'),
        ],
        ids=["removed", "unmarked", "commented-out"],
    )
    def test_lost_test_fails(self, repo, old, new):
        assert old in VITEST
        repo.write(FRONTEND, VITEST.replace(old, new))
        assert repo.check() == 1

    def test_removed_file_fails(self, repo):
        (repo.root / FRONTEND).unlink()
        assert repo.check() == 1

    def test_removing_the_manifest_line_does_not_hide_it(self, repo, capsys):
        """Also across commits: a later push must not turn the check green."""
        line = '  it.each(["/", "/x"])("[security] runs for %s", (p) => {});\n'
        assert line in VITEST
        repo.write(FRONTEND, VITEST.replace(line, ""))
        manifest = repo.root / "tests/registers/security_tests.list"
        manifest.write_text(manifest.read_text().replace(f"{FRONTEND}::runs for %s\n", ""))
        repo.commit()
        repo.git("commit", "-q", "--allow-empty", "-m", "later")
        assert repo.check() == 1
        assert f"{FRONTEND}::runs for %s: security test disappeared" in capsys.readouterr().out

    def test_removed_entry_for_an_existing_unmarked_file_fails(self, repo):
        repo.write("frontend/src/b.test.ts", 'it("plain", () => {});\n')
        repo.write(
            "tests/registers/retire_list.toml", _retired("frontend/src/b.test.ts", "removed")
        )
        assert repo.check() == 1

    @pytest.mark.parametrize(
        "line",
        [
            'describe("[security] group", () => {});',
            'it.skip("[security] skipped", () => {});',
            'it("[security] skips %s", () => {});',
        ],
        ids=["describe", "skip", "duplicate"],
    )
    def test_unreadable_or_duplicate_marker_is_an_error(self, repo, line):
        repo.write(FRONTEND, VITEST + line + "\n")
        assert repo.check() == 2


@pytest.mark.decision("D106")
class TestReading:
    def test_entry_matches_only_at_a_boundary(self):
        assert check_tests.covers("a.py::TestA", "a.py::TestA::test_b")
        assert not check_tests.covers("a.py::TestA", "a.py::TestAB::test_b")

    def test_module_and_decorator_marks(self, tmp_path):
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_x.py").write_text(
            "import pytest\npytestmark = [pytest.mark.security]\n"
            '@pytest.mark.decision("D1", "D2")\ndef test_a(): ...\n'
        )
        assert check_tests.python_tests(tmp_path) == {
            "tests/test_x.py::test_a": (True, {"D1", "D2"})
        }

    def test_decision_report_names_the_gap_and_never_fails(self, tmp_path, capsys):
        for path, text in {
            "tests/registers/decision_ids.toml": (
                '[decisions]\nD1 = "unit"\nD2 = "e2e"\nD3 = "sec"\nD4 = "no test"\n'
            ),
            "tests/test_x.py": 'import pytest\n@pytest.mark.decision("D1")\ndef test_a(): ...\n',
            "frontend/src/a.test.ts": 'it("[D2] works", () => {});\n',
        }.items():
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text(text)
        assert check_tests.decisions_without_test(tmp_path) == [("D3", "sec")]
        assert check_tests.main(["decisions"], tmp_path) == 0
        assert "D3" in capsys.readouterr().out

    def test_agent_reference_check_finds_a_missing_path(self, tmp_path):
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_a.py").touch()
        text = "`tests/test_{a,b}.py` and tests/test_a.py."
        assert check_tests.missing_references(tmp_path, text) == ["tests/test_b.py"]


@pytest.mark.decision("D106", "D125", "D34")
class TestEndToEndFiles:
    def test_security_and_decision_titles_are_tracked(self, tmp_path):
        """The end-to-end tests gain sign-in at step 2: one must not vanish unnoticed."""
        spec = tmp_path / "frontend" / "e2e" / "smoke.spec.ts"
        spec.parent.mkdir(parents=True)
        spec.write_text('test("[D34][security] signs out", async () => {});\n')
        found = check_tests.vitest_tests(tmp_path)
        security = [test_id for test_id, (is_security, _) in found.items() if is_security]
        assert security == ["frontend/e2e/smoke.spec.ts::signs out"]
        assert check_tests.vitest_decisions(tmp_path) == {"D34"}


@pytest.mark.decision("D106", "D125")
class TestRegisters:
    def test_every_test_file_has_a_class(self):
        files = check_tests.load_register(PROJECT_ROOT, "triage.toml")["files"]
        existing = [*(PROJECT_ROOT / "tests").rglob("test_*.py")]
        existing += check_tests.frontend_tests(PROJECT_ROOT)
        assert set(files) == {p.relative_to(PROJECT_ROOT).as_posix() for p in existing}
        for name, entry in files.items():
            assert entry["class"] in {"keep", "rewrite", "retire"}, name
            assert entry["reason"], name

    def test_no_register_is_gitignored(self):
        """An ignored register would be missing from the commit (`*.txt` is ignored)."""
        registers = [str(p) for p in (PROJECT_ROOT / "tests" / "registers").iterdir()]
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", *registers], cwd=PROJECT_ROOT, capture_output=True
        )
        assert result.returncode == 1, result.stdout.decode()

    def test_retired_files_are_in_the_retire_list(self):
        files = check_tests.load_register(PROJECT_ROOT, "triage.toml")["files"]
        retired = {
            e["test"]
            for e in check_tests.load_register(PROJECT_ROOT, "retire_list.toml")["retired"]
        }
        assert {f for f, e in files.items() if e["class"] == "retire"} <= retired

    def test_retire_entries_name_known_decisions_and_real_tests(self):
        decisions = check_tests.load_register(PROJECT_ROOT, "decision_ids.toml")["decisions"]
        tests = check_tests.python_tests(PROJECT_ROOT)
        for entry in check_tests.load_register(PROJECT_ROOT, "retire_list.toml")["retired"]:
            assert entry["decisions"] and set(entry["decisions"]) <= set(decisions), entry
            assert entry["step"] in range(8), entry
            if entry["status"] == "planned":
                exists = (PROJECT_ROOT / entry["test"]).exists() or any(
                    check_tests.covers(entry["test"], t) for t in tests
                )
                assert exists, entry

    def test_markers_name_known_decisions(self):
        decisions = check_tests.load_register(PROJECT_ROOT, "decision_ids.toml")["decisions"]
        used = check_tests.vitest_decisions(PROJECT_ROOT)
        for _, ids in check_tests.python_tests(PROJECT_ROOT).values():
            used |= ids
        assert used <= set(decisions)


@pytest.mark.security
@pytest.mark.decision("D106")
def test_ci_runs_the_checks_on_the_full_history():
    ci = yaml.safe_load((PROJECT_ROOT / ".github" / "workflows" / "ci.yml").read_text())
    steps = ci["jobs"]["backend-tests"]["steps"]
    checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0
    security = next(s for s in steps if "check_tests.py security" in s.get("run", ""))
    assert "if" not in security and "continue-on-error" not in security
    assert any("check_tests.py decisions" in s.get("run", "") for s in steps)
