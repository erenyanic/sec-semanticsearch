#!/usr/bin/env python3
"""
Check the test registers in ``tests/registers/``.

Standard library only; tests are read as source, never imported.

Usage:
    python scripts/check_tests.py security    # fails if a security test disappeared (CI)
    python scripts/check_tests.py decisions   # reports decisions without a test (CI, never fails)
    python scripts/check_tests.py agent-refs  # docs/AGENT.md cites existing tests (local only)
    python scripts/check_tests.py update      # add newly marked tests to security_tests.list

A security test has disappeared when it was ever listed in
``security_tests.list`` (any commit, so a later push cannot hide an earlier
removal) and no longer exists with the ``security`` marker. Only an entry in
``retire_list.toml`` with ``status = "removed"``, or a ``[[renamed]]`` entry
whose new name is itself marked, accounts for it. Both need a dated
``verified`` note saying what was checked in the work item that made the change.

Vitest has no marks: a security test's own title starts with ``[security]``
(after any ``[D71]`` prefix), on the line that opens the test.
"""

import argparse
import ast
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REGISTERS = "tests/registers"
MANIFEST = f"{REGISTERS}/security_tests.list"
STATUSES = {"planned", "removed"}
VITEST_TITLE = re.compile(
    r"""\b(?:describe|it|test)(?:\.\w+)*\s*(?:\([^"'`]*\)\s*)?\(\s*["'`]((?:\[D\d+\])+)"""
)
VITEST_SECURITY = re.compile(
    r"""^\s*(?:(?:it|test)(?:\.each\(.*\))?|\]\))\(\s*(["'`])(?:\[D\d+\])*\[security\] (.+?)\1\s*,"""
)
VERIFIED = re.compile(r"^\d{4}-\d{2}-\d{2}: \S")


class RegisterError(Exception):
    """A register cannot be read or trusted."""


# ── Reading tests as source ──────────────────────────────────────────


def _marks(nodes: list[ast.expr]) -> tuple[bool, set[str]]:
    """Return (has the security mark, decision IDs) for a list of mark expressions."""
    security, decisions = False, set()
    for node in nodes:
        call = node if isinstance(node, ast.Call) else None
        name = ast.unparse(call.func if call else node)
        if name == "pytest.mark.security":
            security = True
        elif name == "pytest.mark.decision" and call:
            decisions |= {a.value for a in call.args if isinstance(a, ast.Constant)}
    return security, decisions


def _module_marks(body: list[ast.stmt]) -> list[ast.expr]:
    """Expressions assigned to ``pytestmark`` in a module or class body."""
    for node in body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            value = node.value
            return value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
    return []


def _walk(
    body: list[ast.stmt], prefix: str, inherited: list[ast.expr]
) -> Iterator[tuple[str, bool, set[str]]]:
    inherited = inherited + _module_marks(body)
    for node in body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            yield from _walk(node.body, f"{prefix}::{node.name}", inherited + node.decorator_list)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            yield f"{prefix}::{node.name}", *_marks(inherited + node.decorator_list)


def python_tests(root: Path) -> dict[str, tuple[bool, set[str]]]:
    """Map test ID (no parameters) to (security, decision IDs)."""
    found = {}
    for path in sorted((root / "tests").rglob("test_*.py")):
        rel = path.relative_to(root).as_posix()
        for test_id, security, decisions in _walk(ast.parse(path.read_text()).body, rel, []):
            found[test_id] = (security, decisions)
    return found


def frontend_tests(root: Path) -> list[Path]:
    """The Vitest files and Playwright's end-to-end files."""
    frontend = root / "frontend"
    return sorted([*(frontend / "src").rglob("*.test.ts*"), *(frontend / "e2e").rglob("*.spec.ts")])


def vitest_tests(root: Path) -> dict[str, tuple[bool, set[str]]]:
    """Map frontend test files and their ``[security]`` tests to the Python tests' shape."""
    found: dict[str, tuple[bool, set[str]]] = {}
    for path in frontend_tests(root):
        rel = path.relative_to(root).as_posix()
        found[rel] = (False, set())
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if "[security]" not in line or line.lstrip().startswith(("//", "*", "/*")):
                continue
            match = VITEST_SECURITY.match(line)
            if not match:
                raise RegisterError(f"{rel}:{number}: [security] must open an it() or test() title")
            test_id = f"{rel}::{match.group(2)}"
            if test_id in found:
                raise RegisterError(f"{rel}:{number}: duplicate [security] title")
            found[test_id] = (True, set())
    return found


def all_tests(root: Path) -> dict[str, tuple[bool, set[str]]]:
    return python_tests(root) | vitest_tests(root)


def vitest_decisions(root: Path) -> set[str]:
    """Decision IDs in ``[D71]`` prefixes of Vitest names."""
    found: set[str] = set()
    for path in frontend_tests(root):
        for prefix in VITEST_TITLE.findall(path.read_text()):
            found |= set(re.findall(r"D\d+", prefix))
    return found


# ── Registers ────────────────────────────────────────────────────────


def load_register(root: Path, name: str) -> dict:
    path = root / REGISTERS / name
    try:
        return tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RegisterError(f"{path}: {exc}") from exc


def _manifest_lines(text: str) -> set[str]:
    return {s for line in text.splitlines() if (s := line.strip()) and not s.startswith("#")}


def current_manifest(root: Path) -> set[str]:
    try:
        return _manifest_lines((root / MANIFEST).read_text())
    except OSError as exc:
        raise RegisterError(f"{MANIFEST}: {exc}") from exc


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise RegisterError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def manifest_history(root: Path) -> set[str]:
    """Every test ID any commit reachable from HEAD added to the manifest."""
    if _git(root, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise RegisterError("shallow clone: the check needs the full history (fetch-depth: 0)")
    log = _git(
        root, "log", "--full-history", "-m", "-p", "--no-color", "--no-ext-diff",
        "--no-renames", "--format=", "HEAD", "--", MANIFEST,
    )  # fmt: skip
    added = (line[1:] for line in log.splitlines() if line.startswith("+") and line[:4] != "+++ ")
    return _manifest_lines("\n".join(added))


def covers(entry: str, test_id: str) -> bool:
    """An entry covers itself and everything below it, at a ``::`` boundary."""
    return test_id == entry or test_id.startswith(f"{entry}::")


# ── Checks ───────────────────────────────────────────────────────────


def security_problems(
    tests: dict[str, tuple[bool, set[str]]], listed: set[str], ever_listed: set[str], retire: dict
) -> list[str]:
    """Return one message per problem; an empty list means the check passes."""
    problems = []
    marked = {test_id for test_id, (security, _) in tests.items() if security}
    entries = retire.get("retired", [])
    removed = [e["test"] for e in entries if e["status"] == "removed"]
    renamed = {r["old"]: r["new"] for r in retire.get("renamed", [])}

    for entry in entries:
        if entry["status"] not in STATUSES:
            problems.append(f"{entry['test']}: unknown status {entry['status']!r}")
    for name, entry in [(e["test"], e) for e in entries if e["status"] == "removed"] + [
        (r["old"], r) for r in retire.get("renamed", [])
    ]:
        if not VERIFIED.match(entry.get("verified", "")):
            problems.append(f'{name}: needs verified = "YYYY-MM-DD: what was checked"')
    for entry in removed:
        if any(covers(entry, test_id) for test_id in tests):
            problems.append(f"{entry}: retired as removed, but still exists")

    for test_id in sorted(marked - listed):
        problems.append(f"{test_id}: marked but not in {MANIFEST} (run the update command)")

    for test_id in sorted((listed | ever_listed) - marked):
        target, seen = test_id, set()
        while target in renamed and target not in seen:
            seen.add(target)
            target = renamed[target]
        if target in marked or any(covers(entry, target) for entry in removed):
            continue
        reason = "lost its security marker" if target in tests else "disappeared"
        problems.append(f"{target}: security test {reason} without a removed retire-list entry")
    return problems


def decisions_without_test(root: Path) -> list[tuple[str, str]]:
    """Return (ID, layers) of decisions that need a test and have none."""
    covered = vitest_decisions(root)
    for _, decisions in python_tests(root).values():
        covered |= decisions
    register = load_register(root, "decision_ids.toml")["decisions"]
    return [(i, layer) for i, layer in register.items() if layer != "no test" and i not in covered]


def missing_references(root: Path, text: str) -> list[str]:
    """Return test paths cited in ``text`` that do not exist (braces expanded)."""
    missing = []
    for cited in sorted(set(re.findall(r"(?:tests|frontend/src)/[\w./{},\[\]-]+", text))):
        brace = re.search(r"\{([^}]*)\}", cited)
        options = brace.group(1).split(",") if brace else [""]
        for option in options:
            path = cited.replace(brace.group(0), option) if brace else cited
            if not (root / path.rstrip(".,")).exists():
                missing.append(path.rstrip(".,"))
    return missing


# ── Commands ─────────────────────────────────────────────────────────


def cmd_security(root: Path) -> int:
    tests = all_tests(root)
    problems = security_problems(
        tests,
        current_manifest(root),
        manifest_history(root),
        load_register(root, "retire_list.toml"),
    )
    for problem in problems:
        print(f"FAIL {problem}")
    if not problems:
        print(f"OK: {sum(s for s, _ in tests.values())} security tests accounted for")
    return 1 if problems else 0


def cmd_decisions(root: Path) -> int:
    missing = decisions_without_test(root)
    print(f"{len(missing)} decisions without a test (report only):")
    for decision, layers in missing:
        print(f"  {decision:<5} {layers}")
    return 0


def cmd_agent_refs(root: Path) -> int:
    agent = root / "docs" / "AGENT.md"
    if not agent.exists():
        raise RegisterError("docs/AGENT.md not found: this check runs only where docs/ exists")
    missing = missing_references(root, agent.read_text())
    for path in missing:
        print(f"FAIL docs/AGENT.md cites a missing path: {path}")
    if not missing:
        print("OK: every path cited in docs/AGENT.md exists")
    return 1 if missing else 0


def cmd_update(root: Path) -> int:
    path = root / MANIFEST
    marked = {test_id for test_id, (security, _) in all_tests(root).items() if security}
    new = marked - current_manifest(root)
    header = [line for line in path.read_text().splitlines() if line.startswith("#")]
    path.write_text("\n".join(header + sorted(current_manifest(root) | new)) + "\n")
    print(f"{len(new)} added")
    return 0


COMMANDS = {
    "security": cmd_security,
    "decisions": cmd_decisions,
    "agent-refs": cmd_agent_refs,
    "update": cmd_update,
}


def main(argv: list[str] | None = None, root: Path = PROJECT_ROOT) -> int:
    parser = argparse.ArgumentParser(description="Check the test registers.")
    parser.add_argument("command", choices=COMMANDS)
    try:
        return COMMANDS[parser.parse_args(argv).command](root)
    except RegisterError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
