"""بررسی سلامت سبک برای Docker Compose."""

import os
import sqlite3
import sys
import time
from pathlib import Path


def main() -> int:
    database_path = Path(
        os.environ.get("DB_PATH", os.environ.get("DATABASE_PATH", "/data/adsbot.db"))
    )
    if not database_path.is_file():
        return 1

    heartbeat = Path("/tmp/heartbeat")
    if not heartbeat.is_file() or time.time() - heartbeat.stat().st_mtime > 90:
        return 1

    try:
        with sqlite3.connect(f"file:{database_path}?mode=ro", uri=True, timeout=2) as db:
            db.execute("SELECT 1").fetchone()
    except sqlite3.Error:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
