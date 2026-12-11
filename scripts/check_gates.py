#!/usr/bin/env python3
"""
Check the tracked gates file, ``release/gates.toml`` (D118).

Standard library only, so CI runs it before any dependency is installed.

Usage:
    python scripts/check_gates.py    # fails if the file breaks its schema (CI)

The 14 gate IDs are fixed here, not read from the file, so a gate deleted
from the file is reported as missing instead of silently leaving the check.
Each gate has a title, a status (open, passed or waived), a link to its
evidence and the date its status was last set. A passed or waived gate needs
its evidence; a waived gate needs the owner's written reason, and only a
waived gate may carry one.

Exit codes: 0 the file is valid; 1 it breaks the schema; 2 it cannot be read.
The ``v1.0.0`` tag run's refusal of open gates and its copy of the waivers
into the release notes are built at step 7 (WI-7.9), on ``load_gates()``.
"""

import argparse
import datetime
import sys
import tomllib
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GATES_FILE = "release/gates.toml"

# This product's gates (9.C). E4, E11 and E14 apply only to the other product.
GATE_IDS = (
    "E1", "E2", "E3", "E5", "E6", "E7", "E8", "E9", "E10",
    "E12", "E13", "E15", "E16", "E17",
)  # fmt: skip
STATUSES = ("open", "passed", "waived")
REQUIRED_KEYS = ("title", "status", "evidence", "date")
KEYS = (*REQUIRED_KEYS, "reason")


class GatesError(Exception):
    """The gates file cannot be read."""


def load_gates(root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Return the parsed gates file; raise ``GatesError`` if it cannot be read."""
    path = root / GATES_FILE
    try:
        return tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise GatesError(f"{GATES_FILE}: {exc}") from exc


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def _gate_problems(gate_id: str, gate: Any) -> list[str]:
    if not isinstance(gate, dict):
        return [f"{gate_id}: must be a table"]
    problems = [f"{gate_id}: unknown key {key!r}" for key in gate if key not in KEYS]
    problems += [f"{gate_id}: missing {key!r}" for key in REQUIRED_KEYS if key not in gate]

    if "title" in gate and _blank(gate["title"]):
        problems.append(f"{gate_id}: title must be a non-empty string")
    status = gate.get("status")
    if "status" in gate and status not in STATUSES:
        problems.append(f"{gate_id}: unknown status {status!r} (expected one of {STATUSES})")
    if "evidence" in gate and not isinstance(gate["evidence"], str):
        problems.append(f"{gate_id}: evidence must be a string")
    elif status in ("passed", "waived") and _blank(gate.get("evidence")):
        problems.append(f"{gate_id}: a {status} gate needs a link to its evidence")
    # A TOML date-time loads as datetime.datetime, a subclass of date.
    if "date" in gate and type(gate["date"]) is not datetime.date:
        problems.append(f"{gate_id}: date must be a TOML date (YYYY-MM-DD)")

    if status == "waived" and _blank(gate.get("reason")):
        problems.append(f"{gate_id}: a waiver needs the owner's written reason")
    if status != "waived" and "reason" in gate:
        problems.append(f"{gate_id}: only a waived gate carries a reason")
    return problems


def gates_problems(data: dict[str, Any]) -> list[str]:
    """Return one message per problem; an empty list means the file is valid."""
    problems = [f"unknown top-level key {key!r}" for key in data if key != "gates"]
    gates = data.get("gates")
    if not isinstance(gates, dict):
        return [*problems, "no [gates] table"]
    problems += [f"{gate_id}: missing gate" for gate_id in GATE_IDS if gate_id not in gates]
    problems += [f"{gate_id}: unknown gate" for gate_id in gates if gate_id not in GATE_IDS]
    for gate_id in GATE_IDS:
        if gate_id in gates:
            problems += _gate_problems(gate_id, gates[gate_id])
    return problems


def main(argv: list[str] | None = None, root: Path = PROJECT_ROOT) -> int:
    argparse.ArgumentParser(description=f"Check {GATES_FILE} (D118).").parse_args(argv)
    try:
        data = load_gates(root)
    except GatesError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 2
    problems = gates_problems(data)
    for problem in problems:
        print(f"FAIL {GATES_FILE}: {problem}")
    if not problems:
        counts = {s: sum(g["status"] == s for g in data["gates"].values()) for s in STATUSES}
        summary = ", ".join(f"{n} {s}" for s, n in counts.items())
        print(f"OK: {len(GATE_IDS)} gates ({summary})")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
