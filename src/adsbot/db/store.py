"""اتصال SQLite، اجرای migrationها و دسترسی‌های پایه."""

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path

import aiosqlite

from adsbot.domain.enums import UserRole


@asynccontextmanager
async def connect(database_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(database_path)
    db.row_factory = sqlite3.Row
    await db.execute("PRAGMA foreign_keys=ON")
    try:
        yield db
    finally:
        await db.close()


async def initialize_database(database_path: Path) -> None:
    """Migrationهای SQL را تا نسخه‌ی موجود در package اجرا می‌کند."""

    database_path.parent.mkdir(parents=True, exist_ok=True)
    async with connect(database_path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        cursor = await db.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        current_version = int(row[0]) if row is not None else 0

        migration_dir = files("adsbot.db").joinpath("migrations")
        migrations = sorted(
            (path for path in migration_dir.iterdir() if path.name.endswith(".sql")),
            key=lambda path: path.name,
        )
        latest_version = max(
            (int(path.name.split("_", maxsplit=1)[0]) for path in migrations),
            default=0,
        )
        if current_version > latest_version:
            raise RuntimeError(
                f"Database schema {current_version} is newer than application schema {latest_version}"
            )

        for migration in migrations:
            version = int(migration.name.split("_", maxsplit=1)[0])
            if version > current_version:
                await db.executescript(migration.read_text(encoding="utf-8"))
                current_version = version


async def get_setting(database_path: Path, key: str) -> str | None:
    async with connect(database_path) as db:
        cursor = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return str(row["value"]) if row is not None else None


async def set_setting(database_path: Path, key: str, value: str) -> None:
    async with connect(database_path) as db:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await db.commit()


async def upsert_user(
    database_path: Path, user_id: int, role: UserRole, language: str = "fa"
) -> None:
    async with connect(database_path) as db:
        await db.execute(
            "INSERT INTO users (user_id, role, lang) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET role = excluded.role",
            (user_id, role.value, language if language in {"fa", "en"} else "fa"),
        )
        await db.commit()


async def get_user_language(database_path: Path, user_id: int, fallback: str) -> str:
    async with connect(database_path) as db:
        cursor = await db.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        language = str(row["lang"]) if row is not None else fallback
        return language if language in {"fa", "en"} else fallback


async def set_user_language(database_path: Path, user_id: int, language: str) -> None:
    if language not in {"fa", "en"}:
        raise ValueError("Unsupported language")
    async with connect(database_path) as db:
        await db.execute(
            "UPDATE users SET lang = ? WHERE user_id = ?",
            (language, user_id),
        )
        await db.commit()


async def get_user_alerts(database_path: Path, user_id: int) -> bool:
    async with connect(database_path) as db:
        cursor = await db.execute("SELECT alerts_on FROM users WHERE user_id=?", (user_id,))
        row = await cursor.fetchone()
        return bool(row["alerts_on"]) if row is not None else True


async def set_user_alerts(database_path: Path, user_id: int, enabled: bool) -> None:
    async with connect(database_path) as db:
        await db.execute(
            "UPDATE users SET alerts_on=? WHERE user_id=?",
            (1 if enabled else 0, user_id),
        )
        await db.commit()


async def save_draft(database_path: Path, user_id: int, step: str, data: dict[str, object]) -> None:
    async with connect(database_path) as db:
        await db.execute(
            "INSERT INTO drafts(user_id,step,data_json,updated_at) VALUES(?,?,?,strftime('%s','now')) "
            "ON CONFLICT(user_id) DO UPDATE SET step=excluded.step,data_json=excluded.data_json,updated_at=excluded.updated_at",
            (user_id, step, json.dumps(data, ensure_ascii=False, separators=(",", ":"))),
        )
        await db.commit()


async def get_draft(database_path: Path, user_id: int) -> tuple[str, dict[str, object]] | None:
    async with connect(database_path) as db:
        cursor = await db.execute("SELECT step,data_json FROM drafts WHERE user_id=?", (user_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data_json"])
        except (json.JSONDecodeError, TypeError):
            await db.execute("DELETE FROM drafts WHERE user_id=?", (user_id,))
            await db.commit()
            return None
        return str(row["step"]), data if isinstance(data, dict) else {}


async def delete_draft(database_path: Path, user_id: int) -> None:
    async with connect(database_path) as db:
        await db.execute("DELETE FROM drafts WHERE user_id=?", (user_id,))
        await db.commit()
