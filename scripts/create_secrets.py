#!/usr/bin/env python3
"""
Create PostgreSQL's passwords and the column master key as files in
``secrets/`` (D5, D61).

Writes one random 256-bit value per file and leaves an existing file alone, so it
is safe to run again. Standard library only. The installer takes this over at
step 7.

The folder is private to its owner (0700), which keeps other users of the
host out. The files themselves are readable (0444): Compose mounts them with
the host's owner and mode, and the API's user inside the container is another
one. Only the containers that list a secret see its file.

Usage:
    python3 scripts/create_secrets.py
"""

import os
import secrets
import sys
from pathlib import Path

SECRETS_DIR = Path(__file__).resolve().parents[1] / "secrets"

NAMES = (
    "postgres_superuser_password",
    "db_owner_password",
    "db_app_password",
    "db_maintenance_password",
    "column_master_key",
)


def create_secrets(directory: Path) -> list[str]:
    """Create the missing files and return their names."""
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    created = []
    for name in NAMES:
        try:
            descriptor = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "w", encoding="ascii") as file:
            file.write(secrets.token_hex(32))
            os.fchmod(file.fileno(), 0o444)
        created.append(name)
    return created


def main() -> int:
    created = create_secrets(SECRETS_DIR)
    for name in NAMES:
        print(f"{'created' if name in created else 'kept   '}  {SECRETS_DIR.name}/{name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
