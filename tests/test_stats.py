from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from adsbot.ads_api import AdsApiClient, AdsApiError
from adsbot.bot.handlers import _send_stats_csv, _show_stats
from adsbot.config import Settings
from adsbot.services.ads import AdsService
from adsbot.services.stats import stats_csv, summarize_stats


def test_stats_aggregate_utc_days_and_export_bom() -> None:
    timestamp = int(datetime(2026, 1, 1, 23, 55, tzinfo=UTC).timestamp())
    rows = [
        {
            "from_time": timestamp,
            "to_time": timestamp + 300,
            "views": 10,
            "clicks": 2,
            "spent_budget": "0.01",
            "currency": "EUR",
        },
        {
            "from_time": timestamp + 300,
            "to_time": timestamp + 600,
            "views": 20,
            "clicks": 3,
            "spent_budget": "0.02",
            "currency": "EUR",
        },
    ]
    totals, spent, currency, days = summarize_stats(rows)
    assert totals["views"] == 30 and totals["clicks"] == 5
    assert str(spent) == "0.03" and currency == "EUR"
    assert days == ["2026-01-01: 10 / 2", "2026-01-02: 20 / 3"]
    payload = stats_csv(rows)
    assert payload.startswith(b"\xef\xbb\xbf")
    assert b"2026-01-01T23:55:00+00:00" in payload
    with pytest.raises(AdsApiError, match="MIXED_STATS_CURRENCIES"):
        summarize_stats([rows[0], {**rows[1], "currency": "TON"}])


@pytest.mark.asyncio
async def test_ad_stats_period_and_csv_use_five_minute_interval(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "from_time": 1767225600,
                        "to_time": 1767225900,
                        "views": 2,
                        "clicks": 1,
                        "currency": "EUR",
                        "spent_budget": 1,
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "settings": settings,
                    "ads_service": AdsService(AdsApiClient("token", client=session)),
                }
            ),
            user_data={"language": "en"},
            bot=SimpleNamespace(send_document=AsyncMock()),
        )
        query = SimpleNamespace(edit_message_text=AsyncMock())
        update = SimpleNamespace(
            callback_query=query, effective_chat=SimpleNamespace(id=10), effective_message=None
        )
        await _show_stats(update, context, "24h", 42)
        await _send_stats_csv(update, context, ad_id=42, period="24h")
    assert len(requests) == 2
    assert all(
        request.url.path == "/getAdStats"
        and b'"interval":300' in request.content
        and b'"ad_id":42' in request.content
        for request in requests
    )
    assert context.bot.send_document.await_count == 1
    assert "Ad 42" in query.edit_message_text.await_args_list[0].args[0]


@pytest.mark.asyncio
async def test_account_stats_24h_requests_five_minute_intervals(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"ok": True, "result": [{"from_time": 1767225600, "views": 1, "currency": "EUR"}]},
        )

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={
                    "settings": settings,
                    "ads_service": AdsService(AdsApiClient("token", client=session)),
                }
            ),
            user_data={"language": "en"},
        )
        message = SimpleNamespace(reply_text=AsyncMock())
        await _show_stats(
            SimpleNamespace(callback_query=None, effective_message=message), context, "24h"
        )
    assert requests[0].url.path == "/getAccountStats"
    assert b'"interval":300' in requests[0].content


@pytest.mark.parametrize("row", [
    {"views": 1.5}, {"views": True}, {"clicks": -1},
    {"spent_budget": "NaN"}, {"spent_budget": "-0.01"}, {"currency": "=1+1"},
])
def test_invalid_statistics_are_rejected_for_display_and_csv(row: dict) -> None:
    with pytest.raises(AdsApiError, match="INVALID_STATS_DATA"):
        summarize_stats([row])
    with pytest.raises(AdsApiError, match="INVALID_STATS_DATA"):
        stats_csv([row])


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{}, {"stats": [None]}, ["invalid"], {"stats": "invalid"}])
async def test_malformed_stats_payload_is_not_silently_reported_as_empty(response: object) -> None:
    class Client:
        async def get_account_stats(self, *args: object) -> object:
            return response
        async def get_ad_stats(self, *args: object) -> object:
            return response
    service = AdsService(Client())  # type: ignore[arg-type]
    with pytest.raises(AdsApiError, match="INVALID_STATS_DATA"):
        await service.account_stats(1, 2, 300)
    with pytest.raises(AdsApiError, match="INVALID_STATS_DATA"):
        await service.ad_stats(42, 1, 2, 300)
