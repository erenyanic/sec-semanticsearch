"""
Static tests for the hash-pinned lock (D46) and the Python version (D127).

``uv.lock`` is the project's one lock: every direct and indirect Python
dependency, with hashes, torch from the PyTorch CPU index only. CI and
``Dockerfile.api`` install only from it, so the tests run on the shipped
versions (S-3.9 false green 3). Every base image is pinned by digest
(S-3.1). Each check has a negative test that feeds it the broken shape.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from tests.helpers import load_compose

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCK = PROJECT_ROOT / "uv.lock"
PYPROJECT = PROJECT_ROOT / "pyproject.toml"
WORKFLOWS = sorted((PROJECT_ROOT / ".github" / "workflows").glob("*.yml"))
DOCKERFILES = sorted(PROJECT_ROOT.glob("Dockerfile*"))
COMPOSE_FILES = sorted(PROJECT_ROOT.glob("docker-compose*.yml"))

PYPI = "https://pypi.org/simple"
TORCH_INDEX = "https://download.pytorch.org/whl/cpu"
PROJECT_NAME = "sec-semantic-search"
PYTHON_VERSION = "3.13.18"  # the latest 3.13 at the end of step 1 (D127)

_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_PIN = re.compile(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^;\s]+)")


# ── Helpers: what the build and CI run ───────────────────────────────


def _lock() -> dict:
    return tomllib.loads(LOCK.read_text())


def _pyproject() -> dict:
    return tomllib.loads(PYPROJECT.read_text())


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _direct_requirements() -> list[str]:
    """Every requirement pyproject.toml names: dependencies, extras, groups."""
    data = _pyproject()
    project = data["project"]
    reqs = list(project["dependencies"])
    for extra in project.get("optional-dependencies", {}).values():
        reqs += extra
    for group in data.get("dependency-groups", {}).values():
        reqs += [r for r in group if isinstance(r, str)]
    return reqs


def _dockerfile_instructions(text: str) -> list[str]:
    """Instructions with continuation lines joined and comments dropped."""
    joined = re.sub(r"\\\n", " ", text)
    lines = [line.strip() for line in joined.splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def _workflow_run_blocks(path: Path) -> list[str]:
    workflow = yaml.safe_load(path.read_text())
    return [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "run" in step
    ]


def _shell_commands(script: str) -> list[str]:
    """Split a shell script into commands at newlines, `&&`, `||` and `;`."""
    script = re.sub(r"\\\n", " ", script)
    return [c.strip() for c in re.split(r"\n|&&|\|\||;", script) if c.strip()]


# Commands that put Python packages into an environment. Only two forms are
# allowed: `uv sync --locked` (installs exactly the lock) and installing the
# project's own wheel with --no-deps. `uv lock` resolves without installing.
_INSTALLERS = re.compile(
    r"\b(?:pip3?|pipx|easy_install|uvx|conda|mamba|poetry|pdm)\b"
    r"|\buv\s+(?:pip|add|tool|run\s+[^\n]*--with|sync|build)\b"
)


def installs_outside_the_lock(command: str) -> bool:
    """True if ``command`` installs or builds Python packages outside uv.lock."""
    if not _INSTALLERS.search(command):
        return False
    if re.search(r"\buv\s+sync\b", command):
        return "--locked" not in command and "--frozen" not in command
    if re.search(r"\buv\s+build\b", command):
        # Isolated builds fetch the build backend from the index.
        return "--no-build-isolation" not in command
    if re.search(r"\buv\s+pip\s+install\b", command):
        return not ("--no-deps" in command and "/tmp/wheels/" in command)
    if re.search(r"\buv\s+run\b", command):
        return True  # `uv run --with` adds packages from outside the lock
    return True


def images_without_digest(dockerfile: str) -> list[str]:
    """External image references in a Dockerfile that are not pinned by digest."""
    stages: set[str] = set()
    missing: list[str] = []
    for line in _dockerfile_instructions(dockerfile):
        refs: list[str] = []
        stage = re.match(r"FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
        if stage:
            refs.append(stage.group(1))
        refs += re.findall(r"--from=([^\s,]+)", line)
        refs += re.findall(r"--mount=[^\s]*\bfrom=([^\s,]+)", line)
        for ref in refs:
            if ref in stages or ref == "scratch" or ref.isdigit():
                continue
            if not _DIGEST.search(ref):
                missing.append(ref)
        if stage and stage.group(2):
            stages.add(stage.group(2))
    return missing


def compose_images_without_digest(compose: str) -> list[str]:
    services = load_compose(compose).get("services", {})
    return [
        f"{name}: {svc['image']}"
        for name, svc in services.items()
        if "image" in svc and not _DIGEST.search(svc["image"])
    ]


def extra_index_urls(text: str) -> bool:
    """True if pip's or uv's extra-index option appears in ``text``."""
    return bool(re.search(r"extra[-_]index[-_]url|UV_EXTRA_INDEX_URL|PIP_EXTRA_INDEX_URL", text))


# ── The lock file ────────────────────────────────────────────────────


@pytest.mark.decision("D46")
class TestLockFile:
    def test_lock_exists_and_is_not_ignored(self):
        assert LOCK.exists(), "uv.lock is the project's one lock and must be tracked"
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "uv.lock"], cwd=PROJECT_ROOT, check=False
        )
        assert ignored.returncode == 1, "uv.lock is gitignored"

    def test_lock_is_sent_to_the_image_build(self):
        patterns = [
            line.strip()
            for line in (PROJECT_ROOT / ".dockerignore").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        excluded = False
        for pattern in patterns:  # later patterns override earlier ones
            negated = pattern.startswith("!")
            if fnmatch.fnmatch("uv.lock", pattern.lstrip("!").rstrip("/")):
                excluded = not negated
        assert not excluded, ".dockerignore keeps uv.lock out of the build context"

    @pytest.mark.security
    def test_every_artifact_has_a_hash(self):
        for package in _lock()["package"]:
            if "registry" not in package.get("source", {}):
                continue
            artifacts = package.get("wheels", []) + (
                [package["sdist"]] if "sdist" in package else []
            )
            assert artifacts, f"{package['name']} has no artifact in the lock"
            for artifact in artifacts:
                assert artifact.get("hash", "").startswith("sha256:"), (
                    f"{package['name']} {package['version']}: an artifact has no sha256"
                )

    @pytest.mark.security
    def test_packages_come_only_from_pypi_and_the_torch_index(self):
        """torch only from its own index; nothing else from it; no URL, git or path sources."""
        for package in _lock()["package"]:
            source = package["source"]
            name = package["name"]
            if name == PROJECT_NAME:
                assert set(source) <= {"editable", "virtual"}, source
                continue
            expected = TORCH_INDEX if name == "torch" else PYPI
            assert source == {"registry": expected}, f"{name} comes from {source}"

    def test_lock_has_torch_for_linux_from_the_cpu_index(self):
        torch = [p for p in _lock()["package"] if p["name"] == "torch"]
        linux = [w for p in torch for w in p.get("wheels", []) if "manylinux" in w["url"]]
        assert linux, "no Linux torch wheel in the lock"
        # The index links its wheels on PyTorch's own CDN host.
        hosts = (
            "https://download.pytorch.org/whl/cpu/",
            "https://download-r2.pytorch.org/whl/cpu/",
        )
        assert all(w["url"].startswith(hosts) for w in linux)
        assert all("%2Bcpu" in w["url"] or "+cpu" in w["url"] for w in linux)


# ── pyproject.toml: pins and indexes ─────────────────────────────────


@pytest.mark.decision("D46")
class TestPins:
    def test_every_requirement_is_pinned_exactly(self):
        for req in _direct_requirements():
            assert _PIN.match(req), f"{req!r} is not pinned with =="

    def test_pins_match_the_lock(self):
        locked: dict[str, set[str]] = {}
        for package in _lock()["package"]:
            locked.setdefault(package["name"], set()).add(package["version"].split("+")[0])
        for req in _direct_requirements():
            name, version = _PIN.match(req).groups()
            assert version in locked.get(_normalize(name), set()), (
                f"{req!r} does not match uv.lock ({locked.get(_normalize(name))})"
            )

    def test_install_groups_repeat_the_runtime_pins(self):
        """The `torch` group installs the image's first layer; it must be the same torch."""
        data = _pyproject()
        runtime = {_PIN.match(r).group(1): r for r in data["project"]["dependencies"]}
        assert data["dependency-groups"]["torch"] == [runtime["torch"]]

    def test_build_backend_is_pinned_and_in_the_lock_group(self):
        data = _pyproject()
        assert data["build-system"]["requires"] == ["hatchling==1.33.0"]
        assert "hatchling==1.33.0" in data["dependency-groups"]["build"]
        assert data["tool"]["uv"]["no-build-isolation-package"] == [PROJECT_NAME]

    def test_the_audit_versions_are_pinned(self):
        """S-2.13 d: the embedding stack is pinned to exact, chosen versions.

        sentence-transformers and transformers moved past the concurrency
        runs' 5.4.1 and 5.5.4 for security fixes (owner, 2026-12-06, WI-0.5;
        2026-12-22), tokenizers with transformers, which requires 0.23.
        """
        deps = _pyproject()["project"]["dependencies"]
        for pin in ("sentence-transformers==5.6.0", "transformers==5.25.0", "tokenizers==0.23.3"):
            assert pin in deps

    @pytest.mark.security
    def test_torch_index_is_explicit_and_cpu_only(self):
        uv = _pyproject()["tool"]["uv"]
        assert uv["sources"] == {"torch": {"index": "pytorch-cpu"}}
        assert uv["index"] == [{"name": "pytorch-cpu", "url": TORCH_INDEX, "explicit": True}]
        assert uv.get("index-strategy", "first-index") == "first-index"
        for key in ("extra-index-url", "index-url", "find-links"):
            assert key not in uv


# ── Every install goes through the lock ──────────────────────────────


@pytest.mark.decision("D46")
class TestInstallsComeFromTheLock:
    @pytest.mark.security
    @pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
    def test_dockerfiles_install_only_from_the_lock(self, dockerfile):
        for line in _dockerfile_instructions(dockerfile.read_text()):
            if line.upper().startswith("RUN "):
                for command in _shell_commands(line):
                    assert not installs_outside_the_lock(command), (
                        f"{dockerfile.name}: {command!r} installs outside uv.lock"
                    )

    @pytest.mark.security
    @pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
    def test_workflows_install_only_from_the_lock(self, workflow):
        for script in _workflow_run_blocks(workflow):
            for command in _shell_commands(script):
                assert not installs_outside_the_lock(command), (
                    f"{workflow.name}: {command!r} installs outside uv.lock"
                )

    def test_dockerfile_api_and_ci_both_sync_the_lock(self):
        api = (PROJECT_ROOT / "Dockerfile.api").read_text()
        assert "uv sync --locked" in api
        ci = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"
        jobs = yaml.safe_load(ci.read_text())["jobs"]
        for job in ("backend-tests", "lint"):
            runs = "\n".join(s.get("run", "") for s in jobs[job]["steps"])
            assert "uv sync --locked --extra dev" in runs, job

    def test_lock_is_copied_before_the_dependency_layers(self):
        builder = _dockerfile_instructions((PROJECT_ROOT / "Dockerfile.api").read_text())
        copy_lock = next(
            i for i, line in enumerate(builder) if re.match(r"COPY .*\buv\.lock\b", line)
        )
        first_sync = next(i for i, line in enumerate(builder) if "uv sync" in line)
        source = next(i for i, line in enumerate(builder) if line.startswith("COPY src/"))
        assert copy_lock < first_sync < source

    @pytest.mark.parametrize(
        "command",
        [
            "pip install requests",
            "python -m pip install --upgrade pip",
            "pip install ruff==0.15.5",
            'pip install --index-url "$TORCH_INDEX_URL" "torch>=2.10.0"',
            "pip install --no-cache-dir -r /tmp/requirements.txt",
            "pip wheel --no-deps --wheel-dir /wheels .",
            "uv pip install torch",
            "uv pip install --no-deps somepackage",
            "uv sync --extra dev",
            "uv add requests",
            "uv tool install ruff",
            "uvx ruff check src",
            "uv run --with ruff ruff check src",
            "uv build --wheel .",
            "pipx run ruff",
        ],
    )
    def test_detector_flags_installs_outside_the_lock(self, command):
        assert installs_outside_the_lock(command)

    @pytest.mark.parametrize(
        "command",
        [
            "uv sync --locked --extra dev",
            "uv sync --frozen --no-install-project",
            "uv lock --upgrade",
            "uv run --no-sync pytest tests/ -q",
            "uv build --wheel --no-build-isolation --python /opt/build/bin/python --out-dir /wheels .",
            "uv pip install --no-cache --no-deps --python /opt/venv/bin/python /tmp/wheels/*.whl",
            "npm ci --ignore-scripts",
        ],
    )
    def test_detector_allows_locked_installs(self, command):
        assert not installs_outside_the_lock(command)


# ── Base images by digest ────────────────────────────────────────────


@pytest.mark.decision("D46")
class TestImageDigests:
    @pytest.mark.security
    @pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
    def test_dockerfile_images_are_pinned_by_digest(self, dockerfile):
        assert images_without_digest(dockerfile.read_text()) == []

    @pytest.mark.security
    @pytest.mark.parametrize("compose", COMPOSE_FILES, ids=lambda p: p.name)
    def test_compose_images_are_pinned_by_digest(self, compose):
        assert compose_images_without_digest(compose.read_text()) == []

    def test_every_dockerfile_and_compose_file_is_checked(self):
        names = {p.name for p in DOCKERFILES + COMPOSE_FILES}
        assert {
            "Dockerfile.api",
            "Dockerfile.frontend",
            "docker-compose.yml",
            "docker-compose.cpu.yml",
            "docker-compose.e2e.yml",
        } <= names

    @pytest.mark.parametrize(
        "dockerfile",
        [
            "FROM python:3.13.18-slim AS builder",
            "FROM python:3.13.18-slim@sha256:abc AS builder",
            "FROM node@sha256:" + "0" * 63 + " AS deps",
            "FROM --platform=linux/amd64 nginx:1.27.5-alpine",
            "FROM python@sha256:"
            + "0" * 64
            + " AS b\nCOPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /bin/uv",
            "FROM python@sha256:"
            + "0" * 64
            + " AS b\nRUN --mount=from=ghcr.io/astral-sh/uv:latest,source=/uv,target=/bin/uv uv --version",
        ],
    )
    def test_detector_flags_images_without_digest(self, dockerfile):
        assert images_without_digest(dockerfile)

    def test_detector_accepts_stage_references_and_digests(self):
        digest = "@sha256:" + "a" * 64
        dockerfile = (
            f"FROM ghcr.io/astral-sh/uv:0.13.12{digest} AS uv\n"
            f"FROM python:3.13.18-slim{digest} AS builder\n"
            "COPY --from=uv /uv /usr/local/bin/uv\n"
            f"FROM python:3.13.18-slim{digest} AS runtime\n"
            "COPY --from=builder /opt/venv /opt/venv\n"
            "RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv --version\n"
        )
        assert images_without_digest(dockerfile) == []

    def test_compose_detector_flags_a_tag_only_image(self):
        compose = "services:\n  nginx:\n    image: nginx:1.27.5-alpine\n  api:\n    build: .\n"
        assert compose_images_without_digest(compose) == ["nginx: nginx:1.27.5-alpine"]


# ── No extra index anywhere ──────────────────────────────────────────


@pytest.mark.decision("D46")
class TestNoExtraIndex:
    @pytest.mark.security
    @pytest.mark.parametrize(
        "path",
        [*DOCKERFILES, *WORKFLOWS, *COMPOSE_FILES, PYPROJECT],
        ids=lambda p: p.name,
    )
    def test_no_extra_index_url(self, path):
        assert not extra_index_urls(path.read_text()), f"{path.name} names an extra index"

    @pytest.mark.parametrize(
        "text",
        [
            "pip install --extra-index-url https://download.pytorch.org/whl/cpu torch",
            "[tool.uv]\nextra-index-url = ['https://example.org/simple']",
            "env:\n  UV_EXTRA_INDEX_URL: https://example.org/simple",
            "ENV PIP_EXTRA_INDEX_URL=https://example.org/simple",
        ],
    )
    def test_detector_flags_an_extra_index(self, text):
        assert extra_index_urls(text)


# ── Python version (D127) ────────────────────────────────────────────


@pytest.mark.decision("D127")
class TestPythonVersion:
    def test_dockerfile_api_uses_the_chosen_python(self):
        dockerfile = (PROJECT_ROOT / "Dockerfile.api").read_text()
        pythons = re.findall(r"^FROM python:(\S+?)-slim@", dockerfile, re.M)
        assert pythons == [PYTHON_VERSION, PYTHON_VERSION]

    def test_ci_uses_the_same_python(self):
        """Every job with uv sets up this Python: otherwise uv downloads one."""
        workflows = PROJECT_ROOT / ".github" / "workflows"
        ci = yaml.safe_load((workflows / "ci.yml").read_text())
        refresh = yaml.safe_load((workflows / "lock-refresh.yml").read_text())
        matrix = ci["jobs"]["backend-tests"]["strategy"]["matrix"]["python-version"]
        assert matrix == [PYTHON_VERSION]

        checked = set()
        for name, job in {**ci["jobs"], **refresh["jobs"]}.items():
            uses = {step.get("uses", "").split("@")[0]: step for step in job["steps"]}
            if not {"astral-sh/setup-uv", "actions/setup-python"} & set(uses):
                continue
            expected = PYTHON_VERSION
            if name == "backend-tests":
                expected = "${{ matrix.python-version }}"
            assert "actions/setup-python" in uses, name
            assert uses["actions/setup-python"]["with"]["python-version"] == expected, name
            assert job["env"]["UV_PYTHON"] == expected, name
            assert job["env"]["UV_PYTHON_DOWNLOADS"] == "never", name
            checked.add(name)
        assert checked == {
            "backend-tests",
            "lint",
            "mypy",
            "python-audit",
            "test-signing",
            "end-to-end",
            "resolve",
        }

    def test_pyproject_and_the_lock_name_the_same_minor_version(self):
        """The floor, Ruff, mypy and the lock follow the image's Python."""
        minor = PYTHON_VERSION.rpartition(".")[0]
        data = _pyproject()
        assert data["project"]["requires-python"] == f">={minor}"
        assert _lock()["requires-python"] == f">={minor}"
        assert data["tool"]["ruff"]["target-version"] == "py" + minor.replace(".", "")
        assert data["tool"]["mypy"]["python_version"] == minor
        versions = [
            c
            for c in data["project"]["classifiers"]
            if c.startswith("Programming Language") and "." in c
        ]
        assert versions == [f"Programming Language :: Python :: {minor}"]

    def test_dockerfile_api_never_lets_uv_download_python(self):
        dockerfile = (PROJECT_ROOT / "Dockerfile.api").read_text()
        assert "UV_PYTHON_DOWNLOADS=never" in dockerfile
