"""کارهای نگه‌داری محلی برای SQLite و healthcheck کانتینر."""

import time
from pathlib import Path

from adsbot.db.store import connect


async def cleanup_database(database_path: Path) -> None:
    now = int(time.time())
    async with connect(database_path) as db:
        await db.execute(
            "UPDATE pending_actions SET status='expired' WHERE status='pending' AND expires_at <= ?",
            (now,),
        )
        await db.execute("DELETE FROM drafts WHERE updated_at < ?", (now - 86400,))
        await db.execute(
            "DELETE FROM pending_actions WHERE status IN ('done','failed','expired','cancelled') "
            "AND created_at < ?",
            (now - 90 * 86400,),
        )
        await db.execute(
            "DELETE FROM deletion_jobs WHERE state IN ('done','failed','cancelled') AND created_at < ?",
            (now - 90 * 86400,),
        )
        await db.commit()


def write_heartbeat(path: Path = Path("/tmp/heartbeat")) -> None:
    path.write_text(str(int(time.time())), encoding="ascii")
