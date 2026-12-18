"""
Tests for the API image's layer order and build cache.

A source edit must reuse every dependency layer: PyTorch, the PyPI
dependencies and the baked model come before ``COPY src/``, and the project
is installed as a wheel in the runtime stage's last layer so the multi-GB
venv layer stays identical. Every dependency comes from the hash-pinned lock
(``uv.lock``, D46), PyTorch from its own index only (dependency confusion),
and the Cloud Build step caches the ``builder`` stage, which an image's
inline cache would not cover.
"""

import tomllib
from pathlib import Path

import pytest
import yaml

from tests.unit.test_model_bake import _stages

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = PROJECT_ROOT / "Dockerfile.api"


@pytest.fixture(scope="module")
def stages():
    return _stages()


def _index(instructions: list[str], predicate) -> int:
    return next(i for i, line in enumerate(instructions) if predicate(line))


class TestLayerOrder:
    def test_dependencies_and_model_come_before_the_source(self, stages):
        builder = stages["builder"]
        torch = _index(builder, lambda i: "uv sync" in i and "--only-group torch" in i)
        deps = _index(builder, lambda i: "uv sync" in i and "--no-default-groups" in i)
        bake = _index(builder, lambda i: "id=hf_token" in i)
        source = _index(builder, lambda i: i.startswith("COPY src/"))
        assert torch < deps < bake < source

    def test_source_is_built_as_a_wheel_not_installed_in_the_builder_venv(self, stages):
        builder = stages["builder"]
        after_source = builder[_index(builder, lambda i: i.startswith("COPY src/")) :]
        build = [i for i in after_source if "uv build" in i]
        assert len(build) == 1
        assert "--wheel" in build[0] and "--out-dir /wheels" in build[0]
        # Built by the locked backend in its own venv, not the runtime venv.
        assert "--python /opt/build/bin/python" in build[0]
        installs = ("pip install", "uv sync", "uv pip install", "pip wheel")
        assert not any(cmd in i for i in after_source for cmd in installs)

    def test_runtime_installs_the_wheel_last(self, stages):
        runtime = stages["runtime"]
        venv = _index(runtime, lambda i: i.startswith("COPY --from=builder /opt/venv"))
        wheel = _index(runtime, lambda i: "pip install" in i and "/tmp/wheels" in i)
        runs = [n for n, i in enumerate(runtime) if i.startswith(("RUN ", "COPY "))]
        assert venv < wheel
        assert wheel == runs[-1]
        assert "--no-deps" in runtime[wheel]

    @pytest.mark.decision("D46")
    def test_dependencies_come_from_the_lock(self, stages):
        """Every dependency layer syncs uv.lock exactly; nothing is resolved at build time.

        Replaces test_requirements_come_from_pyproject: the layers still hold
        pyproject.toml's dependencies, now as the lock pins them (S-3.9 false
        green 3).
        """
        builder = stages["builder"]
        assert "COPY pyproject.toml uv.lock ./" in builder
        syncs = [i for i in builder if "uv sync" in i]
        assert len(syncs) == 3  # torch, the rest, the build venv
        for run in syncs:
            for command in run.split("&&"):
                assert "--locked" in command and "--no-install-project" in command
        # The runtime venv never gets the build group, nor an extra (tests, linters).
        runtime = [i for i in syncs if "UV_PROJECT_ENVIRONMENT=/opt/build" not in i]
        assert len(runtime) == 2
        for run in runtime:
            assert "--no-default-groups" in run or "--only-group torch" in run
            assert "--group build" not in run and "--only-group build" not in run
            assert "--extra" not in run and "--all-extras" not in run
        assert not any(i.startswith("RUN pip ") or " pip install" in i for i in builder)


class TestPackageIndexes:
    @pytest.mark.decision("D46")
    @pytest.mark.security
    def test_torch_only_from_its_own_index(self, stages):
        """torch comes from the PyTorch CPU index, and only torch does.

        The torch layer installs the lock's `torch` group; the lock records
        that index for torch alone, and pyproject.toml marks it explicit, so
        no package on it can shadow a PyPI one.
        """
        torch = next(i for i in stages["builder"] if "--only-group torch" in i)
        assert "uv sync --locked" in torch
        uv = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())["tool"]["uv"]
        assert uv["sources"]["torch"] == {"index": "pytorch-cpu"}
        assert uv["index"] == [
            {"name": "pytorch-cpu", "url": "https://download.pytorch.org/whl/cpu", "explicit": True}
        ]
        lock = tomllib.loads((PROJECT_ROOT / "uv.lock").read_text())["package"]
        from_torch_index = {
            p["name"] for p in lock if "download.pytorch.org" in p["source"].get("registry", "")
        }
        assert from_torch_index == {"torch"}
        assert not any("TORCH_INDEX_URL" in i for i in stages["builder"])  # no index override

    @pytest.mark.decision("D46")
    @pytest.mark.security
    def test_no_extra_index_url_anywhere(self):
        instructions = [i for stage in _stages().values() for i in stage]
        assert not any("--extra-index-url" in i for i in instructions)
        for path in [
            *(PROJECT_ROOT / ".github" / "workflows").glob("*.yml"),
            PROJECT_ROOT / "pyproject.toml",
            PROJECT_ROOT / "Dockerfile.frontend",
        ]:
            text = path.read_text()
            assert "extra-index-url" not in text and "EXTRA_INDEX_URL" not in text, path.name
        ci = (PROJECT_ROOT / ".github" / "workflows" / "ci.yml").read_text()
        install = ci.split("Install backend dependencies", 1)[1].split("- name:", 1)[0]
        assert "uv sync --locked" in install

    def test_no_compiler_or_debian_python_headers(self, stages):
        """Every locked dependency has a wheel; python3-dev would add another Python's headers."""
        installs = [i for stage in stages.values() for i in stage if "apt-get install" in i]
        assert installs  # the runtime stage's gosu
        for package in ("gcc", "g++", "build-essential", "python3-dev"):
            assert not any(package in i.split() for i in installs), package


class TestDockerignore:
    def test_readme_assets_are_not_sent(self):
        ignored = (PROJECT_ROOT / ".dockerignore").read_text().splitlines()
        assert "assets/" in ignored

    @pytest.mark.decision("D46")
    def test_lock_and_licence_are_sent(self):
        """The image installs from uv.lock; the wheel build needs LICENSE (license-files)."""
        ignored = (PROJECT_ROOT / ".dockerignore").read_text().splitlines()
        assert "uv.lock" not in ignored
        assert "LICENSE" not in ignored

    @pytest.mark.decision("D34", "D129")
    def test_frontend_tests_are_not_sent(self):
        """`next build` type-checks every file it finds, so sending the tests
        without their helpers (src/test/) broke the frontend image build.
        The generated types and their source must be sent."""
        ignored = (PROJECT_ROOT / ".dockerignore").read_text().splitlines()
        assert {
            "frontend/src/test/",
            "frontend/src/**/__tests__/",
            "frontend/vitest.config.ts",
            "frontend/e2e/",
            "frontend/playwright.config.ts",
        } <= set(ignored)
        stray = [
            path
            for path in (PROJECT_ROOT / "frontend" / "src").rglob("*.test.ts*")
            if "__tests__" not in path.parts
        ]
        assert stray == [], "a test outside __tests__/ would reach the image build"
        assert not any("openapi.json" in line or line == "*.json" for line in ignored)


class TestCloudBuildCache:
    @pytest.fixture(scope="class")
    def cloudbuild(self):
        workflow = yaml.safe_load(
            (PROJECT_ROOT / ".github" / "workflows" / "deploy.yml").read_text()
        )
        step = next(
            s
            for s in workflow["jobs"]["build"]["steps"]
            if s.get("name", "").startswith("Build API image")
        )
        config = step["run"].split("<<'EOF'\n", 1)[1].split("\nEOF", 1)[0]
        return step, yaml.safe_load(config)

    def test_builder_stage_is_built_and_cached_first(self, cloudbuild):
        _, config = cloudbuild
        command = config["steps"][0]["args"][1]
        builder, final = command.split(" && ")
        assert "--target builder" in builder
        assert "--cache-from ${_BUILD_CACHE}" in builder
        assert "-t ${_BUILD_CACHE}" in builder
        assert "--cache-from ${_BUILD_CACHE}" in final
        assert "--cache-from ${_IMAGE}" in final
        assert "-t ${_IMAGE}" in final
        for build in (builder, final):
            assert "--build-arg BUILDKIT_INLINE_CACHE=1" in build
            # Both builds bake the same way; the cache never holds a no-secret layer.
            assert "--build-arg REQUIRE_BAKED_MODEL=1" in build
            assert "--secret id=hf_token,env=HF_TOKEN" in build

    def test_cache_image_is_pushed(self, cloudbuild):
        _, config = cloudbuild
        assert config["images"] == ["${_IMAGE}", "${_BUILD_CACHE}"]

    def test_cache_substitution_is_passed(self, cloudbuild):
        step, _ = cloudbuild
        assert '_BUILD_CACHE="${API_BUILD_CACHE}"' in step["run"]
        assert step["env"]["API_BUILD_CACHE"] == "${{ steps.image-tags.outputs.api_build_cache }}"
