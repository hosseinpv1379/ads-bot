"""مقایسهٔ snapshotها و تهیهٔ گزارش‌های زمان‌بندی‌شده."""

import time
from datetime import UTC, datetime, timedelta
from datetime import time as day_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from adsbot.ads_api import AdsApiError
from adsbot.config import Settings
from adsbot.db.store import connect
from adsbot.domain.money import format_money
from adsbot.services.ads import AdsService
from adsbot.services.stats import summarize_stats


async def watch_ads(settings: Settings, service: AdsService) -> list[dict[str, Any]]:
    account_id = (await service.account()).account_id
    if not account_id or not account_id.strip():
        raise AdsApiError("ACCOUNT_ID_UNKNOWN")
    ads = await service.list_ads(refresh=True)
    events: list[dict[str, Any]] = []
    now = int(time.time())
    async with connect(settings.database_path) as db:
        for ad in ads:
            cursor = await db.execute(
                "SELECT status,remaining_budget,last_alert,account_id FROM ad_snapshots WHERE ad_id=?",
                (ad.ad_id,),
            )
            previous = await cursor.fetchone()
            if previous is not None and previous["account_id"] != account_id:
                previous = None
            remaining = (
                format(ad.remaining_budget, "f") if ad.remaining_budget is not None else None
            )
            previous_status = str(previous["status"]) if previous is not None else None
            previous_alert = str(previous["last_alert"] or "") if previous is not None else ""
            status_changed = previous_status is not None and previous_status != ad.status
            old_low = previous_alert.endswith("|low")
            low_now = (
                old_low
                if ad.remaining_budget is None
                else ad.remaining_budget <= settings.low_budget_alert
            )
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
                "INSERT INTO ad_snapshots(ad_id,status,remaining_budget,last_alert,seen_at,account_id) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(ad_id) DO UPDATE SET status=excluded.status, "
                "remaining_budget=excluded.remaining_budget,last_alert=excluded.last_alert,seen_at=excluded.seen_at,account_id=excluded.account_id",
                (ad.ad_id, ad.status, remaining, marker, now, account_id),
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
    counts, spent, currency, _ = summarize_stats(rows)
    totals: dict[str, Any] = {
        **counts,
        "spent_budget": spent,
        "currency": currency,
        "date": (today - timedelta(days=1)).isoformat(),
    }
    if not currency:
        totals["currency"] = (await service.account()).currency
    totals["spent"] = format_money(totals["spent_budget"], totals["currency"])
    return totals


def daily_report_time(timezone_name: str) -> day_time:
    return day_time(hour=9, minute=0, tzinfo=ZoneInfo(timezone_name))
