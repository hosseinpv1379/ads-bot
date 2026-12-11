import sqlite3
from pathlib import Path

import pytest

from adsbot.backup import backup_database


def test_backup_includes_database_state_and_restricts_permissions(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    destination = tmp_path / "backups" / "snapshot.db"
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sample(value TEXT)")
        db.execute("INSERT INTO sample VALUES('state')")

    backup_database(source, destination)

    with sqlite3.connect(destination) as db:
        assert db.execute("SELECT value FROM sample").fetchone()[0] == "state"
    assert destination.stat().st_mode & 0o777 == 0o600


def test_backup_rejects_source_as_destination(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    sqlite3.connect(source).close()

    with pytest.raises(ValueError, match="متفاوت باشد"):
        backup_database(source, source)


def test_failed_backup_keeps_previous_file_and_cleans_temporary_files(tmp_path: Path) -> None:
    source = tmp_path / "corrupt.db"
    destination = tmp_path / "backup.db"
    source.write_bytes(b"not a sqlite database")
    destination.write_bytes(b"previous backup")
    with pytest.raises(sqlite3.DatabaseError):
        backup_database(source, destination)
    assert destination.read_bytes() == b"previous backup"
    assert not list(tmp_path.glob(".adsbot-backup-*"))
