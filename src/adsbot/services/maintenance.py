"""کارهای نگه‌داری محلی برای SQLite و healthcheck کانتینر."""

import json
import time
from pathlib import Path

from adsbot.db.store import connect


async def cleanup_database(database_path: Path) -> None:
    now = int(time.time())
    async with connect(database_path) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "UPDATE pending_actions SET status='expired' WHERE status='pending' AND expires_at <= ?",
            (now,),
        )
        cursor = await db.execute(
            "SELECT user_id,data_json FROM drafts WHERE updated_at < ?", (now - 86400,)
        )
        for draft in await cursor.fetchall():
            try:
                data = json.loads(draft["data_json"])
            except (TypeError, json.JSONDecodeError):
                data = {}
            action_id = data.get("action_id") if isinstance(data, dict) else None
            if action_id:
                cursor = await db.execute(
                    "SELECT 1 FROM pending_actions WHERE id=? AND user_id=? AND status IN ('executing','unknown')",
                    (action_id, draft["user_id"]),
                )
                if await cursor.fetchone() is not None:
                    continue
            await db.execute("DELETE FROM drafts WHERE user_id=?", (draft["user_id"],))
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
