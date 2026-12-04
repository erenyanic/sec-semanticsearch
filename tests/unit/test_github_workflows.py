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

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

# ── Paths ────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = PROJECT_ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS_DIR / "ci.yml"
DEPLOY_WORKFLOW = WORKFLOWS_DIR / "deploy.yml"
LOCK_REFRESH_WORKFLOW = WORKFLOWS_DIR / "lock-refresh.yml"
ALL_WORKFLOWS = sorted(WORKFLOWS_DIR.glob("*.yml"))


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

    def test_has_three_independent_jobs(self, ci_workflow):
        jobs = ci_workflow["jobs"]
        assert set(jobs.keys()) == {"backend-tests", "frontend-tests", "lint"}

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
    def test_python_3_12(self, backend_job):
        """CI runs the latest Python 3.12, the one Dockerfile.api uses (D127)."""
        matrix = backend_job["strategy"]["matrix"]["python-version"]
        dockerfile = (PROJECT_ROOT / "Dockerfile.api").read_text()
        image_pythons = set(re.findall(r"^FROM python:(3\.12\.\d+)-slim@", dockerfile, re.M))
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

    def test_does_not_install_encryption_extra(self, ci_workflow):
        """The pysqlcipher3 build is expensive and unnecessary for CI.

        Encryption tests mock `pysqlcipher3` via sys.modules, so they
        work without the real library. Installing the encryption extra
        would require apt-get install libsqlcipher-dev, slowing builds.
        """
        run_blocks = "\n".join(
            step.get("run", "") for step in _steps_of(ci_workflow, "backend-tests")
        )
        assert ".[encryption]" not in run_blocks
        assert ".[dev,encryption]" not in run_blocks
        assert "--extra encryption" not in run_blocks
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
        for job in ci_workflow["jobs"].values():
            name = job["name"]
            for key, values in job.get("strategy", {}).get("matrix", {}).items():
                name = name.replace(f"${{{{ matrix.{key} }}}}", str(values[0]))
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
        assert 'requires-python = ">=3.12"' in pyproject

        ci_python = ci_workflow["jobs"]["backend-tests"]["strategy"]["matrix"]["python-version"]
        # At least one version must be 3.12 or newer (versions may carry a patch).
        assert any(tuple(int(n) for n in str(v).split(".")[:2]) >= (3, 12) for v in ci_python), (
            f"CI Python versions {ci_python} must include >=3.12"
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
