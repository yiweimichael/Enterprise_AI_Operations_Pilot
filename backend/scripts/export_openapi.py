"""Write the API's OpenAPI schema to frontend/openapi.json.

The frontend generates its TypeScript types from that file (`npm run gen:api`), so
the types always match the Pydantic models. CI regenerates it and fails if the
committed copy is out of date.

Usage, from backend/:  python -m scripts.export_openapi [output path]
Needs no database or API keys, only JWT_SECRET (the settings require it at import).
"""

import json
import sys
from pathlib import Path

from app.main import app

DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "frontend" / "openapi.json"


def main() -> None:
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUTPUT
    # Sorted with a trailing newline so the file is stable and diffs stay small.
    text = json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"
    output.write_text(text, encoding="utf-8", newline="\n")
    # Only the name: a full path with non-ASCII folders can fail on a Windows console.
    print(f"Wrote {output.name}")


if __name__ == "__main__":
    main()
