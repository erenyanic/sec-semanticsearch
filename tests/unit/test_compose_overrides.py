"""
Tests for the Compose override files (WI-0.10).

Covers:
    - ``docker-compose.cpu.yml``: the CPU, and no GPU reservation (D37, D129)
    - ``docker-compose.e2e.yml``: a local read-only model, no Hub access and no
      token in the API container (D129)

The ``end-to-end`` CI job runs the merged files for real.
"""

from pathlib import Path

import pytest

from tests.helpers import COMPOSE_RESET, load_compose

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _api(name: str) -> dict:
    compose = load_compose((PROJECT_ROOT / name).read_text())
    assert set(compose) == {"services"} or name == "docker-compose.yml"
    return compose["services"]["api"]


def _environment(service: dict) -> dict[str, str]:
    return dict(item.split("=", 1) for item in service["environment"])


@pytest.mark.decision("D37", "D129")
class TestCpuOverride:
    def test_base_file_still_defaults_to_the_gpu(self):
        """GPU is the default; the override would be pointless otherwise (D37)."""
        api = _api("docker-compose.yml")
        assert _environment(api)["EMBEDDING_DEVICE"] == "${EMBEDDING_DEVICE:-cuda}"
        assert api["deploy"]["resources"]["reservations"]["devices"]

    def test_changes_only_the_device_and_the_reservation(self):
        api = _api("docker-compose.cpu.yml")
        assert api == {"environment": ["EMBEDDING_DEVICE=cpu"], "deploy": COMPOSE_RESET}


@pytest.mark.decision("D129")
class TestEndToEndOverride:
    @pytest.mark.security
    def test_model_is_local_and_the_token_stays_out(self):
        api = _api("docker-compose.e2e.yml")
        (mount,) = api["volumes"]
        assert mount["read_only"] is True
        env = _environment(api)
        assert env == {
            "EMBEDDING_MODEL_NAME": mount["target"],
            "HF_HUB_OFFLINE": "1",
            "HUGGING_FACE_TOKEN": "",
        }

    def test_a_missing_model_directory_is_refused(self):
        """Neither an unset variable nor a missing directory starts an empty model."""
        (mount,) = _api("docker-compose.e2e.yml")["volumes"]
        assert mount["source"].startswith("${E2E_MODEL_DIR:?")
        assert mount["bind"] == {"create_host_path": False}
