"""تهیهٔ نسخهٔ پشتیبان سازگار با SQLite WAL."""

import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path


def backup_database(source: Path, destination: Path) -> None:
    source_path = source.expanduser().resolve()
    destination_path = destination.expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError("فایل پایگاه داده پیدا نشد")
    if source_path == destination_path:
        raise ValueError("مسیر نسخهٔ پشتیبان باید با پایگاه داده متفاوت باشد")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    source_uri = f"{source_path.as_uri()}?mode=ro"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".adsbot-backup-", dir=destination_path.parent
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        with closing(sqlite3.connect(source_uri, uri=True, timeout=10)) as source_db:
            with closing(sqlite3.connect(temporary_path, timeout=10)) as destination_db:
                source_db.backup(destination_db)
                result = destination_db.execute("PRAGMA quick_check").fetchone()
                if result is None or result[0] != "ok":
                    raise sqlite3.DatabaseError("اعتبارسنجی نسخهٔ پشتیبان ناموفق بود")
        os.replace(temporary_path, destination_path)
    finally:
        temporary_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Backup the Ads bot SQLite database")
    parser.add_argument("destination", type=Path, help="destination SQLite file")
    args = parser.parse_args()
    source = Path(os.environ.get("DB_PATH", os.environ.get("DATABASE_PATH", "/data/adsbot.db")))
    try:
        backup_database(source, args.destination)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.error(str(error))
    print(f"نسخهٔ پشتیبان آماده شد: {args.destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
