"""
Tests for GitHub Actions workflow configuration files.

Validates `.github/workflows/ci.yml` and `.github/workflows/deploy.yml`
for structural correctness, least-privilege permissions, pinned action
versions, and Phase 4.2 CI/CD design invariants.

These tests do not touch GitHub — they only inspect the YAML files. A
regression in workflow structure (e.g. accidentally broadening the
deploy trigger to every push on `main`, or embedding a secret literal)
is caught here before the change reaches a pull request.
"""

from __future__ import annotations

import copy
import itertools
import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from sec_semantic_search.config.catalogue import BY_KEY
from tests.postgres import SUPPORTED_MAJORS

# ── Paths ────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = PROJECT_ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS_DIR / "ci.yml"
DEPLOY_WORKFLOW = WORKFLOWS_DIR / "deploy.yml"
LOCK_REFRESH_WORKFLOW = WORKFLOWS_DIR / "lock-refresh.yml"
ALL_WORKFLOWS = sorted(WORKFLOWS_DIR.glob("*.yml"))

#: The product's own embedding model: the default of its setting.
EMBEDDING_MODEL = BY_KEY["EMBEDDING_MODEL_NAME"].default

#: The every-change checks at step 0 (D46, WI-0.5; D112, WI-0.8; D34, D129,
#: WI-0.10), one job each.
CI_JOBS = {
    "backend-tests",
    "frontend-tests",
    "lint",
    "mypy",
    "python-audit",
    "npm-audit",
    "secret-scan",
    "test-signing",
    "end-to-end",
}


# ── Helpers ──────────────────────────────────────────────────────────


def _load_workflow(path: Path) -> dict:
    assert path.exists(), f"{path} not found — Phase 4.2 CI/CD config missing"
    return yaml.safe_load(path.read_text())


def _workflow_on(workflow: dict) -> dict:
    """PyYAML parses the bare word `on:` as boolean True — handle both."""
    return workflow.get("on") or workflow.get(True) or {}


def _steps_of(workflow: dict, job_name: str) -> list[dict]:
    return workflow["jobs"][job_name]["steps"]


def _collect_uses(workflow: dict) -> list[str]:
    """Return every `uses:` reference across all jobs and steps."""
    refs: list[str] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if "uses" in step:
                refs.append(step["uses"])
    return refs


def _collect_run_blocks(workflow: dict) -> list[str]:
    """Return every `run:` script across all jobs and steps."""
    scripts: list[str] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if "run" in step:
                scripts.append(step["run"])
    return scripts


# ── Fixtures ─────────────────────────────────────────────────────────


@pytest.fixture
def ci_workflow() -> dict:
    return _load_workflow(CI_WORKFLOW)


@pytest.fixture
def deploy_workflow() -> dict:
    return _load_workflow(DEPLOY_WORKFLOW)


# ── Presence & basic structure ───────────────────────────────────────


class TestWorkflowFilesExist:
    """Phase 4.2 requires two workflow files."""

    def test_workflows_directory_exists(self):
        assert WORKFLOWS_DIR.is_dir(), ".github/workflows not found"

    def test_ci_workflow_exists(self):
        assert CI_WORKFLOW.exists(), "ci.yml missing"

    def test_deploy_workflow_exists(self):
        assert DEPLOY_WORKFLOW.exists(), "deploy.yml missing"

    def test_ci_parses_as_yaml(self, ci_workflow):
        assert ci_workflow is not None
        assert "jobs" in ci_workflow

    def test_deploy_parses_as_yaml(self, deploy_workflow):
        assert deploy_workflow is not None
        assert "jobs" in deploy_workflow


# ── CI workflow structure ────────────────────────────────────────────


class TestCiWorkflowStructure:
    """ci.yml must run backend, frontend, and lint on push/PR to main and development."""

    def test_name(self, ci_workflow):
        assert ci_workflow.get("name") == "CI"

    @pytest.mark.decision("D46")
    def test_triggers_on_push_to_main_and_development(self, ci_workflow):
        on = _workflow_on(ci_workflow)
        assert "push" in on
        assert "main" in on["push"]["branches"]
        assert "development" in on["push"]["branches"]

    @pytest.mark.decision("D46")
    def test_triggers_on_pull_request(self, ci_workflow):
        on = _workflow_on(ci_workflow)
        assert "pull_request" in on
        assert "main" in on["pull_request"]["branches"]
        assert "development" in on["pull_request"]["branches"]

    @pytest.mark.decision("D46")
    @pytest.mark.security
    def test_never_triggers_on_pull_request_target(self):
        """`pull_request_target` runs with the base repository's token and secrets, even for forks."""
        workflows = sorted(p for p in WORKFLOWS_DIR.iterdir() if p.suffix in {".yml", ".yaml"})
        assert workflows
        offenders = [
            p.name for p in workflows if "pull_request_target" in _workflow_on(_load_workflow(p))
        ]
        assert offenders == [], f"Workflows must not use pull_request_target: {offenders}"

    def test_manual_dispatch_supported(self, ci_workflow):
        on = _workflow_on(ci_workflow)
        assert "workflow_dispatch" in on

    @pytest.mark.security
    def test_least_privilege_permissions(self, ci_workflow):
        """CI must not request broader than read access to repo contents."""
        perms = ci_workflow.get("permissions", {})
        assert perms == {"contents": "read"}, "CI workflow must use minimal read-only permissions"

    def test_cancels_stale_runs(self, ci_workflow):
        """Stale CI runs should be cancelled to conserve Actions minutes."""
        concurrency = ci_workflow.get("concurrency", {})
        assert concurrency.get("cancel-in-progress") is True

    def test_concurrency_group_keyed_on_ref(self, ci_workflow):
        group = ci_workflow["concurrency"]["group"]
        assert "${{ github.ref }}" in group

    @pytest.mark.decision("D46", "D109", "D115", "D112", "D34", "D129")
    def test_has_the_every_change_jobs(self, ci_workflow):
        """Each every-change check is a job of its own, so none hides behind another.

        Replaces test_has_three_independent_jobs: WI-0.5 adds mypy, the two
        dependency audits and the secret scan to the three original jobs;
        WI-0.8 adds test-key signing; WI-0.10 adds the end-to-end test.
        """
        assert set(ci_workflow["jobs"]) == CI_JOBS

    def test_jobs_run_in_parallel(self, ci_workflow):
        """None of the three CI jobs should depend on another."""
        for job_name, job in ci_workflow["jobs"].items():
            assert "needs" not in job, f"CI job {job_name!r} should run independently"


class TestCiBackendJob:
    """Backend job must install CPU torch and run pytest."""

    @pytest.fixture
    def backend_job(self, ci_workflow) -> dict:
        return ci_workflow["jobs"]["backend-tests"]

    def test_runs_on_ubuntu(self, backend_job):
        assert backend_job["runs-on"] == "ubuntu-latest"

    def test_has_timeout(self, backend_job):
        assert "timeout-minutes" in backend_job

    @pytest.mark.decision("D127")
    def test_python_matches_the_image(self, backend_job):
        """CI runs the Python that Dockerfile.api uses, to the patch (D127)."""
        matrix = backend_job["strategy"]["matrix"]["python-version"]
        dockerfile = (PROJECT_ROOT / "Dockerfile.api").read_text()
        image_pythons = set(re.findall(r"^FROM python:(3\.\d+\.\d+)-slim@", dockerfile, re.M))
        assert len(image_pythons) == 1
        assert matrix == [image_pythons.pop()]

    @pytest.mark.decision("D46")
    def test_installs_cpu_torch_wheel(self, ci_workflow):
        """CI must get the CPU torch wheel — not the full CUDA build.

        torch now comes from the lock: CI syncs uv.lock, whose torch is the
        PyTorch CPU index's, and no CUDA index appears in CI or pyproject.
        """
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "backend-tests")
        )
        assert "uv sync --locked" in run_blocks
        lock = (PROJECT_ROOT / "uv.lock").read_text()
        torch_sources = re.findall(
            r'^name = "torch"\nversion = "[^"]+"\nsource = \{ registry = "([^"]+)" \}', lock, re.M
        )
        assert torch_sources and set(torch_sources) == {"https://download.pytorch.org/whl/cpu"}
        for text in (CI_WORKFLOW.read_text(), (PROJECT_ROOT / "pyproject.toml").read_text()):
            assert "download.pytorch.org/whl/cu" not in text

    @pytest.mark.decision("D46")
    def test_installs_dev_extra(self, ci_workflow):
        """The dev extra provides pytest, ruff, mypy, httpx — from the lock."""
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "backend-tests")
        )
        assert "uv sync --locked --extra dev" in run_blocks

    def test_installs_no_extra_but_dev(self, ci_workflow):
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "backend-tests")
        )
        assert set(re.findall(r"--extra[ =](\S+)", run_blocks)) == {"dev"}
        assert "--all-extras" not in run_blocks

    def test_runs_pytest(self, ci_workflow):
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "backend-tests")
        )
        assert "pytest" in run_blocks

    def test_edgar_identity_env_set(self, ci_workflow):
        """Tests import settings — EDGAR identity must be populated."""
        pytest_step = next(
            step
            for step in _steps_of(ci_workflow, "backend-tests")
            if "pytest" in step.get("run", "")
        )
        assert "EDGAR_IDENTITY_NAME" in pytest_step.get("env", {})
        assert "EDGAR_IDENTITY_EMAIL" in pytest_step.get("env", {})


class TestCiFrontendJob:
    """Frontend job must run Vitest, ESLint, and the production build."""

    @pytest.fixture
    def frontend_job(self, ci_workflow) -> dict:
        return ci_workflow["jobs"]["frontend-tests"]

    def test_node_22(self, frontend_job):
        """Matches Dockerfile.frontend base image (node:22.22.1-alpine)."""
        matrix = frontend_job["strategy"]["matrix"]["node-version"]
        assert "22" in matrix

    def test_working_directory_is_frontend(self, frontend_job):
        assert frontend_job["defaults"]["run"]["working-directory"] == "frontend"

    def test_runs_npm_ci(self, ci_workflow):
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "frontend-tests")
        )
        assert "npm ci" in run_blocks

    def test_runs_eslint(self, ci_workflow):
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "frontend-tests")
        )
        assert "npm run lint" in run_blocks

    def test_runs_vitest(self, ci_workflow):
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "frontend-tests")
        )
        assert "npm run test" in run_blocks

    def test_builds_production_bundle(self, ci_workflow):
        """npm run build verifies the Next.js standalone output works."""
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "frontend-tests")
        )
        assert "npm run build" in run_blocks


class TestCiLintJob:
    """Lint job must run blocking Ruff check and format verification."""

    @pytest.mark.decision("D46")
    def test_ruff_comes_from_the_lock(self, ci_workflow):
        """Ruff's version comes from the lock (dev extra), never a separate pin.

        Replaces test_installs_pinned_ruff: the version is still pinned and
        reproducible, but in one place (legacy AD#43 retired at WI-0.3).
        """
        run_blocks = "\n".join(step.get("run", "") for step in _steps_of(ci_workflow, "lint"))
        assert "uv sync --locked --extra dev" in run_blocks
        assert "ruff==" not in CI_WORKFLOW.read_text()
        dev = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())["project"][
            "optional-dependencies"
        ]["dev"]
        ruff_pin = next(d for d in dev if d.startswith("ruff=="))
        assert (
            f'name = "ruff"\nversion = "{ruff_pin.split("==")[1]}"'
            in (PROJECT_ROOT / "uv.lock").read_text()
        )

    def test_runs_ruff_check(self, ci_workflow):
        run_blocks = "\n".join(step.get("run", "") for step in _steps_of(ci_workflow, "lint"))
        assert re.search(r"\bruff check\b", run_blocks)
        assert "ruff check src tests" in run_blocks

    def test_runs_ruff_format_check(self, ci_workflow):
        run_blocks = "\n".join(step.get("run", "") for step in _steps_of(ci_workflow, "lint"))
        assert "ruff format --check src tests" in run_blocks

    def test_lint_is_blocking(self, ci_workflow):
        """Lint is a required check once the backlog in TODO.md §4.3 is cleared."""
        lint_job = ci_workflow["jobs"]["lint"]
        assert lint_job.get("continue-on-error") is not True, (
            "lint job must block merges once the Ruff backlog is cleared"
        )


# ── Every-change checks added at WI-0.5 ──────────────────────────────
#
# Each _*_problems() function lists what is wrong with a workflow. The real
# ci.yml must have none, and every break in _BREAKS must produce at least
# one (S-3.9: break the thing a check guards and expect red).


def _check_names(job: dict) -> list[str]:
    """The job's name as GitHub shows it, once per matrix combination."""
    matrix = job.get("strategy", {}).get("matrix", {})
    names = []
    for combination in itertools.product(*matrix.values()):
        name = job["name"]
        for key, value in zip(matrix, combination, strict=True):
            fields = value if isinstance(value, dict) else {None: value}
            for field, text in fields.items():
                path = key if field is None else f"{key}.{field}"
                name = name.replace(f"${{{{ matrix.{path} }}}}", str(text))
        names.append(name)
    return names


def _run_of(workflow: dict, job_name: str) -> str:
    return "\n".join(step.get("run", "") for step in workflow["jobs"][job_name]["steps"])


def _command_lines(run: str) -> list[str]:
    """Join folded continuation lines, then return the non-empty lines."""
    return [line.strip() for line in run.replace("\\\n", " ").splitlines() if line.strip()]


def _blocking_problems(workflow: dict) -> list[str]:
    problems = []
    for name, job in workflow["jobs"].items():
        if job.get("continue-on-error"):
            problems.append(f"{name}: job may fail without failing CI")
        for step in job.get("steps", []):
            if step.get("continue-on-error"):
                problems.append(f"{name}: step {step.get('name')!r} may fail silently")
            if re.search(r"\|\|\s*(true\b|:(?!\S)|exit 0\b)", step.get("run", "")):
                problems.append(f"{name}: step {step.get('name')!r} swallows its exit code")
    return problems


def _permission_problems(workflow: dict) -> list[str]:
    problems = []
    if workflow.get("permissions") != {"contents": "read"}:
        problems.append("workflow permissions are not exactly contents: read")
    for name, job in workflow["jobs"].items():
        if "permissions" in job and job["permissions"] != {"contents": "read"}:
            problems.append(f"{name}: widens permissions")
    # One reference is allowed (D129): the model token, in the environment of
    # the one step of `end-to-end` that writes it to a file. Anything else
    # that names the secrets context is a problem, whatever its form.
    rest = copy.deepcopy(workflow)
    allowed = [
        step
        for step in rest["jobs"].get("end-to-end", {}).get("steps", [])
        if step.get("env") == {"HF_TOKEN": "${{ secrets.HF_TOKEN }}"} and "uses" not in step
    ]
    if len(allowed) == 1:
        del allowed[0]["env"]
    text = yaml.safe_dump(rest)
    if re.search(r"\bsecrets\b", text) or "github.token" in text:
        problems.append("references a repository secret outside the model-token step")
    if "id-token" in text:
        problems.append("asks for an OIDC token")
    return problems


def _postgres_problems(workflow: dict) -> list[str]:
    """Both supported majors (D55), each a release by digest, each checked by its own job."""
    job = workflow["jobs"]["backend-tests"]
    service = job.get("services", {}).get("postgres")
    if not service:
        return ["backend-tests has no postgres service"]
    problems = []
    if service.get("image") != "${{ matrix.postgres.image }}":
        problems.append("the service does not run the matrix's PostgreSQL")
    strategy = job.get("strategy", {})
    legs = strategy.get("matrix", {}).get("postgres", [])
    if [leg.get("major") for leg in legs] != list(SUPPORTED_MAJORS):
        problems.append(f"the suite does not run once on each of {SUPPORTED_MAJORS}")
    for leg in legs:
        if not re.fullmatch(
            rf"postgres:{leg.get('major')}\.\d+(-[a-z]+)?@sha256:[0-9a-f]{{64}}",
            leg.get("image", ""),
        ):
            problems.append(f"PostgreSQL {leg.get('major')} is not a release pinned by digest")
    if {"exclude", "include"} & set(strategy.get("matrix", {})):
        problems.append("the matrix adds or drops a combination")
    if "${{ matrix.postgres.major }}" not in job.get("name", ""):
        problems.append("the check's name does not say which PostgreSQL it ran on")
    if "pg_isready" not in service.get("options", ""):
        problems.append("the service has no readiness check")
    pytest_steps = [step for step in job["steps"] if "pytest" in step.get("run", "")]
    env = pytest_steps[0].get("env", {}) if pytest_steps else {}
    if env.get("TEST_POSTGRES_REQUIRED") != "1":
        problems.append("a missing database would skip instead of failing")
    if env.get("TEST_POSTGRES_MAJOR") != "${{ matrix.postgres.major }}":
        problems.append("nothing checks that the server is the major the job names")
    if env.get("TEST_POSTGRES_CONTAINER") != "${{ job.services.postgres.id }}":
        problems.append("the fault tests cannot stop the server")
    for variable in ("PGHOST", "PGPORT", "PGUSER"):
        if not env.get(variable):
            problems.append(f"pytest gets no {variable}")
    return problems


_ALLOWED_MYPY_OVERRIDE_MODULES = {"doc2dict", "doc2dict.*"}


def _mypy_problems(workflow: dict, pyproject: dict) -> list[str]:
    problems = []
    run = _run_of(workflow, "mypy")
    if "uv sync --locked --extra dev" not in run:
        problems.append("mypy does not run on the lock's versions")
    if [line for line in _command_lines(run) if re.search(r"\bmypy\b", line)] != [
        "uv run --no-sync mypy"
    ]:
        problems.append("mypy is not run exactly as pyproject.toml configures it")
    config = pyproject["tool"]["mypy"]
    if config.get("strict") is not True:
        problems.append("mypy is not strict")
    if config.get("files") != ["src"]:
        problems.append("mypy does not check src/")
    for key in ("ignore_errors", "disable_error_code", "follow_imports"):
        if key in config:
            problems.append(f"mypy sets {key} globally")
    for override in config.get("overrides", []):
        if set(override) != {"module", "ignore_missing_imports"}:
            problems.append(f"an override does more than ignore missing imports: {override}")
        modules = override.get("module", [])
        if not set([modules] if isinstance(modules, str) else modules) <= (
            _ALLOWED_MYPY_OVERRIDE_MODULES
        ):
            problems.append(f"an override covers an unexpected module: {modules}")
    return problems


def _python_audit_problems(workflow: dict) -> list[str]:
    problems = []
    lines = [line for line in _command_lines(_run_of(workflow, "python-audit")) if line]
    command = " ".join(lines)
    if "uv audit --locked" not in command:
        problems.append("uv.lock is not audited")
    if re.search(r"--ignore(?!-until-fixed)\b", command):
        problems.append("an advisory is ignored even once fixed")
    if re.search(r"--(no-extra|no-group|no-dev|only-group|only-dev|no-default-groups)\b", command):
        problems.append("part of the lock is left out of the audit")
    return problems


def _npm_audit_problems(workflow: dict) -> list[str]:
    problems = []
    job = workflow["jobs"]["npm-audit"]
    if job.get("defaults", {}).get("run", {}).get("working-directory") != "frontend":
        problems.append("the audit does not run on frontend/")
    lines = _command_lines(_run_of(workflow, "npm-audit"))
    if [line for line in lines if line.startswith("npm ")] != ["npm audit --audit-level=low"]:
        problems.append("npm audit is not run on every package at every level")
    return problems


def _gates_problems(workflow: dict) -> list[str]:
    """WI-0.9: backend-tests runs the gates file's schema check, plain and unconditional."""
    steps = [
        step
        for step in workflow["jobs"]["backend-tests"]["steps"]
        if "check_gates.py" in step.get("run", "")
    ]
    if len(steps) != 1:
        return [f"backend-tests runs the gates check {len(steps)} times, not once"]
    problems = []
    step = steps[0]
    if _command_lines(step["run"]) != ["python scripts/check_gates.py"]:
        problems.append("the gates check is wrapped, redirected or given arguments")
    if "if" in step or step.get("continue-on-error"):
        problems.append("the gates check can be skipped or fail silently")
    return problems


def _secret_scan_problems(workflow: dict) -> list[str]:
    problems = []
    job = workflow["jobs"]["secret-scan"]
    steps = job["steps"]
    if steps[0].get("with", {}).get("fetch-depth") != 0:
        problems.append("the scan sees only the last commit")
    if any("gitleaks" in step.get("uses", "") for step in steps):
        problems.append("runs a third-party gitleaks action")
    env = job.get("env", {})
    if not re.fullmatch(r"[0-9a-f]{64}", env.get("GITLEAKS_SHA256", "")):
        problems.append("the gitleaks download has no pinned SHA-256")
    if not re.fullmatch(r"\d+\.\d+\.\d+", env.get("GITLEAKS_VERSION", "")):
        problems.append("the gitleaks version is not pinned")
    run = _run_of(workflow, "secret-scan")
    check = run.find("sha256sum --check --strict")
    extract = run.find("tar -xzf")
    scan = run.find(" git ")
    if check < 0 or "${GITLEAKS_SHA256}" not in run:
        problems.append("the download is not verified")
    elif not check < extract < scan:
        problems.append("gitleaks runs before its checksum is verified")
    if "https://github.com/gitleaks/gitleaks/releases/download/" not in run:
        problems.append("gitleaks does not come from its release page")
    scan_line = next((line for line in run.splitlines() if " git " in line), "")
    for flag in ("--redact", "--exit-code 1"):
        if flag not in scan_line:
            problems.append(f"the scan lacks {flag}")
    return problems


_SIGNING_SCRIPT = "scripts/ci_signing.py"
#: Every signing step: a network namespace of its own, then back to the runner
#: user with no-new-privs (no sudo out of it), then the script on system Python.
_ISOLATED = (
    'sudo unshare --net -- setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups'
    ' --no-new-privs -- env HOME="$HOME" /usr/bin/python3 ' + _SIGNING_SCRIPT
)
_SIGNING_ORDER = (
    "sign",
    "verify",
    "expect-failure tampered-artefact",
    "expect-failure other-root",
    "expect-failure unnamed-release-key",
    "expect-failure altered-statement",
)
_KMS_KEY = re.compile(r"\b(gcpkms|awskms|azurekms|hashivault|k8s)://")


def _signing_steps(workflow: dict) -> list[str]:
    """The scripts/ci_signing.py command of each step that runs one, in order."""
    commands = []
    for step in workflow["jobs"]["test-signing"]["steps"]:
        for line in _command_lines(step.get("run", "").replace("\n", " ")):
            if "ci_signing.py" in line:
                commands.append(line)
    return commands


def _signing_problems(workflow: dict) -> list[str]:
    """WI-0.8 (D112): sign with throwaway keys, verify offline, both negatives."""
    job = workflow["jobs"].get("test-signing")
    if job is None:
        return ["no test-signing job"]
    problems = []
    env = job.get("env", {})
    if not re.fullmatch(r"\d+\.\d+\.\d+", env.get("COSIGN_VERSION", "")):
        problems.append("the cosign version is not pinned")
    if not re.fullmatch(r"[0-9a-f]{64}", env.get("COSIGN_SHA256", "")):
        problems.append("the cosign download has no pinned SHA-256")
    if any("cosign" in step.get("uses", "") for step in job["steps"]):
        problems.append("runs a third-party cosign action")
    run = _run_of(workflow, "test-signing")
    if "https://github.com/sigstore/cosign/releases/download/" not in run:
        problems.append("cosign does not come from its release page")
    check = run.find("sha256sum --check --strict")
    executable = run.find("chmod +x")
    first_use = run.find(_SIGNING_SCRIPT)
    if check < 0 or "${COSIGN_SHA256}" not in run:
        problems.append("the cosign download is not verified")
    elif not check < executable < first_use:
        problems.append("cosign can run before its checksum is verified")
    commands = _signing_steps(workflow)
    if any(not command.startswith(_ISOLATED + " ") for command in commands):
        problems.append(
            "a signing step runs without its own network namespace, keeps root,"
            " or is negated, conditional or wrapped"
        )
    order = [f"{_ISOLATED} {name} " for name in _SIGNING_ORDER]
    found = [
        next((i for i, command in enumerate(commands) if command.startswith(prefix)), None)
        for prefix in order
    ]
    for name, index in zip(_SIGNING_ORDER, found, strict=True):
        if index is None:
            problems.append(f"no isolated step runs {name!r}")
    if None not in found and found != sorted(found):
        problems.append("the steps do not run sign, verify, then the negatives")
    for command in commands:
        for output in ("/outputs/*.whl", "/outputs/frontend-build.tar.gz"):
            if output not in command:
                step = command.partition(_SIGNING_SCRIPT)[2].split("--")[0].strip()
                problems.append(f"{step!r} leaves out {output}")
    if any('--keys "$RUNNER_TEMP/' not in command for command in commands):
        problems.append("the throwaway keys are kept in the workspace")
    pack = next((line for line in _command_lines(run) if line.startswith("tar ")), "")
    for part in (".next/standalone", ".next/static", "public"):
        if part not in pack.split():
            problems.append(f"the signed frontend output leaves out {part}")
    if any("upload-artifact" in step.get("uses", "") for step in job["steps"]):
        problems.append("uploads files from the signing job")
    if _KMS_KEY.search(yaml.safe_dump(workflow)):
        problems.append("names a KMS key: the production key is for protected tags only")
    return problems


_NOT_A_FORK = (
    "github.event_name != 'pull_request' || "
    "github.event.pull_request.head.repo.full_name == github.repository"
)


def _e2e_step(workflow: dict, marker: str) -> dict:
    """The one end-to-end step whose run contains ``marker``, or an empty step."""
    steps = [s for s in workflow["jobs"]["end-to-end"]["steps"] if marker in s.get("run", "")]
    return steps[0] if len(steps) == 1 else {}


def _e2e_problems(workflow: dict) -> list[str]:
    """WI-0.10: the real model, its token as a short-lived file, the Compose stack."""
    problems = []
    job = workflow["jobs"]["end-to-end"]
    env = job.get("env", {})
    uses = {
        step["uses"].split("@")[0]: step.get("with", {}) for step in job["steps"] if "uses" in step
    }
    text = yaml.safe_dump(job)

    # Runs everywhere except on pull requests from forks; nothing else skips.
    if job.get("if") != _NOT_A_FORK:
        problems.append("the job does not skip exactly the pull requests from forks")
    if [s["if"] for s in job["steps"] if "if" in s] != ["failure()"]:
        problems.append("a step other than the failure log is conditional")

    # The token: refused when empty, written privately, gone after the download.
    token = _command_lines(_e2e_step(workflow, "umask 077").get("run", ""))
    if not token or 'if [ -z "$HF_TOKEN" ]; then' not in token or "exit 1" not in token:
        problems.append("a missing token does not fail the job")
    if """(umask 077 && printf '%s' "$HF_TOKEN" > "$RUNNER_TEMP/hf_token")""" not in token:
        problems.append("the token is not written to a private file")
    if "HF_TOKEN" in "".join(
        s.get("run", "").replace("HF_TOKEN_PATH", "")
        for s in job["steps"]
        if "umask 077" not in s.get("run", "")
    ):
        problems.append("another step uses the token itself")
    download = _e2e_step(workflow, "hf download")
    lines = _command_lines(download.get("run", ""))
    if download.get("env") != {"HF_TOKEN_PATH": "${{ runner.temp }}/hf_token"}:
        problems.append("the download does not read the token from its file")
    if lines[:2] != ["set -euo pipefail", """trap 'rm -f "$HF_TOKEN_PATH"' EXIT"""]:
        problems.append("the token file outlives the download")
    order = [s.get("run", "") for s in job["steps"]]
    if order.index(download.get("run", "")) > min(
        (i for i, run in enumerate(order) if "npm ci" in run or "docker " in run), default=0
    ):
        problems.append("frontend packages or images run while the token exists")

    # The product's own model, at one commit.
    if env.get("MODEL_NAME") != EMBEDDING_MODEL:
        problems.append("not the product's own model")
    if not re.fullmatch(r"[0-9a-f]{40}", str(env.get("MODEL_REVISION", ""))):
        problems.append("the model revision is not a full commit")
    if not any('"$MODEL_NAME" --revision "$MODEL_REVISION"' in line for line in lines):
        problems.append("the download does not use the pinned revision")

    # Never in a CI cache or an artifact (D129).
    if "actions/cache" in text or "type=gha" in text or "upload-artifact" in text:
        problems.append("caches or uploads files from the model job")
    if uses.get("astral-sh/setup-uv", {}).get("enable-cache") is not False:
        problems.append("the uv cache is on")
    node = uses.get("actions/setup-node", {})
    if "cache" in node or node.get("package-manager-cache") is not False:
        problems.append("the npm cache is on, or can turn itself on")
    if uses.get("actions/checkout", {}).get("persist-credentials") is not False:
        problems.append("the checkout keeps its credentials")

    # The real embedder, and a missing model is a failure (S-3.9).
    model_test = _e2e_step(workflow, "test_embed_real_model.py")
    if model_test.get("env", {}).get("TEST_MODEL_REQUIRED") != "1":
        problems.append("a missing model only skips the real-model test")

    # The stack on the CPU, waited for; the browser from a pinned image.
    if env.get("COMPOSE_FILE", "").split(":") != [
        "docker-compose.yml",
        "docker-compose.cpu.yml",
        "docker-compose.e2e.yml",
    ]:
        problems.append("not the Compose stack with the CPU override")
    up = _e2e_step(workflow, "docker compose up").get("run", "")
    if "--build" not in up or "--wait" not in up.split():
        problems.append("the stack is not built, or not waited for")
    image = re.fullmatch(
        r"mcr\.microsoft\.com/playwright:v([\d.]+)-noble@sha256:[0-9a-f]{64}",
        env.get("PLAYWRIGHT_IMAGE", ""),
    )
    if not image or image.group(1) != _locked_playwright():
        problems.append("the Playwright image is unpinned or not the locked version")
    run = _e2e_step(workflow, "playwright test").get("run", "")
    if '"$PLAYWRIGHT_IMAGE"' not in run or "playwright install" in text:
        problems.append("the browser does not come from the pinned image")
    return problems


def _locked_playwright() -> str:
    lock = json.loads((PROJECT_ROOT / "frontend" / "package-lock.json").read_text())
    return lock["packages"]["node_modules/@playwright/test"]["version"]


def _postgres_legs(workflow: dict) -> list[dict]:
    return workflow["jobs"]["backend-tests"]["strategy"]["matrix"]["postgres"]


def _pyproject() -> dict:
    return tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())


def _drop_step(job_name: str, word: str):
    def mutate(workflow: dict, _pyproject: dict) -> None:
        steps = workflow["jobs"][job_name]["steps"]
        steps[:] = [step for step in steps if word not in step.get("run", "")]

    return mutate


def _set(path: tuple, value):
    def mutate(workflow: dict, pyproject: dict) -> None:
        target = pyproject if path[0] == "pyproject" else workflow
        for key in path[1:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


def _replace_run(job_name: str, old: str, new: str):
    def mutate(workflow: dict, _pyproject: dict) -> None:
        for step in workflow["jobs"][job_name]["steps"]:
            if "run" in step:
                step["run"] = step["run"].replace(old, new)

    return mutate


def _edit_signing_step(marker: str, edit):
    """Rewrite the run of the one test-signing step whose run contains marker."""

    def mutate(workflow: dict, _pyproject: dict) -> None:
        steps = [
            step
            for step in workflow["jobs"]["test-signing"]["steps"]
            if marker in step.get("run", "")
        ]
        assert len(steps) == 1, f"{marker!r} matches {len(steps)} steps"
        steps[0]["run"] = edit(steps[0]["run"])

    return mutate


def _edit_e2e_step(marker: str, edit):
    """Change the one end-to-end step whose run contains marker."""

    def mutate(workflow: dict, _pyproject: dict) -> None:
        step = _e2e_step(workflow, marker)
        assert step, f"{marker!r} does not match exactly one step"
        edit(step)

    return mutate


def _e2e_uses(action: str, key: str, value):
    def mutate(workflow: dict, _pyproject: dict) -> None:
        for step in workflow["jobs"]["end-to-end"]["steps"]:
            if step.get("uses", "").startswith(action + "@"):
                step.setdefault("with", {})[key] = value

    return mutate


# name: (break, the check that must notice it)
_BREAKS = {
    "the model token in a second job": (
        _set(("ci", "jobs", "frontend-tests", "env"), {"HF_TOKEN": "${{ secrets.HF_TOKEN }}"}),
        lambda w, p: _permission_problems(w),
    ),
    "the model token for the whole job": (
        _set(("ci", "jobs", "end-to-end", "env", "HF_TOKEN"), "${{ secrets.HF_TOKEN }}"),
        lambda w, p: _permission_problems(w),
    ),
    "the model token in a second step": (
        _edit_e2e_step(
            "hf download", lambda s: s.update(env={"HF_TOKEN": "${{ secrets.HF_TOKEN }}"})
        ),
        lambda w, p: _permission_problems(w),
    ),
    "the model token in a script": (
        _edit_e2e_step(
            "umask 077", lambda s: s.update(run=s["run"] + "echo ${{ secrets.HF_TOKEN }}\n")
        ),
        lambda w, p: _permission_problems(w),
    ),
    "another secret beside the model token": (
        _edit_e2e_step("umask 077", lambda s: s["env"].update(OTHER="${{ secrets['OTHER'] }}")),
        lambda w, p: _permission_problems(w),
    ),
    "every secret at once": (
        _set(("ci", "jobs", "lint", "env", "ALL"), "${{ toJSON(secrets) }}"),
        lambda w, p: _permission_problems(w),
    ),
    "the end-to-end job on fork pull requests": (
        lambda w, p: w["jobs"]["end-to-end"].pop("if"),
        lambda w, p: _e2e_problems(w),
    ),
    "the end-to-end job on no pull request": (
        _set(("ci", "jobs", "end-to-end", "if"), "github.event_name != 'pull_request'"),
        lambda w, p: _e2e_problems(w),
    ),
    "the end-to-end test skipped by a condition": (
        _edit_e2e_step("playwright test", lambda s: s.update({"if": "success()"})),
        lambda w, p: _e2e_problems(w),
    ),
    "a missing model token tolerated": (
        _edit_e2e_step("umask 077", lambda s: s.update(run=s["run"].replace("exit 1", "exit 0"))),
        lambda w, p: _e2e_problems(w),
    ),
    "the token file readable by everyone": (
        _edit_e2e_step(
            "umask 077", lambda s: s.update(run=s["run"].replace("umask 077", "umask 022"))
        ),
        lambda w, p: _e2e_problems(w),
    ),
    "the token file kept after the download": (
        _edit_e2e_step("hf download", lambda s: s.update(run=s["run"].replace("trap", "#"))),
        lambda w, p: _e2e_problems(w),
    ),
    "the model at a moving revision": (
        _set(("ci", "jobs", "end-to-end", "env", "MODEL_REVISION"), "main"),
        lambda w, p: _e2e_problems(w),
    ),
    "the pinned revision not used": (
        _edit_e2e_step(
            "hf download",
            lambda s: s.update(run=s["run"].replace(' --revision "$MODEL_REVISION"', "")),
        ),
        lambda w, p: _e2e_problems(w),
    ),
    "a small public model instead": (
        _set(("ci", "jobs", "end-to-end", "env", "MODEL_NAME"), "sentence-transformers/x"),
        lambda w, p: _e2e_problems(w),
    ),
    "the model in a CI cache": (
        lambda w, p: w["jobs"]["end-to-end"]["steps"].append(
            {"uses": "actions/cache@" + "0" * 40, "with": {"path": "model"}}
        ),
        lambda w, p: _e2e_problems(w),
    ),
    "the uv cache in the model job": (
        _e2e_uses("astral-sh/setup-uv", "enable-cache", True),
        lambda w, p: _e2e_problems(w),
    ),
    "the npm cache in the model job": (
        _e2e_uses("actions/setup-node", "cache", "npm"),
        lambda w, p: _e2e_problems(w),
    ),
    "the npm cache left to turn itself on": (
        _e2e_uses("actions/setup-node", "package-manager-cache", True),
        lambda w, p: _e2e_problems(w),
    ),
    "a missing model only skips": (
        _edit_e2e_step("test_embed_real_model.py", lambda s: s["env"].pop("TEST_MODEL_REQUIRED")),
        lambda w, p: _e2e_problems(w),
    ),
    "the stack without the CPU override": (
        _set(
            ("ci", "jobs", "end-to-end", "env", "COMPOSE_FILE"),
            "docker-compose.yml:docker-compose.e2e.yml",
        ),
        lambda w, p: _e2e_problems(w),
    ),
    "the stack not waited for": (
        _edit_e2e_step(
            "docker compose up", lambda s: s.update(run="docker compose up --build --detach")
        ),
        lambda w, p: _e2e_problems(w),
    ),
    "the Playwright image by tag": (
        _set(
            ("ci", "jobs", "end-to-end", "env", "PLAYWRIGHT_IMAGE"),
            "mcr.microsoft.com/playwright:v1.66.0-noble",
        ),
        lambda w, p: _e2e_problems(w),
    ),
    "a browser downloaded without a pin": (
        _edit_e2e_step(
            "playwright test", lambda s: s.update(run="npx playwright install && playwright test")
        ),
        lambda w, p: _e2e_problems(w),
    ),
    "a job allowed to fail": (
        _set(("ci", "jobs", "npm-audit", "continue-on-error"), True),
        lambda w, p: _blocking_problems(w),
    ),
    "an exit code swallowed": (
        _replace_run("python-audit", "PYSEC-2026-3815", "PYSEC-2026-3815 || true"),
        lambda w, p: _blocking_problems(w),
    ),
    "an exit code swallowed by a colon": (
        _replace_run("npm-audit", "--audit-level=low", "--audit-level=low || :"),
        lambda w, p: _blocking_problems(w),
    ),
    "a job with write access": (
        _set(("ci", "jobs", "secret-scan", "permissions"), {"contents": "write"}),
        lambda w, p: _permission_problems(w),
    ),
    "a repository secret": (
        _set(("ci", "jobs", "mypy", "env", "TOKEN"), "${{ secrets.TOKEN }}"),
        lambda w, p: _permission_problems(w),
    ),
    "the postgres service removed": (
        lambda w, p: w["jobs"]["backend-tests"].pop("services"),
        lambda w, p: _postgres_problems(w),
    ),
    "one fixed postgres in both jobs": (
        _set(("ci", "jobs", "backend-tests", "services", "postgres", "image"), "postgres:18"),
        lambda w, p: _postgres_problems(w),
    ),
    "postgres 18 only": (
        lambda w, p: _postgres_legs(w).pop(),
        lambda w, p: _postgres_problems(w),
    ),
    "postgres 19 excluded": (
        _set(
            ("ci", "jobs", "backend-tests", "strategy", "matrix", "exclude"),
            [{"postgres": {"major": "19"}}],
        ),
        lambda w, p: _postgres_problems(w),
    ),
    "postgres 19 by tag only": (
        lambda w, p: _postgres_legs(w)[1].update(image="postgres:19.0-trixie"),
        lambda w, p: _postgres_problems(w),
    ),
    "a postgres 19 pre-release": (
        lambda w, p: _postgres_legs(w)[1].update(image="postgres:19rc2@sha256:" + "0" * 64),
        lambda w, p: _postgres_problems(w),
    ),
    "postgres 17 under the name 18": (
        lambda w, p: _postgres_legs(w)[0].update(image="postgres:17.9@sha256:" + "0" * 64),
        lambda w, p: _postgres_problems(w),
    ),
    "the server's major unchecked": (
        lambda w, p: next(
            s for s in w["jobs"]["backend-tests"]["steps"] if "pytest" in s.get("run", "")
        )["env"].pop("TEST_POSTGRES_MAJOR"),
        lambda w, p: _postgres_problems(w),
    ),
    "the fault tests without the server's container": (
        lambda w, p: next(
            s for s in w["jobs"]["backend-tests"]["steps"] if "pytest" in s.get("run", "")
        )["env"].pop("TEST_POSTGRES_CONTAINER"),
        lambda w, p: _postgres_problems(w),
    ),
    "a missing database only skips": (
        lambda w, p: next(
            s for s in w["jobs"]["backend-tests"]["steps"] if "pytest" in s.get("run", "")
        )["env"].pop("TEST_POSTGRES_REQUIRED"),
        lambda w, p: _postgres_problems(w),
    ),
    "mypy not strict": (
        _set(("pyproject", "tool", "mypy", "strict"), False),
        _mypy_problems,
    ),
    "mypy over a narrower path": (
        _replace_run(
            "mypy", "uv run --no-sync mypy", "uv run --no-sync mypy src/sec_semantic_search/cli"
        ),
        _mypy_problems,
    ),
    "mypy errors ignored": (
        lambda w, p: p["tool"]["mypy"]["overrides"].append(
            {"module": ["sec_semantic_search.*"], "ignore_errors": True}
        ),
        _mypy_problems,
    ),
    "mypy step removed": (_drop_step("mypy", "mypy"), _mypy_problems),
    "the gates check removed": (
        _drop_step("backend-tests", "check_gates.py"),
        lambda w, p: _gates_problems(w),
    ),
    "the gates check made optional": (
        lambda w, p: next(
            s for s in w["jobs"]["backend-tests"]["steps"] if "check_gates.py" in s.get("run", "")
        ).update({"if": "github.ref == 'refs/heads/main'"}),
        lambda w, p: _gates_problems(w),
    ),
    "the gates check pointed elsewhere": (
        _replace_run(
            "backend-tests",
            "python scripts/check_gates.py",
            "python scripts/check_gates.py --help",
        ),
        lambda w, p: _gates_problems(w),
    ),
    "python audit removed": (
        _drop_step("python-audit", "uv audit"),
        lambda w, p: _python_audit_problems(w),
    ),
    "a permanent python ignore": (
        _replace_run(
            "python-audit", "--ignore-until-fixed PYSEC-2026-311", "--ignore PYSEC-2026-311"
        ),
        lambda w, p: _python_audit_problems(w),
    ),
    "the dev extra left out": (
        _replace_run("python-audit", "uv audit --locked", "uv audit --locked --no-extra dev"),
        lambda w, p: _python_audit_problems(w),
    ),
    "npm audit of production only": (
        _replace_run(
            "npm-audit", "npm audit --audit-level=low", "npm audit --omit=dev --audit-level=low"
        ),
        lambda w, p: _npm_audit_problems(w),
    ),
    "npm audit at high only": (
        _replace_run("npm-audit", "--audit-level=low", "--audit-level=high"),
        lambda w, p: _npm_audit_problems(w),
    ),
    "a shallow secret scan": (
        _set(("ci", "jobs", "secret-scan", "steps", 0, "with", "fetch-depth"), 1),
        lambda w, p: _secret_scan_problems(w),
    ),
    "gitleaks unverified": (
        _replace_run("secret-scan", "sha256sum --check --strict", "true"),
        lambda w, p: _secret_scan_problems(w),
    ),
    "gitleaks unpinned": (
        _set(("ci", "jobs", "secret-scan", "env", "GITLEAKS_SHA256"), ""),
        lambda w, p: _secret_scan_problems(w),
    ),
    "secrets printed": (
        _replace_run("secret-scan", "--redact ", ""),
        lambda w, p: _secret_scan_problems(w),
    ),
    "a scan that never fails": (
        _replace_run("secret-scan", "--exit-code 1", "--exit-code 0"),
        lambda w, p: _secret_scan_problems(w),
    ),
    "the signing job removed": (
        lambda w, p: w["jobs"].pop("test-signing"),
        lambda w, p: _signing_problems(w),
    ),
    "cosign unverified": (
        _replace_run("test-signing", "sha256sum --check --strict", "true"),
        lambda w, p: _signing_problems(w),
    ),
    "cosign unpinned": (
        _set(("ci", "jobs", "test-signing", "env", "COSIGN_SHA256"), ""),
        lambda w, p: _signing_problems(w),
    ),
    "cosign from elsewhere": (
        _replace_run("test-signing", "https://github.com/sigstore/cosign/", "https://example.com/"),
        lambda w, p: _signing_problems(w),
    ),
    "cosign made runnable before its check": (
        _replace_run(
            "test-signing",
            'binary="$RUNNER_TEMP/cosign"',
            'binary="$RUNNER_TEMP/cosign"\nchmod +x "$binary"',
        ),
        lambda w, p: _signing_problems(w),
    ),
    "cosign through a third-party action": (
        lambda w, p: w["jobs"]["test-signing"]["steps"].insert(
            1, {"uses": "sigstore/cosign-installer@" + "0" * 40}
        ),
        lambda w, p: _signing_problems(w),
    ),
    "verification removed": (
        _drop_step("test-signing", "ci_signing.py verify"),
        lambda w, p: _signing_problems(w),
    ),
    "the tampered-artefact negative removed": (
        _drop_step("test-signing", "tampered-artefact"),
        lambda w, p: _signing_problems(w),
    ),
    "the other-root negative removed": (
        _drop_step("test-signing", "other-root"),
        lambda w, p: _signing_problems(w),
    ),
    "a negative test inverted with !": (
        _edit_signing_step("other-root", lambda run: "! " + run),
        lambda w, p: _signing_problems(w),
    ),
    "a step run without network isolation": (
        _edit_signing_step(
            "ci_signing.py verify",
            lambda run: run.replace(_ISOLATED, "python " + _SIGNING_SCRIPT),
        ),
        lambda w, p: _signing_problems(w),
    ),
    "a step that keeps root in the namespace": (
        _edit_signing_step(
            "altered-statement",
            lambda run: run.replace(
                'setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --no-new-privs -- ', ""
            ),
        ),
        lambda w, p: _signing_problems(w),
    ),
    "no-new-privs dropped": (
        _edit_signing_step("ci_signing.py sign", lambda run: run.replace(" --no-new-privs", "")),
        lambda w, p: _signing_problems(w),
    ),
    "the unnamed-release-key negative removed": (
        _drop_step("test-signing", "unnamed-release-key"),
        lambda w, p: _signing_problems(w),
    ),
    "the altered-statement negative removed": (
        _drop_step("test-signing", "altered-statement"),
        lambda w, p: _signing_problems(w),
    ),
    "a negative run on the wheel only": (
        _edit_signing_step(
            "tampered-artefact",
            lambda run: run.replace(' "$RUNNER_TEMP/outputs/frontend-build.tar.gz"', ""),
        ),
        lambda w, p: _signing_problems(w),
    ),
    "the frontend build left unsigned": (
        _edit_signing_step(
            "ci_signing.py sign",
            lambda run: run.replace(' "$RUNNER_TEMP/outputs/frontend-build.tar.gz"', ""),
        ),
        lambda w, p: _signing_problems(w),
    ),
    "the static files left out of the frontend output": (
        _replace_run("test-signing", " .next/static", ""),
        lambda w, p: _signing_problems(w),
    ),
    "keys kept in the workspace": (
        _replace_run("test-signing", '--keys "$RUNNER_TEMP/test-keys"', "--keys test-keys"),
        lambda w, p: _signing_problems(w),
    ),
    "the keys uploaded": (
        lambda w, p: w["jobs"]["test-signing"]["steps"].append(
            {"uses": "actions/upload-artifact@" + "0" * 40, "with": {"path": "test-keys"}}
        ),
        lambda w, p: _signing_problems(w),
    ),
    "a KMS key in CI": (
        _set(
            ("ci", "jobs", "test-signing", "env", "RELEASE_KEY"),
            "gcpkms://projects/p/locations/global/keyRings/r/cryptoKeys/k",
        ),
        lambda w, p: _signing_problems(w),
    ),
}


class TestCiEveryChangeChecks:
    """WI-0.5: PostgreSQL, mypy, the audits and the secret scan, all blocking."""

    @pytest.mark.security
    @pytest.mark.decision("D46")
    def test_every_check_blocks(self, ci_workflow):
        assert _blocking_problems(ci_workflow) == []

    @pytest.mark.security
    @pytest.mark.decision("D46", "D129")
    def test_read_only_and_without_credentials(self, ci_workflow):
        """No job holds a secret, but for D129's model token in one step of one job."""
        assert _permission_problems(ci_workflow) == []

    @pytest.mark.security
    @pytest.mark.decision("D46", "D129", "D34")
    def test_end_to_end_on_the_real_model_and_the_compose_stack(self, ci_workflow):
        """WI-0.10: pinned model, token as a short-lived file, no cache, fails closed."""
        assert _e2e_problems(ci_workflow) == []

    @pytest.mark.decision("D109", "D55")
    def test_backend_job_runs_on_postgresql_18_and_19(self, ci_workflow):
        assert _postgres_problems(ci_workflow) == []

    @pytest.mark.decision("D115")
    def test_mypy_strict_over_src_on_the_lock(self, ci_workflow):
        assert _mypy_problems(ci_workflow, _pyproject()) == []

    @pytest.mark.security
    @pytest.mark.decision("D46")
    def test_python_audit_covers_the_whole_lock(self, ci_workflow):
        assert _python_audit_problems(ci_workflow) == []

    @pytest.mark.security
    @pytest.mark.decision("D46")
    def test_each_ignored_advisory_has_a_written_reason(self, ci_workflow):
        """An ignored advisory is named in the job's comment block, with why."""
        ignored = re.findall(r"--ignore-until-fixed\s+(\S+)", _run_of(ci_workflow, "python-audit"))
        assert ignored, "expected the chromadb advisories (owner, 2026-12-06)"
        comments = "\n".join(
            line for line in CI_WORKFLOW.read_text().splitlines() if line.lstrip().startswith("#")
        )
        for advisory in ignored:
            assert advisory in comments, f"{advisory} is ignored without a reason"

    @pytest.mark.security
    @pytest.mark.decision("D46")
    def test_npm_audit_covers_every_package(self, ci_workflow):
        assert _npm_audit_problems(ci_workflow) == []

    @pytest.mark.security
    @pytest.mark.decision("D46")
    def test_secret_scan_covers_the_whole_history(self, ci_workflow):
        assert _secret_scan_problems(ci_workflow) == []

    @pytest.mark.security
    @pytest.mark.decision("D112")
    def test_signs_with_throwaway_keys_and_verifies_offline(self, ci_workflow):
        """WI-0.8: cosign pinned and checked; every step isolated; sign, verify, four negatives."""
        assert _signing_problems(ci_workflow) == []

    @pytest.mark.security
    @pytest.mark.decision("D118")
    def test_checks_the_gates_file(self, ci_workflow):
        """WI-0.9: the gates file's schema check runs on every change, unconditionally."""
        assert _gates_problems(ci_workflow) == []

    @pytest.mark.decision("D46", "D109", "D55", "D115", "D112", "D118", "D34", "D129")
    @pytest.mark.parametrize("name", sorted(_BREAKS))
    def test_each_check_goes_red_when_broken(self, ci_workflow, name):
        mutate, check = _BREAKS[name]
        workflow, pyproject = copy.deepcopy(ci_workflow), _pyproject()
        assert check(workflow, pyproject) == [], "the unbroken workflow must pass first"
        mutate(workflow, pyproject)
        assert check(workflow, pyproject), f"{name!r} was not noticed"


# ── Lock refresh workflow ────────────────────────────────────────────


@pytest.mark.decision("D46")
class TestLockRefreshWorkflow:
    """The scheduled job opens a pull request with the refreshed lock (S-3.9 "Locks").

    No package-index code runs next to a write token, the workflow holds no
    cloud credentials, and it never approves or merges.
    """

    @pytest.fixture
    def workflow(self) -> dict:
        return _load_workflow(LOCK_REFRESH_WORKFLOW)

    def test_runs_on_a_schedule_and_by_hand(self, workflow):
        on = _workflow_on(workflow)
        assert set(on) == {"schedule", "workflow_dispatch"}
        assert on["schedule"][0]["cron"]

    def test_is_not_named_deploy(self):
        """AD#65: the deployer's trust condition admits a workflow named deploy.yml."""
        assert LOCK_REFRESH_WORKFLOW.name != "deploy.yml"

    @pytest.mark.security
    def test_holds_no_credentials(self, workflow):
        text = LOCK_REFRESH_WORKFLOW.read_text()
        assert "id-token" not in text
        assert "secrets." not in text
        assert workflow["permissions"] == {"contents": "read"}

    @pytest.mark.security
    def test_resolving_runs_read_only_without_stored_credentials(self, workflow):
        job = workflow["jobs"]["resolve"]
        assert job["permissions"] == {"contents": "read"}
        checkout = next(s for s in job["steps"] if "actions/checkout" in s.get("uses", ""))
        assert checkout["with"]["persist-credentials"] is False
        assert checkout["with"]["ref"] == "development"
        runs = "\n".join(s.get("run", "") for s in job["steps"])
        assert "uv lock --upgrade" in runs
        setup_uv = next(s for s in job["steps"] if "setup-uv" in s.get("uses", ""))
        assert setup_uv["with"]["enable-cache"] is False

    @pytest.mark.security
    def test_writing_job_runs_no_package_code(self, workflow):
        job = workflow["jobs"]["open-pr"]
        assert job["needs"] == "resolve"
        assert job["permissions"] == {
            "contents": "write",
            "pull-requests": "write",
            "actions": "write",
        }
        uses = [s["uses"].split("@")[0] for s in job["steps"] if "uses" in s]
        assert uses == ["actions/checkout", "actions/download-artifact"]
        runs = "\n".join(s.get("run", "") for s in job["steps"])
        assert not re.search(r"(?:^|\s)(?:uv|uvx|pip3?|python3?|npm|npx)\s", runs, re.M)
        assert 'cp "$LOCK_FILE" uv.lock' in runs
        assert "git add uv.lock" in runs

    @pytest.mark.security
    def test_opens_a_pull_request_on_development_and_never_approves(self, workflow):
        step = workflow["jobs"]["open-pr"]["steps"][-1]
        assert "gh pr create --base development" in step["run"]
        assert step["env"]["BRANCH"] not in {"main", "development"}
        assert "gh pr review" not in step["run"]
        assert "--approve" not in step["run"]
        assert "gh pr merge" not in step["run"]

    def test_starts_ci_on_the_branch(self, workflow, ci_workflow):
        """GITHUB_TOKEN events start no pull_request run; workflow_dispatch is the exception."""
        step = workflow["jobs"]["open-pr"]["steps"][-1]
        assert 'gh workflow run ci.yml --ref "$BRANCH"' in step["run"]
        assert "workflow_dispatch" in _workflow_on(ci_workflow)


# ── Deploy workflow structure ────────────────────────────────────────


class TestDeployWorkflowTriggers:
    """Deploy must only run on tag push or manual dispatch — never on main push."""

    def test_name(self, deploy_workflow):
        assert deploy_workflow.get("name") == "Deploy to Cloud Run"

    @pytest.mark.security
    def test_does_not_trigger_on_branch_push(self, deploy_workflow):
        """Pushing to main must NOT deploy — only tagged releases do."""
        on = _workflow_on(deploy_workflow)
        push_config = on.get("push", {})
        # `push.branches` must not be defined (or must be empty). Only
        # `push.tags` is acceptable.
        assert "branches" not in push_config, (
            "Deploy workflow must not trigger on branch pushes — only tag pushes (v*) are allowed"
        )

    def test_triggers_on_version_tags(self, deploy_workflow):
        on = _workflow_on(deploy_workflow)
        tags = on["push"]["tags"]
        assert any(pattern.startswith("v") for pattern in tags), (
            "Deploy should trigger on semver-style tags (v*)"
        )

    def test_manual_dispatch_supported(self, deploy_workflow):
        on = _workflow_on(deploy_workflow)
        assert "workflow_dispatch" in on

    def test_dispatch_has_environment_input(self, deploy_workflow):
        on = _workflow_on(deploy_workflow)
        inputs = on["workflow_dispatch"]["inputs"]
        assert "environment" in inputs

    @pytest.mark.security
    def test_dispatch_cannot_skip_the_ci_gate(self, deploy_workflow):
        """A manual run must not deploy untested code (security audit 2026-09-16)."""
        inputs = _workflow_on(deploy_workflow)["workflow_dispatch"]["inputs"]
        assert set(inputs) == {"environment"}
        assert "skip_ci_check" not in DEPLOY_WORKFLOW.read_text()


@pytest.mark.security
class TestDeployWorkflowSecurity:
    """Deploy must use WIF, least privilege, and avoid hardcoded secrets."""

    @staticmethod
    def _authenticating_jobs(workflow: dict) -> set[str]:
        return {
            name
            for name, job in workflow["jobs"].items()
            if any(
                step.get("uses", "").startswith("google-github-actions/auth")
                for step in job.get("steps", [])
            )
        }

    def test_workflow_default_is_read_only(self, deploy_workflow):
        """No job may inherit id-token: write from the workflow level.

        Any code that runs in a job holding id-token: write can mint a
        GitHub OIDC token for this repository (security audit 2026-09-16).
        """
        assert deploy_workflow.get("permissions") == {"contents": "read"}

    def test_every_job_declares_permissions(self, deploy_workflow):
        for name, job in deploy_workflow["jobs"].items():
            assert "permissions" in job, f"deploy job {name!r} must declare its permissions"

    def test_id_token_only_where_google_auth_runs(self, deploy_workflow):
        """id-token: write exactly on the jobs that exchange it for Google credentials."""
        with_id_token = {
            name
            for name, job in deploy_workflow["jobs"].items()
            if job.get("permissions", {}).get("id-token") == "write"
        }
        assert with_id_token == self._authenticating_jobs(deploy_workflow)
        assert with_id_token == {"build", "deploy", "smoke-test"}

    def test_no_job_writes_to_the_repository(self, deploy_workflow):
        """id-token is the only write permission any deploy job holds."""
        for name, job in deploy_workflow["jobs"].items():
            for scope, level in job["permissions"].items():
                assert level == "read" or scope == "id-token", (
                    f"deploy job {name!r} holds {scope}: {level}"
                )

    def test_ci_gate_reads_checks_only(self, deploy_workflow):
        assert deploy_workflow["jobs"]["await-ci"]["permissions"] == {
            "contents": "read",
            "checks": "read",
        }

    def test_ci_gate_runs_no_action_code(self, deploy_workflow):
        """The gate must not run an action whose dependencies a SHA pin cannot freeze.

        lewagon/wait-on-check-action is a composite action that installed
        ruby/setup-ruby and actions/cache by mutable tag and ran
        ``bundle install`` at job time.
        """
        steps = deploy_workflow["jobs"]["await-ci"]["steps"]
        assert all("uses" not in step for step in steps)
        assert "lewagon/" not in DEPLOY_WORKFLOW.read_text()

    def test_ci_gate_waits_for_every_ci_job(self, deploy_workflow, ci_workflow):
        """Each CI job's rendered check name must be in the gate's list."""
        gate = deploy_workflow["jobs"]["await-ci"]["steps"][0]["run"]
        names = [name for job in ci_workflow["jobs"].values() for name in _check_names(job)]
        assert len(names) == len(CI_JOBS) + 1  # backend-tests runs twice
        for name in names:
            assert "${{" not in name
            assert f'"{name}"' in gate, f"deploy gate does not wait for {name!r}"

    def test_ci_gate_counts_github_actions_checks_only(self, deploy_workflow):
        """A check of the same name from another installed app must not pass the gate."""
        gate = deploy_workflow["jobs"]["await-ci"]["steps"][0]["run"]
        assert "app_id=15368" in gate
        assert "filter=latest" in gate
        assert '"completed success"' in gate

    def test_ci_gate_reads_context_through_env(self, deploy_workflow):
        step = deploy_workflow["jobs"]["await-ci"]["steps"][0]
        assert "${{" not in step["run"]
        assert step["env"]["SHA"] == "${{ github.sha }}"
        assert step["env"]["REPO"] == "${{ github.repository }}"

    def test_uses_workload_identity_federation(self, deploy_workflow):
        """google-github-actions/auth must be called with WIF, not a JSON key."""
        uses = _collect_uses(deploy_workflow)
        auth_refs = [u for u in uses if u.startswith("google-github-actions/auth")]
        assert len(auth_refs) >= 1, "Deploy must authenticate to GCP"

        # Walk every step and confirm `credentials_json` is never used.
        for job in deploy_workflow["jobs"].values():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("google-github-actions/auth"):
                    with_block = step.get("with", {})
                    assert "credentials_json" not in with_block, (
                        "Deploy must use workload_identity_provider — "
                        "long-lived JSON keys are forbidden"
                    )
                    assert "workload_identity_provider" in with_block
                    assert "service_account" in with_block

    def test_secrets_referenced_not_embedded(self, deploy_workflow):
        """Required GCP secrets must be pulled from ${{ secrets.* }}."""
        text = DEPLOY_WORKFLOW.read_text()
        for secret in [
            "GCP_WORKLOAD_IDENTITY_PROVIDER",
            "GCP_SERVICE_ACCOUNT",
            "GCP_PROJECT_ID",
            "GCP_REGION",
        ]:
            assert f"secrets.{secret}" in text, f"Deploy workflow must reference secrets.{secret}"

    def test_no_hardcoded_api_keys_or_encryption_keys(self, deploy_workflow):
        """Never embed API_KEY, ADMIN_API_KEY, or encryption key values."""
        text = DEPLOY_WORKFLOW.read_text()
        # These env var names are fine to reference — we only forbid
        # literal assignments like `API_KEY: somevalue` where the value
        # is a plain string (not a ${{ secrets.X }} reference).
        forbidden_patterns = [
            r'API_KEY:\s*"[^$][^"]*"',
            r'ADMIN_API_KEY:\s*"[^$][^"]*"',
            r'DB_ENCRYPTION_KEY:\s*"[^$][^"]*"',
        ]
        for pattern in forbidden_patterns:
            assert not re.search(pattern, text), (
                f"Deploy workflow appears to hardcode a secret: {pattern}"
            )

    def test_concurrency_does_not_cancel_in_progress(self, deploy_workflow):
        """Deploys must serialise — never cancel an in-flight deploy."""
        concurrency = deploy_workflow.get("concurrency", {})
        assert concurrency.get("cancel-in-progress") is False


class TestDeployWorkflowJobs:
    """The deploy workflow must sequence: await-ci → build → deploy → smoke-test."""

    def test_has_await_ci_gate(self, deploy_workflow):
        assert "await-ci" in deploy_workflow["jobs"]

    def test_build_job_depends_on_await_ci(self, deploy_workflow):
        build = deploy_workflow["jobs"]["build"]
        assert "await-ci" in build.get("needs", [])

    @pytest.mark.security
    def test_ci_gate_always_runs_and_blocks(self, deploy_workflow):
        """No condition may skip the gate or let the build run past a failed one."""
        jobs = deploy_workflow["jobs"]
        assert "if" not in jobs["await-ci"]
        assert "if" not in jobs["build"]

    def test_deploy_job_depends_on_build(self, deploy_workflow):
        deploy = deploy_workflow["jobs"]["deploy"]
        assert "build" in deploy.get("needs", [])

    def test_smoke_test_depends_on_deploy(self, deploy_workflow):
        smoke = deploy_workflow["jobs"]["smoke-test"]
        assert "deploy" in smoke.get("needs", [])

    @pytest.mark.security
    def test_deploy_uses_environment_protection(self, deploy_workflow):
        """GitHub environments can require reviewer approval before deploy."""
        deploy = deploy_workflow["jobs"]["deploy"]
        env = deploy.get("environment", {})
        # Can be a string or an object.
        if isinstance(env, dict):
            assert "name" in env
        else:
            assert env

    def test_smoke_test_hits_api_health(self, deploy_workflow):
        """Post-deploy verification must call the unauthenticated health endpoint."""
        runs = _collect_run_blocks(deploy_workflow)
        combined = "\n".join(runs)
        assert "/api/health" in combined

    def test_build_sets_cuda_torch_index(self, deploy_workflow):
        """API image must be built with the CUDA torch wheel for L4 GPU."""
        build = deploy_workflow["jobs"]["build"]
        env = build.get("env", {})
        assert env.get("TORCH_INDEX_URL") == "https://download.pytorch.org/whl/cu124"

    @pytest.mark.security
    def test_builds_run_as_the_build_account(self, deploy_workflow):
        """Only sec-search-build can read the Hugging Face token (audit 2026-09-28).

        Without --service-account, Cloud Build runs as the Compute Engine
        default account, which the frontend service used to run as too.
        """
        build = deploy_workflow["jobs"]["build"]
        assert build["env"]["BUILD_SERVICE_ACCOUNT_NAME"] == "sec-search-build"
        submits = [
            run for run in _collect_run_blocks({"jobs": {"build": build}}) if "builds submit" in run
        ]
        assert len(submits) == 2
        for run in submits:
            assert (
                '--service-account="projects/${PROJECT_ID}/serviceAccounts/'
                '${BUILD_SERVICE_ACCOUNT_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"'
            ) in run
            # A user-specified build account requires an explicit logging mode.
            assert "logging: CLOUD_LOGGING_ONLY" in run

    def test_deploy_reuses_gcloud_deploy_script(self, deploy_workflow):
        """Single source of truth: reuse scripts/gcloud-deploy.sh."""
        runs = _collect_run_blocks(deploy_workflow)
        combined = "\n".join(runs)
        assert "scripts/gcloud-deploy.sh deploy" in combined

    def test_no_demo_reset_scheduler(self, deploy_workflow):
        """Demo data is ephemeral on Cloud Run; there is no reset job to schedule (F-03)."""
        combined = "\n".join(_collect_run_blocks(deploy_workflow))
        assert "gcloud-deploy.sh scheduler" not in combined


# ── Action version pinning (supply chain) ────────────────────────────


@pytest.mark.security
class TestActionPinning:
    """Third-party actions must be pinned to full commit SHAs."""

    _FORBIDDEN_REFS = {"@main", "@master", "@latest"}
    _SHA_RE = re.compile(r"@[0-9a-f]{40}\b")

    @pytest.mark.parametrize("workflow_path", ALL_WORKFLOWS, ids=lambda p: p.name)
    def test_no_floating_action_refs(self, workflow_path):
        workflow = _load_workflow(workflow_path)
        uses = _collect_uses(workflow)
        for ref in uses:
            for forbidden in self._FORBIDDEN_REFS:
                assert forbidden not in ref, (
                    f"{workflow_path.name}: action {ref!r} uses a floating "
                    f"tag ({forbidden}) — pin to a specific version"
                )

    @pytest.mark.parametrize("workflow_path", ALL_WORKFLOWS, ids=lambda p: p.name)
    def test_actions_have_explicit_version(self, workflow_path):
        """Every `uses:` must have a @version suffix."""
        workflow = _load_workflow(workflow_path)
        uses = _collect_uses(workflow)
        for ref in uses:
            # Local actions (./path/to/action) are exempt.
            if ref.startswith("./"):
                continue
            assert "@" in ref, f"{workflow_path.name}: action {ref!r} has no version pin"

    @pytest.mark.parametrize("workflow_path", ALL_WORKFLOWS, ids=lambda p: p.name)
    def test_actions_pinned_to_full_sha(self, workflow_path):
        """Every third-party action must be pinned to a full 40-char SHA.

        Tag-only pins (e.g. ``@v4``) are mutable — a compromised upstream
        can silently change what they point to. SHA pinning is the only
        immutable reference. Version comments (``# v4.2.2``) are allowed
        alongside the SHA for readability.
        """
        workflow = _load_workflow(workflow_path)
        uses = _collect_uses(workflow)
        for ref in uses:
            if ref.startswith("./"):
                continue
            assert self._SHA_RE.search(ref), (
                f"{workflow_path.name}: action {ref!r} is not pinned to a "
                f"full commit SHA — use owner/repo@<sha> # <tag> format"
            )


# ── Script-injection protection ──────────────────────────────────────


@pytest.mark.security
class TestScriptInjection:
    """Guard against command injection via attacker-controlled GitHub context.

    GitHub's security advisory on script injection warns that inlining
    `${{ github.event.pull_request.title }}` (or similar) into a `run:`
    block lets an attacker embed shell metacharacters in a PR title. The
    safe pattern is to pass untrusted data through `env:` instead.
    """

    # github context fields that are attacker-controlled.
    _UNSAFE_CONTEXT_FIELDS = [
        "github.event.issue.title",
        "github.event.issue.body",
        "github.event.pull_request.title",
        "github.event.pull_request.body",
        "github.event.pull_request.head.ref",
        "github.event.pull_request.head.label",
        "github.event.comment.body",
        "github.event.review.body",
        "github.event.review_comment.body",
        "github.event.pages",
        "github.event.commits",
        "github.head_ref",
    ]

    @pytest.mark.parametrize("workflow_path", ALL_WORKFLOWS, ids=lambda p: p.name)
    def test_no_untrusted_context_in_run_blocks(self, workflow_path):
        """Untrusted github.* fields must never appear inside `run:`."""
        workflow = _load_workflow(workflow_path)
        for job_name, job in workflow["jobs"].items():
            for i, step in enumerate(job.get("steps", [])):
                run_script = step.get("run", "")
                for unsafe in self._UNSAFE_CONTEXT_FIELDS:
                    assert unsafe not in run_script, (
                        f"{workflow_path.name}::{job_name}::step[{i}] "
                        f"inlines {unsafe} into a run: block. "
                        "Pass it through `env:` instead."
                    )

    @pytest.mark.parametrize("workflow_path", ALL_WORKFLOWS, ids=lambda p: p.name)
    def test_no_step_outputs_in_run_blocks(self, workflow_path):
        """Step outputs must be passed via env:, not inlined in run: scripts.

        Even when the source is trusted (e.g. gcloud output), inlining
        ``${{ steps.*.outputs.* }}`` in ``run:`` blocks is fragile — values
        containing shell metacharacters can break the script. The ``env:``
        indirection is both safer and consistent with the project's
        script-injection guard (AGENT.md rule #41).
        """
        workflow = _load_workflow(workflow_path)
        step_output_re = re.compile(r"\$\{\{\s*steps\.[^}]+\.outputs\.")
        for job_name, job in workflow["jobs"].items():
            for i, step in enumerate(job.get("steps", [])):
                run_script = step.get("run", "")
                assert not step_output_re.search(run_script), (
                    f"{workflow_path.name}::{job_name}::step[{i}] "
                    f"inlines steps.*.outputs.* into a run: block. "
                    "Pass it through `env:` instead."
                )


# ── Cross-workflow consistency ───────────────────────────────────────


class TestWorkflowConsistency:
    """Deploy invariants that depend on the rest of the repo."""

    def test_gcloud_deploy_script_is_executable(self):
        """Deploy workflow depends on scripts/gcloud-deploy.sh being runnable."""
        script = PROJECT_ROOT / "scripts" / "gcloud-deploy.sh"
        assert script.exists()
        assert script.stat().st_mode & 0o111

    def test_dockerfile_api_exists(self):
        """Build step references Dockerfile.api."""
        assert (PROJECT_ROOT / "Dockerfile.api").exists()

    def test_dockerfile_frontend_exists(self):
        """Build step references Dockerfile.frontend."""
        assert (PROJECT_ROOT / "Dockerfile.frontend").exists()

    def test_node_version_matches_dockerfile(self, ci_workflow):
        """CI Node major version must match Dockerfile.frontend base image."""
        dockerfile = (PROJECT_ROOT / "Dockerfile.frontend").read_text()
        match = re.search(r"node:(\d+)\.", dockerfile)
        assert match is not None, "Cannot parse Node version from Dockerfile"
        dockerfile_major = match.group(1)

        ci_node = ci_workflow["jobs"]["frontend-tests"]["strategy"]["matrix"]["node-version"]
        assert str(dockerfile_major) in [str(v) for v in ci_node], (
            f"CI Node version {ci_node} does not match Dockerfile "
            f"base image (node:{dockerfile_major}.x)"
        )

    def test_python_version_matches_pyproject(self, ci_workflow):
        """CI Python must satisfy pyproject.toml's requires-python."""
        pyproject = (PROJECT_ROOT / "pyproject.toml").read_text()
        floor = re.search(r'^requires-python = ">=(\d+)\.(\d+)"$', pyproject, re.M)
        assert floor is not None, "Cannot parse requires-python from pyproject.toml"
        minimum = tuple(int(n) for n in floor.groups())

        ci_python = ci_workflow["jobs"]["backend-tests"]["strategy"]["matrix"]["python-version"]
        # Every version must meet the floor (versions may carry a patch).
        assert ci_python
        assert all(tuple(int(n) for n in str(v).split(".")[:2]) >= minimum for v in ci_python), (
            f"CI Python versions {ci_python} must meet requires-python >={floor[1]}.{floor[2]}"
        )


# ── GitHub-side deploy protection ────────────────────────────────────

_GH_STUB = """#!/usr/bin/env bash
# Records each call (arguments separated by 0x1f) and every --input body.
{ printf '%s\\x1f' "$@"; printf '\\n'; } >> "$GH_LOG"
for arg in "$@"; do
    if [ "$arg" = "--input" ]; then { cat; printf '\\n\\x1e\\n'; } >> "$GH_BODIES"; fi
done
case "$*" in
    "api user --jq .login") echo the-owner ;;
    "api users/"*) echo "${STUB_USER_ID:-4242}" ;;
    "api --paginate repos/"*"/rulesets --jq"*) printf '%s\\n' ${STUB_RULESET_ID:-} ;;
    "api --paginate repos/"*"/deployment-branch-policies --jq"*) printf '%s\\n' "${STUB_POLICIES:-}" ;;
esac
exit 0
"""


@pytest.mark.security
class TestDeployProtectionScript:
    """scripts/github-protect-deploy.sh, run against a stub gh.

    Security audit 2026-09-16: any collaborator with write access could
    deploy with a v* tag push.
    """

    SCRIPT = PROJECT_ROOT / "scripts" / "github-protect-deploy.sh"

    def _run(self, tmp_path, **env_overrides):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "gh"
        stub.write_text(_GH_STUB)
        stub.chmod(0o755)
        log, bodies = tmp_path / "gh.log", tmp_path / "gh.bodies"
        log.write_text("")
        bodies.write_text("")
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GH_LOG": str(log),
            "GH_BODIES": str(bodies),
            "GITHUB_REPOSITORY": "Owner/Repo",
        }
        env.update(env_overrides)
        result = subprocess.run(
            ["bash", str(self.SCRIPT)], env=env, capture_output=True, text=True, timeout=30
        )
        calls = [line.split("\x1f")[:-1] for line in log.read_text().splitlines()]
        writes = [c for c in calls if "--input" in c]
        payloads = [json.loads(b) for b in bodies.read_text().split("\n\x1e\n") if b.strip()]
        return result, calls, list(zip(writes, payloads, strict=True))

    @staticmethod
    def _write(writes, method: str, path: str):
        (payload,) = [p for call, p in writes if call[1:4] == ["--method", method, path]]
        return payload

    def test_script_is_executable(self):
        assert self.SCRIPT.stat().st_mode & 0o111

    def test_succeeds_against_stub(self, tmp_path):
        result, _, _ = self._run(tmp_path)
        assert result.returncode == 0, result.stderr

    def test_only_admins_may_create_move_or_delete_release_tags(self, tmp_path):
        _, _, writes = self._run(tmp_path)
        ruleset = self._write(writes, "POST", "repos/Owner/Repo/rulesets")
        assert ruleset["target"] == "tag"
        assert ruleset["enforcement"] == "active"
        assert ruleset["conditions"]["ref_name"]["include"] == [
            "refs/tags/v*",
            "refs/tags/v*/**/*",
        ]
        assert {r["type"] for r in ruleset["rules"]} == {"creation", "update", "deletion"}
        assert ruleset["bypass_actors"] == [
            {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
        ]

    def test_ruleset_covers_every_tag_the_wif_condition_accepts(self, tmp_path):
        """Only admins may create a tag that can obtain Google credentials.

        Security review 2026-10-01: rulesets match with Ruby's File.fnmatch and
        FNM_PATHNAME ("*" stops at "/"), so "refs/tags/v*" left "refs/tags/vx/evil"
        to any writer while the provider accepted it.
        """
        deployer = (PROJECT_ROOT / "scripts" / "gcloud-setup-deployer.sh").read_text()
        (ref_regex,) = re.findall(r"assertion\.ref\.matches\('([^']+)'\)", deployer)
        ref_regex = ref_regex.replace("\\$", "$")
        _, _, writes = self._run(tmp_path)
        ruleset = self._write(writes, "POST", "repos/Owner/Repo/rulesets")
        patterns = ruleset["conditions"]["ref_name"]["include"]

        def fnmatch_pathname(pattern: str, ref: str) -> bool:
            rx = re.escape(pattern).replace(r"\*\*/", "(?:[^/]+/)*").replace(r"\*", "[^/]*")
            return re.fullmatch(rx, ref) is not None

        tags = ["v1", "v1.2.3", "v0.2.0-rc1", "vx/evil", "v1/a/b", "v", "x1", "release/v1"]
        for tag in tags:
            ref = f"refs/tags/{tag}"
            admin_only = any(fnmatch_pathname(p, ref) for p in patterns)
            if re.search(ref_regex, ref):
                assert admin_only, f"{ref} gets credentials but is not admin-only"
            if tag.startswith("v"):
                assert admin_only, f"{ref} starts with v but is not admin-only"

    def test_existing_ruleset_is_updated_in_place(self, tmp_path):
        _, calls, writes = self._run(tmp_path, STUB_RULESET_ID="77")
        assert self._write(writes, "PUT", "repos/Owner/Repo/rulesets/77")["target"] == "tag"
        assert ["api", "--method", "POST", "repos/Owner/Repo/rulesets"] not in [
            c[:4] for c in calls
        ]

    def test_production_requires_review_admins_cannot_bypass(self, tmp_path):
        _, _, writes = self._run(tmp_path)
        env = self._write(writes, "PUT", "repos/Owner/Repo/environments/production")
        assert env["reviewers"] == [{"type": "User", "id": 4242}]
        assert env["can_admins_bypass"] is False
        assert env["deployment_branch_policy"] == {
            "protected_branches": False,
            "custom_branch_policies": True,
        }

    def test_default_reviewer_is_the_authenticated_user(self, tmp_path):
        _, calls, _ = self._run(tmp_path)
        assert ["api", "user", "--jq", ".login"] in calls
        assert ["api", "users/the-owner", "--jq", ".id"] in calls

    def test_named_reviewers(self, tmp_path):
        _, calls, writes = self._run(tmp_path, DEPLOY_REVIEWERS="alice,bob-2")
        assert ["api", "user", "--jq", ".login"] not in calls
        env = self._write(writes, "PUT", "repos/Owner/Repo/environments/production")
        assert len(env["reviewers"]) == 2

    def test_adds_tag_deployment_policy(self, tmp_path):
        _, calls, _ = self._run(tmp_path)
        (policy,) = [c for c in calls if c[-4:] == ["-f", "name=v*", "-f", "type=tag"]]
        assert policy[3] == "repos/Owner/Repo/environments/production/deployment-branch-policies"

    def test_existing_tag_policy_not_duplicated(self, tmp_path):
        result, calls, _ = self._run(tmp_path, STUB_POLICIES="tag v*")
        assert not [c for c in calls if "type=tag" in c]
        assert "WARNING" not in result.stdout

    def test_warns_about_other_deployment_sources(self, tmp_path):
        result, _, _ = self._run(tmp_path, STUB_POLICIES="tag v*\nbranch main")
        assert "WARNING" in result.stdout
        assert "  - branch main" in result.stdout

    @pytest.mark.parametrize(
        "env",
        [
            {"GITHUB_REPOSITORY": 'Owner/Repo" || true'},
            {"DEPLOY_REVIEWERS": 'alice,"bob"'},
            {"DEPLOY_REVIEWERS": "a,b,c,d,e,f,g"},
        ],
    )
    def test_rejects_unsafe_input_before_writing(self, tmp_path, env):
        """Values reach JSON bodies and API paths; nothing is written if one is malformed."""
        result, calls, writes = self._run(tmp_path, **env)
        assert result.returncode != 0
        assert writes == []
        assert not [c for c in calls if "--method" in c]
