import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import Application

from adsbot.__main__ import notify_reconciled
from adsbot.bot.handlers import (
    _ad_text,
    _apply_wizard_value,
    _copy_ad,
    _render_ads,
    _settings_text,
    cancel,
    menu_callback,
    new_ad,
    register_handlers,
    wizard_callback,
)
from adsbot.config import Settings
from adsbot.db.store import connect, get_draft, initialize_database, save_draft, upsert_user
from adsbot.domain.enums import UserRole
from adsbot.domain.models import Ad
from adsbot.services.actions import ActionService
from adsbot.services.ads import AdsService


def test_settings_translation_accepts_language_placeholder() -> None:
    settings = Settings(
        bot_token="123:fake",
        admin_ids="10",
        database_path=Path("/tmp/adsbot-test.sqlite3"),
    )

    message = _settings_text("fa", settings, UserRole.ADMIN)

    assert "زبان: فارسی" in message
    assert "read_only_label" not in message


def test_application_registers_private_bot_handlers() -> None:
    application = Application.builder().token("123:fake").build()

    register_handlers(application)

    assert application.handlers
    assert any(group == -1 for group in application.handlers)


@pytest.mark.asyncio
async def test_custom_schedule_is_validated_and_kept_in_draft() -> None:
    now = int(time.time())
    data = {"target_type": "users"}
    value = {
        "week_hours_mask": [511, 511, 511, 511, 511, 511, 511],
        "timezone": 12600,
        "activate_date": now + 60,
    }

    next_step = await _apply_wizard_value("schedule", json.dumps(value), data, None)  # type: ignore[arg-type]

    assert next_step == "advanced"
    assert data["schedule_params"]["schedule"]["timezone"] == 12600
    assert data["schedule_params"]["activate_date"] == now + 60

    invalid = {
        **value,
        "activate_date": now + 120,
        "deactivate_date": now + 60,
    }
    with pytest.raises(ValueError, match="deactivate_date"):
        await _apply_wizard_value("schedule", json.dumps(invalid), data, None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_weekly_schedule_editor_persists_days_and_viewer_timezone(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings}),
        user_data={"language": "en", "role": "admin"},
    )
    update = SimpleNamespace(
        callback_query=SimpleNamespace(edit_message_text=AsyncMock()),
        effective_user=SimpleNamespace(id=10),
        effective_message=None,
    )
    activate = int(time.time()) + 600
    await save_draft(
        db, 10, "schedule", {"target_type": "users", "schedule_params": {"activate_date": activate}}
    )
    await wizard_callback(update, context, "wiz:schedule:custom")
    await wizard_callback(update, context, "wiz:week:clear")
    await wizard_callback(update, context, "wiz:week:h:9")
    await wizard_callback(update, context, "wiz:week:copy")
    await wizard_callback(update, context, "wiz:week:tz")
    stored = await get_draft(db, 10)
    assert stored is not None and stored[1]["schedule_editor"]["masks"] == [512] * 7
    await wizard_callback(update, context, "wiz:week:done")
    stored = await get_draft(db, 10)
    assert stored is not None and stored[0] == "advanced"
    assert stored[1]["schedule_params"] == {
        "activate_date": activate,
        "schedule": {"week_hours_mask": [512] * 7, "use_viewer_timezone": True},
    }


@pytest.mark.asyncio
async def test_copy_creates_editable_draft_from_official_target_without_scheduling(
    tmp_path: Path,
) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)

    class Client:
        async def get_ads_by_id(self, ids: list[int], *, return_target: bool = True) -> list[dict]:
            return [
                {
                    "ad_id": ids[0],
                    "title": "Original",
                    "status": "active",
                    "currency": "EUR",
                    "cpm": "1.2",
                    "placement": "channel_post",
                    "promote_url": "https://t.me/example",
                    "text": "Hello",
                    "target": {
                        "type": "channels",
                        "channels": [{"channel_id": 42, "title": "Example"}],
                    },
                    "activate_date": int(time.time()) + 600,
                }
            ]

    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": settings, "ads_service": AdsService(Client())}
        ),
        user_data={"language": "en", "role": "admin"},
    )
    update = SimpleNamespace(
        callback_query=SimpleNamespace(edit_message_text=AsyncMock()),
        effective_user=SimpleNamespace(id=10),
        effective_message=None,
    )
    await _copy_ad(update, context, 5)
    stored = await get_draft(db, 10)
    assert stored is not None and stored[0] == "placement"
    assert stored[1]["target"]["channel_ids"] == [42]
    assert stored[1]["initial_budget"] == "0" and "action_id" not in stored[1]
    assert "activate_date" not in stored[1]["schedule_params"]
    await _copy_ad(update, context, 5)
    assert await get_draft(db, 10) == stored


@pytest.mark.asyncio
async def test_ad_list_and_detail_show_metrics_and_documented_conversion_id(tmp_path: Path) -> None:
    ad = Ad.model_validate(
        {
            "ad_id": 9,
            "title": "Example",
            "status": "future_status",
            "currency": "EUR",
            "cpm": "1.25",
            "remaining_budget": "5",
            "daily_spent_budget": "0.5",
            "views": 100,
            "clicks": 5,
            "conversion_event_id": "evt_abc",
            "activate_date": 1767225600,
            "photo": {"photo_id": "p"},
            "target": {"type": "users", "countries": [{"country_code": "IR", "name": "Iran"}]},
        }
    )
    detail = _ad_text(ad, "en", "Asia/Tehran")
    assert "future_status" in detail and "status_future_status" not in detail
    assert "Iran" in detail and "photo" in detail and "2026-01-01 03:30" in detail
    assert "Daily spent: 0.50000 EUR" in detail
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings}), user_data={"language": "en"}
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    await _render_ads(
        SimpleNamespace(effective_message=message, callback_query=None), context, [ad], 0
    )
    text = message.reply_text.await_args.args[0]
    assert "CPM: 1.25 EUR" in text and "Remaining: 5.00000 EUR" in text and "CTR: 5.00%" in text


@pytest.mark.asyncio
async def test_reconciliation_notifications_skip_removed_users(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    await upsert_user(db, 99, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    application = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await notify_reconciled(
        application,
        settings,
        [
            {"user_id": 99, "action_id": "old", "state": "done"},
            {"user_id": 10, "action_id": "new", "state": "done"},
        ],
    )
    assert application.bot.send_message.await_count == 1
    assert application.bot.send_message.await_args.kwargs["chat_id"] == 10


@pytest.mark.asyncio
async def test_new_rebuilds_expired_confirmation_but_not_unknown_action(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)

    class Client:
        async def get_current_account(self) -> dict:
            return {"currency": "EUR"}

    client = Client()
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    actions = ActionService(settings, client)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "settings": settings,
                "ads_service": AdsService(client),
                "actions_service": actions,
            }
        ),
        user_data={"language": "en", "role": "admin"},
    )
    data = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels"},
        "target_type": "channels",
        "cpm": "1",
        "initial_budget": "0",
        "daily_budget_limit": "0",
        "currency": "EUR",
    }
    params = {
        key: data[key]
        for key in (
            "title",
            "text",
            "promote_url",
            "placement",
            "target",
            "cpm",
            "initial_budget",
            "daily_budget_limit",
        )
    }
    action_id = await actions.prepare_create(
        user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
    )
    await save_draft(db, 10, "preview", {**data, "action_id": action_id})
    async with connect(db) as connection:
        await connection.execute("UPDATE pending_actions SET expires_at=0 WHERE id=?", (action_id,))
        await connection.commit()
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10), effective_message=message, callback_query=None
    )
    await new_ad(update, context)
    draft = await get_draft(db, 10)
    assert draft is not None and draft[1]["action_id"] != action_id
    new_id = str(draft[1]["action_id"])
    async with connect(db) as connection:
        await connection.execute(
            "UPDATE pending_actions SET status='unknown' WHERE id=?", (new_id,)
        )
        await connection.commit()
    await new_ad(update, context)
    assert (await get_draft(db, 10))[1]["action_id"] == new_id
    assert "still unknown" in message.reply_text.await_args.args[0]
    await cancel(update, context)
    assert (await get_draft(db, 10))[1]["action_id"] == new_id
    query = SimpleNamespace(data=f"no:{new_id}", answer=AsyncMock(), edit_message_text=AsyncMock())
    callback = SimpleNamespace(
        effective_user=SimpleNamespace(id=10), effective_message=None, callback_query=query
    )
    await menu_callback(callback, context)
    assert (await get_draft(db, 10))[1]["action_id"] == new_id
    await wizard_callback(callback, context, "wiz:back")
    assert (await get_draft(db, 10))[1]["action_id"] == new_id
