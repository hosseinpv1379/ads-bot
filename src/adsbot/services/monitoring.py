"""مقایسهٔ snapshotها و تهیهٔ گزارش‌های زمان‌بندی‌شده."""

import time
from datetime import UTC, datetime, timedelta
from datetime import time as day_time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from adsbot.config import Settings
from adsbot.db.store import connect
from adsbot.domain.money import format_money
from adsbot.services.ads import AdsService


async def watch_ads(settings: Settings, service: AdsService) -> list[dict[str, Any]]:
    ads = await service.list_ads(refresh=True)
    events: list[dict[str, Any]] = []
    now = int(time.time())
    async with connect(settings.database_path) as db:
        for ad in ads:
            cursor = await db.execute(
                "SELECT status,remaining_budget,last_alert FROM ad_snapshots WHERE ad_id=?",
                (ad.ad_id,),
            )
            previous = await cursor.fetchone()
            remaining = (
                format(ad.remaining_budget, "f") if ad.remaining_budget is not None else None
            )
            low_now = (
                ad.remaining_budget is not None and ad.remaining_budget <= settings.low_budget_alert
            )
            previous_status = str(previous["status"]) if previous is not None else None
            previous_alert = str(previous["last_alert"] or "") if previous is not None else ""
            status_changed = previous_status is not None and previous_status != ad.status
            old_low = previous_alert.endswith("|low")
            if status_changed:
                events.append(
                    {
                        "ad_id": ad.ad_id,
                        "title": ad.title,
                        "kind": "status",
                        "before": previous_status,
                        "after": ad.status,
                    }
                )
            if low_now and not old_low:
                events.append(
                    {
                        "ad_id": ad.ad_id,
                        "title": ad.title,
                        "kind": "low_budget",
                        "remaining": remaining,
                        "currency": ad.currency or "",
                    }
                )
            marker = f"status:{ad.status}|{'low' if low_now else 'ok'}"
            await db.execute(
                "INSERT INTO ad_snapshots(ad_id,status,remaining_budget,last_alert,seen_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(ad_id) DO UPDATE SET status=excluded.status, "
                "remaining_budget=excluded.remaining_budget,last_alert=excluded.last_alert,seen_at=excluded.seen_at",
                (ad.ad_id, ad.status, remaining, marker, now),
            )
        await db.commit()
    return events


async def alert_recipients(database_path: Path) -> list[int]:
    async with connect(database_path) as db:
        cursor = await db.execute("SELECT user_id FROM users WHERE alerts_on=1 ORDER BY user_id")
        rows = await cursor.fetchall()
        return [int(row["user_id"]) for row in rows]


async def daily_report(service: AdsService) -> dict[str, Any]:
    today = datetime.now(UTC).date()
    start = datetime.combine(today - timedelta(days=1), day_time.min, tzinfo=UTC)
    end = datetime.combine(today, day_time.min, tzinfo=UTC)
    rows = await service.account_stats(int(start.timestamp()), int(end.timestamp()), 86400)
    totals: dict[str, Any] = {
        "views": 0,
        "clicks": 0,
        "opens": 0,
        "actions": 0,
        "spent_budget": Decimal(0),
        "currency": "",
        "date": (today - timedelta(days=1)).isoformat(),
    }
    for row in rows:
        for key in ("views", "clicks", "opens", "actions"):
            try:
                totals[key] += int(row.get(key, 0) or 0)
            except (TypeError, ValueError):
                pass
        try:
            totals["spent_budget"] += Decimal(str(row.get("spent_budget", 0) or 0))
        except Exception:
            pass
        if row.get("currency"):
            totals["currency"] = str(row["currency"])
    if not totals["currency"]:
        totals["currency"] = (await service.account()).currency
    totals["spent"] = format_money(totals["spent_budget"], totals["currency"])
    return totals


def daily_report_time(timezone_name: str) -> day_time:
    return day_time(hour=9, minute=0, tzinfo=ZoneInfo(timezone_name))
