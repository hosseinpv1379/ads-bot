"""بررسی سلامت سبک برای Docker Compose."""

import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def main() -> int:
    database_path = Path(
        os.environ.get("DB_PATH", os.environ.get("DATABASE_PATH", "/data/adsbot.db"))
    )
    return 0 if is_healthy(database_path, Path("/tmp/heartbeat")) else 1


def is_healthy(database_path: Path, heartbeat: Path) -> bool:
    if not database_path.is_file():
        return False

    try:
        if not heartbeat.is_file() or time.time() - heartbeat.stat().st_mtime > 90:
            return False
    except OSError:
        return False

    try:
        with closing(
            sqlite3.connect(f"{database_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        ) as db:
            row = db.execute("PRAGMA user_version").fetchone()
            if row is None or row[0] < 1:
                return False
    except sqlite3.Error:
        return False
    return True


if __name__ == "__main__":
    sys.exit(main())
