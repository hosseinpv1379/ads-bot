import os
import sqlite3
import time
from pathlib import Path

import pytest

from adsbot.__main__ import build_application
from adsbot.ads_api import AdsApiClient
from adsbot.config import Settings
from adsbot.healthcheck import is_healthy


def test_healthcheck_detects_corruption_stale_heartbeat_and_handles_special_paths(
    tmp_path: Path,
) -> None:
    database = tmp_path / "ads ? #.db"
    heartbeat = tmp_path / "heartbeat"
    heartbeat.touch()
    assert not is_healthy(database, heartbeat)
    database.write_bytes(b"not a database")
    assert not is_healthy(database, heartbeat)
    database.unlink()
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA user_version=1")
    assert is_healthy(database, heartbeat)
    os.utime(heartbeat, (time.time() - 100, time.time() - 100))
    assert not is_healthy(database, heartbeat)


@pytest.mark.asyncio
async def test_socks_proxy_initializes_for_both_ads_and_bot_clients(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123:fake",
        admin_ids="10",
        database_path=tmp_path / "bot.db",
        proxy_url="socks5://127.0.0.1:1080",
    )
    application = build_application(settings)
    assert application.bot is not None
    async with AdsApiClient("fake", proxy_url=settings.proxy_url) as client:
        assert client._client is not None


@pytest.mark.asyncio
async def test_startup_migrates_recovers_and_schedules_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from adsbot.__main__ import post_init
    from adsbot.services.actions import ActionService

    settings = Settings(bot_token="123:fake", admin_ids="10", telegram_ads_token="fake", database_path=tmp_path / "bot.db")
    actions = ActionService(settings, None)  # type: ignore[arg-type]
    actions.reconcile_unknown_actions = AsyncMock(return_value=[])  # type: ignore[method-assign]
    queue = SimpleNamespace(run_repeating=Mock(), run_daily=Mock())
    application = SimpleNamespace(bot_data={"settings": settings, "actions_service": actions}, job_queue=queue, bot=SimpleNamespace(send_message=AsyncMock()))
    sync = AsyncMock()
    monkeypatch.setattr("adsbot.__main__.sync_command_menu", sync)
    await post_init(application)
    actions.reconcile_unknown_actions.assert_awaited_once_with(recover_interrupted=True)
    assert settings.database_path.exists()
    repeat_names = {call.kwargs["name"] for call in queue.run_repeating.call_args_list}
    daily_names = {call.kwargs["name"] for call in queue.run_daily.call_args_list}
    assert repeat_names == {"delete_runner", "reconcile", "watch_ads", "heartbeat"}
    assert daily_names == {"daily_report", "cleanup"}
    sync.assert_awaited_once()


@pytest.mark.asyncio
async def test_startup_without_ads_token_still_schedules_maintenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from adsbot.__main__ import post_init

    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
    queue = SimpleNamespace(run_repeating=Mock(), run_daily=Mock())
    application = SimpleNamespace(bot_data={"settings": settings}, job_queue=queue)
    monkeypatch.setattr("adsbot.__main__.sync_command_menu", AsyncMock())
    await post_init(application)
    assert [call.kwargs["name"] for call in queue.run_repeating.call_args_list] == ["heartbeat"]
    assert [call.kwargs["name"] for call in queue.run_daily.call_args_list] == ["cleanup"]


@pytest.mark.asyncio
async def test_deletion_notifications_respect_access_and_keep_running_after_send_failure(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from telegram.error import TelegramError

    from adsbot.__main__ import run_deletion_jobs
    from adsbot.db.store import initialize_database, upsert_user
    from adsbot.domain.enums import UserRole
    from adsbot.services.actions import ActionService
    from adsbot.services.ads import AdsService

    db = tmp_path / "bot.db"
    await initialize_database(db)
    for user in (10, 11, 99):
        await upsert_user(db, user, UserRole.ADMIN, "en")
    settings = Settings(bot_token="123:fake", admin_ids="10,11", database_path=db)
    actions = ActionService(settings, None)  # type: ignore[arg-type]
    actions.run_deletion_jobs = AsyncMock(return_value=[  # type: ignore[method-assign]
        {"user_id": 10, "ad_id": 44, "state": "done"},
        {"user_id": 99, "ad_id": 45, "state": "done"},
        {"user_id": 11, "ad_id": 46, "state": "unknown", "error": "NETWORK_ERROR"},
    ])
    service = AdsService(None)  # type: ignore[arg-type]
    service.invalidate = Mock()  # type: ignore[method-assign]
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[TelegramError("offline"), None]))
    application = SimpleNamespace(bot_data={"settings": settings, "actions_service": actions, "ads_service": service}, bot=bot)
    await run_deletion_jobs(SimpleNamespace(application=application))
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [10, 11]
    assert "NETWORK_ERROR" in bot.send_message.await_args_list[1].kwargs["text"]
    service.invalidate.assert_called_once()


@pytest.mark.asyncio
async def test_reconciliation_sends_specific_uncertainty_messages(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from adsbot.__main__ import notify_reconciled
    from adsbot.db.store import initialize_database, upsert_user
    from adsbot.domain.enums import UserRole

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN, "en")
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    bot = SimpleNamespace(send_message=AsyncMock())
    notifications = [
        {"user_id": 10, "action_id": "one", "state": "unknown", "error": "ACCOUNT_CHANGED"},
        {"user_id": 10, "action_id": "two", "state": "unknown", "error": "IDEMPOTENT_PARAM_MISMATCH"},
        {"user_id": 10, "action_id": "three", "state": "done", "ad_id": 44},
        {"user_id": 99, "action_id": "four", "state": "done", "ad_id": 45},
    ]
    await notify_reconciled(SimpleNamespace(bot=bot), settings, notifications)
    calls = bot.send_message.await_args_list
    assert len(calls) == 3
    assert "original account" in calls[0].kwargs["text"]
    assert "mismatch" in calls[1].kwargs["text"]
    assert calls[2].kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "ad:v:44"


@pytest.mark.asyncio
async def test_daily_report_only_reaches_enabled_current_users_and_survives_telegram_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from telegram.error import TelegramError

    from adsbot.__main__ import run_daily_report
    from adsbot.db.store import initialize_database, set_user_alerts, upsert_user
    from adsbot.domain.enums import UserRole
    from adsbot.services.ads import AdsService

    db = tmp_path / "bot.db"
    await initialize_database(db)
    for user in (10, 11, 12, 99):
        await upsert_user(db, user, UserRole.ADMIN, "en")
    await set_user_alerts(db, 12, False)
    settings = Settings(bot_token="123:fake", admin_ids="10,11,12", database_path=db)
    report = {"date": "2026-01-01", "views": 100, "clicks": 5, "spent": "1.00000 EUR"}
    monkeypatch.setattr("adsbot.__main__.daily_report", AsyncMock(return_value=report))
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[TelegramError("offline"), None]))
    application = SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(None)}, bot=bot)  # type: ignore[arg-type]
    await run_daily_report(SimpleNamespace(application=application))
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [10, 11]
    assert "2026-01-01" in bot.send_message.await_args_list[1].kwargs["text"]


@pytest.mark.asyncio
async def test_reconciliation_failure_does_not_log_exception_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from adsbot.__main__ import run_reconciliation
    from adsbot.services.actions import ActionService
    from adsbot.services.ads import AdsService

    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
    actions = ActionService(settings, None)  # type: ignore[arg-type]
    actions.reconcile_unknown_actions = AsyncMock(side_effect=RuntimeError("private-secret"))  # type: ignore[method-assign]
    service = AdsService(None)  # type: ignore[arg-type]
    service.invalidate = Mock()  # type: ignore[method-assign]
    application = SimpleNamespace(bot_data={"settings": settings, "actions_service": actions, "ads_service": service})
    await run_reconciliation(SimpleNamespace(application=application))
    assert "RuntimeError" in caplog.text and "private-secret" not in caplog.text
    service.invalidate.assert_called_once()
