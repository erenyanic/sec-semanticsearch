"""
Tests for ``scripts/check_gates.py`` and the tracked gates file (D118, WI-0.9).

Each negative case copies the real ``release/gates.toml`` into a throwaway
root and changes one thing, so a case fails only for the reason it names.
"""

import datetime
import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "check_gates", PROJECT_ROOT / "scripts" / "check_gates.py"
)
check_gates = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_gates)

pytestmark = pytest.mark.decision("D118")

THIS_PRODUCTS_GATES = {f"E{n}" for n in (1, 2, 3, 5, 6, 7, 8, 9, 10, 12, 13, 15, 16, 17)}
REAL_TEXT = (PROJECT_ROOT / check_gates.GATES_FILE).read_text()


def _gate_block(gate_id: str) -> str:
    """The real file's table for one gate, up to the next table or the end."""
    match = re.search(rf"^\[gates\.{gate_id}\]\n.*?(?=^\[|\Z)", REAL_TEXT, re.M | re.S)
    assert match, f"{gate_id} not found in the real file"
    return match.group(0)


def _edit_gate(gate_id: str, edit) -> str:
    block = _gate_block(gate_id)
    return REAL_TEXT.replace(block, edit(block))


def _set_line(gate_id: str, key: str, line: str | None) -> str:
    """Replace a gate's ``key = ...`` line with ``line`` (None removes it)."""

    def edit(block: str) -> str:
        pattern = rf"^{key} = .*\n"
        assert re.search(pattern, block, re.M), f"{gate_id} has no {key}"
        return re.sub(pattern, "" if line is None else f"{line}\n", block, count=1, flags=re.M)

    return _edit_gate(gate_id, edit)


def _add_line(gate_id: str, line: str) -> str:
    return _edit_gate(gate_id, lambda block: block.replace("\n", f"\n{line}\n", 1))


def _with_status(gate_id: str, status: str, evidence: str = "", reason: str | None = None) -> str:
    """Set a gate's status and evidence, and add a ``reason = ...`` line when given."""

    def edit(block: str) -> str:
        block = block.replace('status = "open"', f'status = "{status}"')
        block = block.replace('evidence = ""', f'evidence = "{evidence}"')
        return block if reason is None else block.replace("\n", f"\nreason = {reason}\n", 1)

    return _edit_gate(gate_id, edit)


def _waive(gate_id: str, reason: str | None) -> str:
    return _with_status(gate_id, "waived", "https://example.org/run/1", reason)


def _check(tmp_path: Path, text: str) -> tuple[int, list[str]]:
    (tmp_path / "release").mkdir(exist_ok=True)
    (tmp_path / check_gates.GATES_FILE).write_text(text)
    data = check_gates.load_gates(tmp_path)
    return check_gates.main([], root=tmp_path), check_gates.gates_problems(data)


def _fails_with(tmp_path: Path, text: str, expected: str) -> None:
    code, problems = _check(tmp_path, text)
    assert code == 1
    assert any(expected in problem for problem in problems), problems


class TestTrackedFile:
    """The "Done when" of WI-0.9: the file is tracked with 14 open gates."""

    def test_passes_the_check(self, capsys):
        assert check_gates.main([]) == 0
        assert "OK: 14 gates (14 open, 0 passed, 0 waived)" in capsys.readouterr().out

    def test_lists_exactly_this_products_14_gates(self):
        assert set(check_gates.GATE_IDS) == THIS_PRODUCTS_GATES
        assert len(check_gates.GATE_IDS) == 14
        assert set(check_gates.load_gates()["gates"]) == THIS_PRODUCTS_GATES

    def test_every_gate_starts_open_with_a_date(self):
        for gate_id, gate in check_gates.load_gates()["gates"].items():
            assert gate["status"] == "open", gate_id
            assert type(gate["date"]) is datetime.date, gate_id

    def test_is_tracked_not_ignored(self):
        """The tag run and CI read it, so it lives in the public repository, not docs/."""
        result = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), "check-ignore", "-q", check_gates.GATES_FILE],
            capture_output=True,
        )
        assert result.returncode == 1, f"{check_gates.GATES_FILE} is ignored by git"


class TestRequiredRejections:
    """The three rejections WI-0.9 names: unknown status, missing gate, waiver without reason."""

    @pytest.mark.security
    @pytest.mark.parametrize("status", ["done", "Open", "PASSED", "skipped", ""])
    def test_unknown_status_is_rejected(self, tmp_path, status):
        _fails_with(tmp_path, _set_line("E5", "status", f'status = "{status}"'), "unknown status")

    @pytest.mark.security
    @pytest.mark.parametrize("gate_id", sorted(THIS_PRODUCTS_GATES))
    def test_missing_gate_is_rejected(self, tmp_path, gate_id):
        text = REAL_TEXT.replace(_gate_block(gate_id), "")
        _fails_with(tmp_path, text, f"{gate_id}: missing gate")

    @pytest.mark.security
    @pytest.mark.parametrize("reason", [None, '""', '"   "', "1"])
    def test_waiver_without_a_reason_is_rejected(self, tmp_path, reason):
        _fails_with(tmp_path, _waive("E16", reason), "needs the owner's written reason")

    def test_waiver_with_a_reason_passes(self, tmp_path):
        code, problems = _check(tmp_path, _waive("E17", '"No Azure GPU quota before 1.0."'))
        assert (code, problems) == (0, [])


class TestOtherRejections:
    @pytest.mark.parametrize("gate_id", ["E4", "E11", "E14", "E18"])
    def test_other_products_or_unknown_gate_is_rejected(self, tmp_path, gate_id):
        extra = _gate_block("E1").replace("[gates.E1]", f"[gates.{gate_id}]")
        _fails_with(tmp_path, REAL_TEXT + "\n" + extra, f"{gate_id}: unknown gate")

    @pytest.mark.parametrize("key", ["title", "status", "evidence", "date"])
    def test_missing_field_is_rejected(self, tmp_path, key):
        _fails_with(tmp_path, _set_line("E3", key, None), f"missing {key!r}")

    def test_unknown_key_is_rejected(self, tmp_path):
        """A misspelt key cannot silently drop a waiver's reason."""
        text = _waive("E9", None).replace('status = "waived"', 'status = "waived"\nreasn = "x"')
        code, problems = _check(tmp_path, text)
        assert code == 1
        assert "E9: unknown key 'reasn'" in problems
        assert any("written reason" in problem for problem in problems)

    def test_reason_on_a_gate_that_is_not_waived_is_rejected(self, tmp_path):
        _fails_with(tmp_path, _add_line("E8", 'reason = "x"'), "only a waived gate")

    @pytest.mark.parametrize("status", ["passed", "waived"])
    @pytest.mark.parametrize("evidence", ["", "   "])
    def test_passed_or_waived_gate_without_evidence_is_rejected(self, tmp_path, status, evidence):
        reason = '"r"' if status == "waived" else None
        text = _with_status("E6", status, evidence, reason)
        _fails_with(tmp_path, text, "needs a link to its evidence")

    def test_passed_gate_with_evidence_passes(self, tmp_path):
        text = _with_status("E13", "passed", "https://example.org/run/2")
        assert _check(tmp_path, text) == (0, [])

    @pytest.mark.parametrize(
        "value",
        ['"2026-12-11"', "2026-12-11T10:00:00", "2026-12-11 10:00:00Z", "20261211"],
        ids=["string", "local-datetime", "offset-datetime", "integer"],
    )
    def test_date_that_is_not_a_toml_date_is_rejected(self, tmp_path, value):
        _fails_with(tmp_path, _set_line("E2", "date", f"date = {value}"), "must be a TOML date")

    @pytest.mark.parametrize("value", ['""', '"  "', "1"])
    def test_blank_or_non_string_title_is_rejected(self, tmp_path, value):
        _fails_with(tmp_path, _set_line("E1", "title", f"title = {value}"), "title must be")

    def test_non_string_evidence_is_rejected(self, tmp_path):
        _fails_with(tmp_path, _set_line("E7", "evidence", "evidence = 1"), "evidence must be")

    def test_unknown_top_level_key_is_rejected(self, tmp_path):
        _fails_with(tmp_path, "skip = true\n" + REAL_TEXT, "unknown top-level key 'skip'")

    def test_file_without_gates_is_rejected(self, tmp_path):
        _fails_with(tmp_path, "", "no [gates] table")

    def test_gate_that_is_not_a_table_is_rejected(self, tmp_path):
        text = REAL_TEXT.replace(_gate_block("E10"), "")
        text = text.replace("[gates.E1]", 'gates.E10 = "passed"\n[gates.E1]', 1)
        _fails_with(tmp_path, text, "E10: must be a table")


class TestUnreadableFile:
    def test_missing_file_exits_2(self, tmp_path, capsys):
        assert check_gates.main([], root=tmp_path) == 2
        assert "ERROR release/gates.toml" in capsys.readouterr().err

    def test_invalid_toml_exits_2(self, tmp_path):
        (tmp_path / "release").mkdir()
        (tmp_path / check_gates.GATES_FILE).write_text("[gates.E1\n")
        assert check_gates.main([], root=tmp_path) == 2

    def test_duplicate_gate_exits_2(self, tmp_path):
        """TOML itself refuses a gate defined twice, so a second copy cannot override the first."""
        (tmp_path / "release").mkdir()
        (tmp_path / check_gates.GATES_FILE).write_text(REAL_TEXT + "\n" + _gate_block("E1"))
        assert check_gates.main([], root=tmp_path) == 2
