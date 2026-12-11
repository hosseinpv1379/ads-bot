"""Shared statistics aggregation and UTF-8 CSV export."""

import csv
import io
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from adsbot.ads_api import AdsApiError

PERIODS = {"24h": (86400, 300), "7d": (7 * 86400, 86400), "30d": (30 * 86400, 86400)}
COUNT_FIELDS = ("views", "clicks", "opens", "actions")


def summarize_stats(rows: list[dict[str, Any]]) -> tuple[dict[str, int], Decimal, str, list[str]]:
    totals = dict.fromkeys(COUNT_FIELDS, 0)
    spent = Decimal(0)
    currency = ""
    days: dict[str, dict[str, int]] = {}
    for row in rows:
        row_currency = str(row.get("currency") or "")
        if row_currency not in {"", "EUR", "TON", "XTR"}:
            raise AdsApiError("INVALID_STATS_DATA")
        if currency and row_currency and currency != row_currency:
            raise AdsApiError("MIXED_STATS_CURRENCIES")
        currency = row_currency or currency
        values: dict[str, int] = {}
        for key in COUNT_FIELDS:
            value = row.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise AdsApiError("INVALID_STATS_DATA") from None
            values[key] = value
            totals[key] += values[key]
        try:
            amount = Decimal(str(row.get("spent_budget", 0) or 0))
            if not amount.is_finite() or amount < 0:
                raise InvalidOperation
            spent += amount
        except (InvalidOperation, ValueError):
            raise AdsApiError("INVALID_STATS_DATA") from None
        try:
            date = datetime.fromtimestamp(int(row["from_time"]), UTC).strftime("%Y-%m-%d")
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        daily = days.setdefault(date, {"views": 0, "clicks": 0})
        daily["views"] += values["views"]
        daily["clicks"] += values["clicks"]
    lines = [f"{date}: {day['views']} / {day['clicks']}" for date, day in sorted(days.items())]
    return totals, spent, currency, lines


def stats_csv(rows: list[dict[str, Any]]) -> bytes:
    summarize_stats(rows)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    fields = (
        "from_time",
        "to_time",
        "views",
        "opens",
        "clicks",
        "actions",
        "currency",
        "spent_budget",
    )
    writer.writerow(["from_time_utc", "to_time_utc", *fields[2:]])
    for row in rows:
        times = []
        for field in fields[:2]:
            try:
                times.append(datetime.fromtimestamp(int(row[field]), UTC).isoformat())
            except (KeyError, TypeError, ValueError, OSError, OverflowError):
                times.append("")
        writer.writerow([*times, *(row.get(field, "") for field in fields[2:])])
    return stream.getvalue().encode("utf-8-sig")
