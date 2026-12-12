#!/usr/bin/env python3
"""
Write the API's OpenAPI schema to ``frontend/openapi.json`` (D34, D129).

The frontend's types are generated from that file (``npm run types:generate``
in ``frontend/``), so the frontend and its image build without Python. The
schema comes from ``create_app().openapi()``, not from the docs route, which is
off when an API key is set (AD#21).

Usage:
    python scripts/export_openapi.py           # write the file
    python scripts/export_openapi.py --check   # exit 1 if the file is stale
"""

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OPENAPI_FILE = PROJECT_ROOT / "frontend" / "openapi.json"


def render_openapi() -> str:
    """Return the schema as stable JSON text."""
    from sec_semantic_search.api.app import create_app

    schema = create_app().openapi()
    # The package version is not part of the contract; keeping it would make
    # the file stale on every version bump.
    schema["info"]["version"] = "0"
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export the API's OpenAPI schema.")
    parser.add_argument("--check", action="store_true", help="exit 1 if the file is stale")
    args = parser.parse_args(argv)

    current = render_openapi()
    if args.check:
        if not OPENAPI_FILE.exists() or OPENAPI_FILE.read_text(encoding="utf-8") != current:
            print(
                f"{OPENAPI_FILE.relative_to(PROJECT_ROOT)} is stale: run "
                "scripts/export_openapi.py, then `npm run types:generate` in frontend/.",
                file=sys.stderr,
            )
            return 1
        return 0
    OPENAPI_FILE.write_text(current, encoding="utf-8")
    print(f"Wrote {OPENAPI_FILE.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT_ROOT / "src"))
    sys.exit(main())
