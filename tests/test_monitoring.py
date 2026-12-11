import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import ApplicationHandlerStop

from adsbot.__main__ import run_watch_ads
from adsbot.ads_api import AdsApiError
from adsbot.bot.handlers import authorize_update
from adsbot.config import Settings
from adsbot.db.store import (
    connect,
    get_draft,
    initialize_database,
    save_draft,
    set_user_alerts,
    upsert_user,
)
from adsbot.domain.enums import UserRole
from adsbot.services.ads import AdsService
from adsbot.services.maintenance import cleanup_database
from adsbot.services.monitoring import daily_report, watch_ads


class Client:
    def __init__(self) -> None:
        self.ad = {
            "ad_id": 1,
            "title": "Demo",
            "status": "in_review",
            "currency": "EUR",
            "remaining_budget": "3",
        }

    async def get_ads_list(self, **_: object) -> dict:
        return {"ads": [self.ad]}


@pytest.mark.asyncio
async def test_alerts_are_transition_based_and_unknown_balance_does_not_repeat(
    tmp_path: Path,
) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    client = Client()
    service = AdsService(client)
    assert [event["kind"] for event in await watch_ads(settings, service)] == ["low_budget"]
    assert await watch_ads(settings, service) == []
    client.ad.update({"status": "active", "remaining_budget": None})
    assert [event["kind"] for event in await watch_ads(settings, service)] == ["status"]
    client.ad["remaining_budget"] = "3"
    assert await watch_ads(settings, service) == []
    client.ad["remaining_budget"] = "9"
    assert await watch_ads(settings, service) == []
    client.ad["remaining_budget"] = "2"
    assert [event["kind"] for event in await watch_ads(settings, service)] == ["low_budget"]


@pytest.mark.asyncio
async def test_watch_job_notifies_only_enabled_current_users(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    for user_id, role in [(10, UserRole.ADMIN), (20, UserRole.VIEWER), (99, UserRole.ADMIN)]:
        await upsert_user(db, user_id, role)
    await set_user_alerts(db, 20, False)
    settings = Settings(bot_token="123:fake", admin_ids="10", viewer_ids="20", database_path=db)
    bot = SimpleNamespace(send_message=AsyncMock())
    app = SimpleNamespace(
        bot_data={"settings": settings, "ads_service": AdsService(Client())}, bot=bot
    )
    await run_watch_ads(SimpleNamespace(application=app))
    assert bot.send_message.await_count == 1
    assert bot.send_message.await_args.kwargs["chat_id"] == 10


@pytest.mark.asyncio
async def test_daily_report_uses_previous_utc_day_and_rejects_mixed_currency() -> None:
    class Service:
        def __init__(self) -> None:
            self.window = ()
            self.mixed = False

        async def account_stats(self, start: int, end: int, interval: int) -> list[dict]:
            self.window = (start, end, interval)
            rows = [{"views": 100, "clicks": 5, "currency": "EUR", "spent_budget": "1.25"}]
            if self.mixed:
                rows.append({"views": 1, "currency": "TON", "spent_budget": "2"})
            return rows

    service = Service()
    report = await daily_report(service)
    start, end, interval = service.window
    assert interval == end - start == 86400
    assert datetime.fromtimestamp(start, UTC).hour == 0
    assert report["views"] == 100 and report["spent"] == "1.25000 EUR"
    service.mixed = True
    with pytest.raises(AdsApiError, match="MIXED_STATS_CURRENCIES"):
        await daily_report(service)


@pytest.mark.asyncio
async def test_cleanup_keeps_unknown_action_drafts_but_removes_stale_others(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    await upsert_user(db, 20, UserRole.VIEWER)
    await save_draft(db, 10, "preview", {"action_id": "uncertain"})
    await save_draft(db, 20, "title", {"title": "stale"})
    now = int(time.time())
    async with connect(db) as connection:
        await connection.execute("UPDATE drafts SET updated_at=?", (now - 90000,))
        await connection.execute(
            "INSERT INTO pending_actions(id,user_id,kind,payload_json,status,created_at,expires_at) VALUES('uncertain',10,'create_ad',?,'unknown',?,?)",
            (json.dumps({}), now - 90000, now - 89900),
        )
        await connection.commit()
    await cleanup_database(db)
    assert await get_draft(db, 10) == ("preview", {"action_id": "uncertain"})
    assert await get_draft(db, 20) is None


@pytest.mark.asyncio
async def test_authorization_rejects_groups_and_unknown_users_without_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    settings = Settings(bot_token="123:fake", admin_ids="10", viewer_ids="20", database_path=db)
    app = SimpleNamespace(bot_data={"settings": settings})
    context = SimpleNamespace(application=app, user_data={})
    sync = AsyncMock()
    monkeypatch.setattr("adsbot.bot.handlers.sync_command_menu", sync)
    for chat_type, user_id in [("group", 10), ("private", 99)]:
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(type=chat_type),
            effective_user=SimpleNamespace(id=user_id),
        )
        with pytest.raises(ApplicationHandlerStop):
            await authorize_update(update, context)
    assert sync.await_count == 0 and context.user_data == {}
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(type="private"), effective_user=SimpleNamespace(id=20)
    )
    await authorize_update(update, context)
    assert context.user_data["role"] == "viewer" and sync.await_count == 1
