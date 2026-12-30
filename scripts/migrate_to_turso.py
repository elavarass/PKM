"""One-time helper to migrate local pkm.db data into a Turso database.

Usage:
    TURSO_DATABASE_URL="libsql://..." TURSO_AUTH_TOKEN="..." python3.15 scripts/migrate_to_turso.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from db import DEFAULT_DB_PATH, PKMDatabase  # noqa: E402
from turso import is_turso_configured  # noqa: E402


def main() -> None:
    if not is_turso_configured():
        print("Error: set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN environment variables first.")
        sys.exit(1)

    source = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(DEFAULT_DB_PATH)
    if not source.is_file():
        print(f"Error: source SQLite database not found: {source}")
        sys.exit(1)

    db = PKMDatabase(use_turso=True)
    result = db.migrate_from_sqlite(str(source))
    print(f"Migration complete: {result}")


if __name__ == "__main__":
    main()
