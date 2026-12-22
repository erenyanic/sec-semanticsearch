"""
Tests for the API contract the frontend's types are generated from (D34, D129).

``frontend/openapi.json`` must equal the running code's OpenAPI schema; the
frontend build then fails while ``api-schema.ts`` differs from that file. The
schema-only additions must match the code they describe.
"""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from sec_semantic_search.api import schemas
from sec_semantic_search.api.tasks import TaskState

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = PROJECT_ROOT / "scripts" / "export_openapi.py"

_spec = importlib.util.spec_from_file_location("export_openapi", SCRIPT)
export_openapi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(export_openapi)

pytestmark = pytest.mark.decision("D34", "D129")


@pytest.fixture(scope="module")
def openapi() -> dict:
    from sec_semantic_search.api.app import create_app

    return create_app().openapi()


class TestStaleness:
    def test_committed_schema_is_current(self):
        assert export_openapi.main(["--check"]) == 0, (
            "run scripts/export_openapi.py, then `npm run types:generate` in frontend/"
        )

    @pytest.mark.parametrize("content", [None, "{}\n"])
    def test_check_fails_on_a_missing_or_old_file(self, tmp_path, monkeypatch, capsys, content):
        path = tmp_path / "openapi.json"
        if content is not None:
            path.write_text(content)
        monkeypatch.setattr(export_openapi, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(export_openapi, "OPENAPI_FILE", path)
        assert export_openapi.main(["--check"]) == 1
        assert "stale" in capsys.readouterr().err
        assert export_openapi.main([]) == 0
        assert export_openapi.main(["--check"]) == 0

    def test_does_not_depend_on_the_docs_route_or_the_version(self):
        """The docs route is never served (D1); the export must not need it, or a setting."""
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--check"],
            env={**os.environ, "API_KEY": "k" * 32, "LOG_LEVEL": "ERROR"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


class TestSchemaMatchesTheCode:
    def test_task_states_are_the_enum_s(self):
        assert [s.value for s in TaskState] == schemas._TASK_STATES

    def test_unload_states_are_the_route_s(self):
        route = (PROJECT_ROOT / "src/sec_semantic_search/api/routes/resources.py").read_text()
        sent = re.findall(r'GPUUnloadResponse\(status="(\w+)"\)', route)
        assert sorted(sent) == sorted(schemas._UNLOAD_STATES)

    def test_enums_do_not_change_validation(self):
        """The enum is schema only: the count-mode refusal keeps its own text."""
        with pytest.raises(ValidationError, match="count_mode must be one of") as error:
            schemas.IngestRequest(tickers=["AAPL"], count_mode="all")
        assert error.value.errors()[0]["type"] == "value_error"

    def test_response_fields_are_required_exactly_when_always_sent(self, openapi):
        """Success bodies list every field; error bodies may leave two out."""
        models = openapi["components"]["schemas"]
        for name, cls in vars(schemas).items():
            if name not in models:
                continue
            fields, required = (
                set(models[name]["properties"]),
                set(models[name].get("required", [])),
            )
            if issubclass(cls, schemas.ResponseModel):
                assert required == fields, f"{name}: {fields - required} would be optional"
            elif name == "ErrorResponse":
                assert fields - required == {"details", "hint"}
            else:
                assert name.endswith("Request"), f"{name} is neither a request nor a response"
