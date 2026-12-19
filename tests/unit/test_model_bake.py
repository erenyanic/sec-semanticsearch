"""
Tests for baking the embedding model into the API image (OPTIMIZATIONS.md F-02).

An image can carry the weights and run with ``HF_HUB_OFFLINE=1``, so every
link in that chain is checked here: the Dockerfile bakes through a BuildKit
secret and ships only the Hub cache, the token never reaches a build arg or
an image layer, and Compose keeps a runtime-downloaded model across
container re-creation.
"""

import re
from pathlib import Path

import pytest
import yaml

from sec_semantic_search.config.settings import EmbeddingSettings

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = PROJECT_ROOT / "Dockerfile.api"


def _instructions(stage_text: str) -> list[str]:
    """Join backslash continuations and drop comments and blank lines."""
    lines: list[str] = []
    current = ""
    for raw in stage_text.splitlines():
        stripped = raw.strip()
        if not current and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
            continue
        lines.append(current + stripped)
        current = ""
    return lines


def _stages() -> dict[str, list[str]]:
    """Map stage name (``builder``/``runtime``) to its instructions."""
    text = DOCKERFILE.read_text()
    stages: dict[str, list[str]] = {}
    for match in re.finditer(r"^FROM \S+ AS (\w+)\n(.*?)(?=^FROM |\Z)", text, re.M | re.S):
        stages[match.group(1)] = _instructions(match.group(2))
    return stages


@pytest.fixture(scope="module")
def stages():
    result = _stages()
    assert {"builder", "runtime"} <= result.keys()
    return result


class TestDockerfileBake:
    @pytest.mark.security
    def test_bake_uses_buildkit_secret(self, stages):
        runs = [i for i in stages["builder"] if i.startswith("RUN ")]
        assert any("--mount=type=secret,id=hf_token" in r for r in runs)

    @pytest.mark.security
    def test_token_never_in_arg_or_env(self):
        """ARG and ENV values persist in image metadata and ``docker history``."""
        for instruction in _instructions(DOCKERFILE.read_text()):
            if instruction.startswith(("ARG ", "ENV ")):
                assert "TOKEN" not in instruction.upper(), instruction

    def test_bake_verifies_offline_load(self, stages):
        bake = next(i for i in stages["builder"] if "id=hf_token" in i)
        assert "HF_HUB_OFFLINE=1 python" in bake

    def test_required_bake_fails_without_secret(self, stages):
        assert "ARG REQUIRE_BAKED_MODEL=0" in stages["builder"]
        bake = next(i for i in stages["builder"] if "id=hf_token" in i)
        assert '[ "$REQUIRE_BAKED_MODEL" = "1" ]' in bake
        assert "exit 1" in bake

    @pytest.mark.security
    def test_runtime_copies_only_hub_cache(self, stages):
        """Token files and the hf_xet chunk cache live outside hub/ and stay behind."""
        copies = [i for i in stages["runtime"] if i.startswith("COPY --from=builder")]
        hf_copies = [c for c in copies if "/opt/hf" in c]
        assert hf_copies == ["COPY --from=builder --chown=app:app /opt/hf/hub /opt/hf/hub"]

    def test_runtime_sets_hf_home(self, stages):
        env_lines = " ".join(i for i in stages["runtime"] if i.startswith("ENV "))
        assert "HF_HOME=/opt/hf" in env_lines

    def test_runtime_does_not_force_offline(self, stages):
        """Offline mode is the deployment's choice; unbaked images must still download."""
        env_lines = " ".join(i for i in stages["runtime"] if i.startswith("ENV "))
        assert "HF_HUB_OFFLINE" not in env_lines

    def test_hf_cache_writable_by_app(self, stages):
        run = next(i for i in stages["runtime"] if "mkdir -p" in i and "/opt/hf" in i)
        assert "chown -R app:app" in run and "/opt/hf" in run.split("chown", 1)[1]

    def test_baked_model_matches_runtime_model(self, stages):
        """A mismatch would make every offline cold start fail to load the model."""
        arg = next(i for i in stages["builder"] if i.startswith("ARG EMBEDDING_MODEL_NAME="))
        baked = arg.split("=", 1)[1]
        assert baked == EmbeddingSettings.model_fields["model_name"].default


class TestComposeModelCache:
    def test_hf_cache_volume_mounted_at_hf_home(self):
        compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
        assert "hf_cache:/opt/hf" in compose["services"]["api"]["volumes"]
        assert "hf_cache" in compose["volumes"]

    def test_entrypoint_chowns_hf_cache(self):
        entrypoint = (PROJECT_ROOT / "docker-entrypoint.sh").read_text()
        assert 'HF_CACHE_DIR="${HF_HOME:-/opt/hf}"' in entrypoint
        lines = entrypoint.splitlines()
        mkdir = next(line for line in lines if line.startswith("mkdir -p "))
        chown = next(line for line in lines if line.startswith("chown "))
        assert '"$HF_CACHE_DIR"' in mkdir
        assert '"$HF_CACHE_DIR"' in chown

    def test_entrypoint_creates_data_dirs(self):
        """A volume at /app/data hides the image's subdirectories."""
        entrypoint = (PROJECT_ROOT / "docker-entrypoint.sh").read_text()
        assert "mkdir -p /app/data/chroma_db /app/logs" in entrypoint
        assert entrypoint.index("mkdir -p /app/data") < entrypoint.index("chown app:app")
