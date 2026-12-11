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
        async def get_current_account(self) -> dict:
            return {"account_id": "account-1"}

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
            bot_data={"settings": settings, "ads_service": AdsService(Client()), "actions_service": ActionService(settings, Client())}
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
            {"user_id": 10, "action_id": "new", "state": "done", "ad_id": 99},
        ],
    )
    assert application.bot.send_message.await_count == 1
    assert application.bot.send_message.await_args.kwargs["chat_id"] == 10
    buttons = application.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].callback_data == "ad:v:99"


@pytest.mark.asyncio
async def test_successful_create_offers_new_and_original_ad_actions(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)

    class Client:
        async def get_current_account(self) -> dict:
            return {
                "account_id": "account-1",
                "currency": "EUR",
                "remaining_budget": "100",
                "spent_budget": "0",
                "ads_budget": "0",
            }

        async def call(self, method: str, params: dict, **kwargs: object) -> dict:
            assert method == "createAd" and kwargs["idempotency_key"]
            return {"ad_id": 99}

        async def get_ads_by_id(self, ids: list[int], *, return_target: bool = True) -> list[dict]:
            return [
                {"ad_id": ids[0], "title": "New", "status": "ready_for_review", "currency": "EUR"}
            ]

    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    client = Client()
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
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels"},
        "cpm": "1",
        "initial_budget": "0",
    }
    action_id = await actions.prepare_create(
        user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
    )
    await save_draft(db, 10, "preview", {"action_id": action_id, "source_ad_id": 5})
    query = SimpleNamespace(
        data=f"ok:{action_id}", answer=AsyncMock(), edit_message_text=AsyncMock()
    )
    update = SimpleNamespace(
        callback_query=query, effective_user=SimpleNamespace(id=10), effective_message=None
    )
    await menu_callback(update, context)
    assert await actions.created_ad_id(action_id, user_id=10) == 99
    buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    callbacks = {button.callback_data for row in buttons for button in row}
    assert callbacks == {"ad:v:99", "ad:x:99:increase_budget", "ad:x:99:submit_review", "ad:v:5"}
    assert "ID: 99" in query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_new_rebuilds_expired_confirmation_but_not_unknown_action(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)

    class Client:
        async def get_current_account(self) -> dict:
            return {
                "account_id": "account-1",
                "currency": "EUR",
                "remaining_budget": "100",
                "spent_budget": "0",
                "ads_budget": "0",
            }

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
        "account_id": "account-1",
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


@pytest.mark.asyncio
async def test_settings_callbacks_persist_user_choices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from adsbot.db.store import get_user_alerts, get_user_language

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    sync = AsyncMock()
    monkeypatch.setattr("adsbot.bot.handlers.sync_command_menu", sync)
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings}),
        user_data={"language": "fa", "role": "admin"},
    )
    query = SimpleNamespace(data="language:en", answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=10))
    await menu_callback(update, context)
    assert await get_user_language(db, 10, "fa") == "en"
    assert context.user_data["language"] == "en"
    sync.assert_awaited_once()
    query.data = "alerts:off"
    await menu_callback(update, context)
    assert not await get_user_alerts(db, 10)
    query.data = "alerts:on"
    await menu_callback(update, context)
    assert await get_user_alerts(db, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["lf:all", "lo:spent", "lf:invalid:0", "lo:ctr:not-a-page"])
async def test_invalid_list_callbacks_are_handled(tmp_path: Path, data: str) -> None:
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
    class EmptyAds:
        async def get_ads_list(self, **kwargs: object) -> dict[str, object]:
            return {"ads": []}
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(EmptyAds())}),
        user_data={"language": "en", "role": "viewer"},
    )
    query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=10), effective_message=None)
    await menu_callback(update, context)
    query.edit_message_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_job_controls_are_only_shown_to_job_owner(tmp_path: Path) -> None:
    from adsbot.bot.handlers import jobs

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    await upsert_user(db, 11, UserRole.ADMIN)
    async with connect(db) as connection:
        await connection.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,idempotency_key,created_at,account_id) VALUES('own',10,44,'waiting',1,'k1',1,'a')"
        )
        await connection.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,idempotency_key,created_at,account_id) VALUES('other',11,45,'waiting',1,'k2',1,'a')"
        )
        await connection.commit()
    settings = Settings(bot_token="123:fake", admin_ids="10,11", database_path=db)
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings, "actions_service": ActionService(settings, None)}),
        user_data={"language": "en", "role": "admin"},
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=10), effective_message=message, callback_query=None)
    await jobs(update, context)
    markup = message.reply_text.await_args.kwargs["reply_markup"]
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert callbacks == ["job:c:own"]


@pytest.mark.asyncio
async def test_transaction_pagination_uses_server_cursors(tmp_path: Path) -> None:
    class Client:
        def __init__(self) -> None:
            self.offsets: list[int | str] = []

        async def get_ad_transactions_list(
            self, ad_id: int, *, offset: int | str, limit: int
        ) -> dict:
            self.offsets.append(offset)
            if offset == 0:
                return {"transactions": [{"amount": 2}], "next_offset": "opaque-cursor"}
            return {"transactions": [{"amount": -1}]}

    client = Client()
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(client)}),
        user_data={"language": "en", "role": "admin"},
    )
    query = SimpleNamespace(data="ad:tx:44:0", answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=10), effective_message=None)
    await menu_callback(update, context)
    markup = query.edit_message_text.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "ad:tx:44:1"
    query.data = "ad:tx:44:1"
    await menu_callback(update, context)
    markup = query.edit_message_text.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "ad:tx:44:0"
    assert client.offsets == [0, "opaque-cursor"]


def test_transaction_display_includes_all_rows_and_local_time() -> None:
    from adsbot.bot.handlers import _transaction_lines

    rows = [
        {
            "date": 1767225600,
            "currency": "EUR",
            "amount": f"-{index}.25",
            "peer": {"type": "views", "views": index},
        }
        for index in range(20)
    ]
    text = _transaction_lines(rows, "en", "Asia/Tehran")
    assert len(text.splitlines()) == 20
    assert "2026-01-01 03:30" in text
    assert "Paid views (19) · -19.25000 EUR" in text
    assert len(text) < 4000
    assert _transaction_lines([], "en", "UTC") == "No transactions."
    assert "—" in _transaction_lines(
        [{"currency": [], "amount": "1e999999999", "peer": {"type": {}}}], "en", "UTC"
    )


@pytest.mark.asyncio
async def test_budget_flow_confirms_once_with_persian_number(tmp_path: Path) -> None:
    from adsbot.bot.handlers import _receive_budget

    class Client:
        def __init__(self) -> None:
            self.writes: list[tuple[str, dict, str | None]] = []

        async def get_current_account(self) -> dict:
            return {"account_id": "account-1", "currency": "EUR", "remaining_budget": "100"}

        async def get_ads_by_id(self, ids: list[int], *, return_target: bool = True) -> list[dict]:
            return [{"ad_id": ids[0], "title": "Ad", "status": "active", "currency": "EUR", "is_paused": False, "remaining_budget": "5"}]

        async def call(self, method: str, params: dict, *, idempotency_key: str | None = None) -> dict:
            self.writes.append((method, params, idempotency_key))
            return {"ad_id": params["ad_id"]}

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    client = Client()
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(client), "actions_service": ActionService(settings, client)}),
        user_data={"role": "admin", "language": "en"},
    )
    user = SimpleNamespace(id=10)
    query = SimpleNamespace(data="ad:x:44:increase_budget", answer=AsyncMock(), edit_message_text=AsyncMock())
    callback = SimpleNamespace(callback_query=query, effective_user=user, effective_message=None)
    await menu_callback(callback, context)
    message = SimpleNamespace(text="invalid", reply_text=AsyncMock())
    update = SimpleNamespace(callback_query=None, effective_user=user, effective_message=message)
    assert await _receive_budget(update, context)
    assert context.user_data["budget_ad_id"] == 44 and not client.writes
    message.text = "۲٫۵"
    assert await _receive_budget(update, context)
    action_id = context.user_data["confirm_action_id"]
    assert not client.writes
    query.data = f"ok:{action_id}"
    await menu_callback(callback, context)
    await menu_callback(callback, context)
    assert len(client.writes) == 1
    assert client.writes[0][0:2] == ("increaseAdBudget", {"ad_id": 44, "amount": "2.5"})
    assert client.writes[0][2]
    async with connect(db) as connection:
        audit = await (await connection.execute("SELECT result,amount FROM audit_log WHERE action='increase_budget'")).fetchall()
    assert [(row["result"], row["amount"]) for row in audit] == [("done", "2.5")]


@pytest.mark.asyncio
@pytest.mark.parametrize("draft_account", [None, "other-account"])
async def test_create_preview_blocks_unbound_or_foreign_draft(tmp_path: Path, draft_account: str | None) -> None:
    from adsbot.bot.handlers import _prepare_create_preview
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    class Client:
        async def get_current_account(self) -> dict:
            return {"account_id": "account-1"}
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    client = Client()
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings, "actions_service": ActionService(settings, client)}), user_data={"role": "admin", "language": "en"})
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=10), effective_message=message, callback_query=None)
    data = {"account_id": draft_account, "title": "Demo", "target": {"type": "channels"}, "placement": "channel_post", "promote_url": "https://t.me/demo", "cpm": "1", "initial_budget": "0", "daily_budget_limit": "0", "currency": "EUR"}
    await _prepare_create_preview(update, context, data)
    assert "action_id" not in data
    async with connect(db) as connection:
        rows = await (await connection.execute("SELECT id FROM pending_actions")).fetchall()
    assert rows == []


@pytest.mark.asyncio
async def test_budget_and_delete_stop_when_account_changes_mid_flow(tmp_path: Path) -> None:
    from adsbot.bot.handlers import _receive_budget, _receive_delete, cancel

    class Client:
        def __init__(self) -> None:
            self.account_id = "account-1"
            self.writes: list[str] = []
        async def get_current_account(self) -> dict:
            return {"account_id": self.account_id, "currency": "EUR", "remaining_budget": "100"}
        async def get_ads_by_id(self, ids: list[int], *, return_target: bool = True) -> list[dict]:
            return [{"ad_id": ids[0], "title": "Ad", "status": "active", "currency": "EUR", "is_paused": False, "remaining_budget": "5"}]
        async def call(self, method: str, *args: object, **kwargs: object) -> dict:
            self.writes.append(method)
            return {"ad_id": 44}

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    client = Client()
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(client), "actions_service": ActionService(settings, client)}), user_data={"language": "en", "role": "admin"})
    user = SimpleNamespace(id=10)
    query = SimpleNamespace(data="ad:x:44:increase_budget", answer=AsyncMock(), edit_message_text=AsyncMock())
    callback = SimpleNamespace(callback_query=query, effective_user=user, effective_message=None)
    message = SimpleNamespace(text="2", reply_text=AsyncMock())
    update = SimpleNamespace(callback_query=None, effective_user=user, effective_message=message)
    await menu_callback(callback, context)
    client.account_id = "account-2"
    assert await _receive_budget(update, context)
    assert "differs" in message.reply_text.await_args.args[0]
    await cancel(update, context)
    client.account_id = "account-1"
    query.data = "ad:d:44"
    await menu_callback(callback, context)
    client.account_id = "account-2"
    message.text = "44"
    assert await _receive_delete(update, context)
    assert "differs" in message.reply_text.await_args.args[0]
    async with connect(db) as connection:
        assert await (await connection.execute("SELECT id FROM pending_actions")).fetchall() == []
        assert await (await connection.execute("SELECT id FROM deletion_jobs")).fetchall() == []
    assert not client.writes


@pytest.mark.asyncio
async def test_dashboard_search_filters_and_sorting(tmp_path: Path) -> None:
    from adsbot.bot.handlers import ads, dashboard

    class Client:
        async def get_current_account(self) -> dict:
            return {"account_id": "a", "currency": "EUR", "remaining_budget": "20", "spent_budget": "5", "ads_budget": "10"}
        async def get_ads_list(self, **kwargs: object) -> dict:
            return {"ads": [
                {"ad_id": 1, "title": "Alpha", "status": "active", "currency": "EUR", "spent_budget": "1", "views": 100, "clicks": 5},
                {"ad_id": 2, "title": "Beta", "status": "declined", "currency": "EUR", "spent_budget": "9", "views": 100, "clicks": 20},
                {"ad_id": 3, "title": "Gamma", "status": "in_review", "currency": "EUR", "spent_budget": "3", "views": 10, "clicks": 1},
            ]}
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=tmp_path / "bot.db")
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(Client())}), user_data={"language": "en", "role": "admin"}, args=[])
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(callback_query=None, effective_message=message, effective_user=SimpleNamespace(id=10))
    await dashboard(update, context)
    assert "20.00000 EUR" in message.reply_text.await_args.args[0]
    context.args = ["ALPHA"]
    await ads(update, context)
    text = message.reply_text.await_args.args[0]
    assert "Alpha" in text and "Beta" not in text
    context.args = []
    await ads(update, context)
    query = SimpleNamespace(data="lf:declined:0", answer=AsyncMock(), edit_message_text=AsyncMock())
    callback = SimpleNamespace(callback_query=query, effective_message=None, effective_user=SimpleNamespace(id=10))
    await menu_callback(callback, context)
    text = query.edit_message_text.await_args.args[0]
    assert "Beta" in text and "Alpha" not in text
    query.data = "lf:all:0"
    await menu_callback(callback, context)
    query.data = "lo:spent:0"
    await menu_callback(callback, context)
    text = query.edit_message_text.await_args.args[0]
    assert text.index("Beta") < text.index("Gamma") < text.index("Alpha")
    query.data = "lo:ctr:0"
    await menu_callback(callback, context)
    text = query.edit_message_text.await_args.args[0]
    assert text.index("Beta") < text.index("Gamma") < text.index("Alpha")


@pytest.mark.asyncio
async def test_new_ad_does_not_start_without_account_identity(tmp_path: Path) -> None:
    class Client:
        async def get_current_account(self) -> dict:
            return {"currency": "EUR", "remaining_budget": "20", "spent_budget": "0", "ads_budget": "0"}
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(Client())}), user_data={"language": "en", "role": "admin"})
    message = SimpleNamespace(reply_text=AsyncMock())
    await new_ad(SimpleNamespace(effective_user=SimpleNamespace(id=10), effective_message=message, callback_query=None), context)
    assert await get_draft(db, 10) is None
    assert "account ID" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("change_stage", ["before_preview", "before_confirmation", "none"])
async def test_edit_flow_handles_external_changes(tmp_path: Path, change_stage: str) -> None:
    from adsbot.bot.handlers import _receive_edit

    class Client:
        def __init__(self) -> None:
            self.ad = {"ad_id": 44, "title": "Original", "status": "active", "currency": "EUR", "remaining_budget": "5", "cpm": "1.25"}
            self.writes: list[dict] = []
        async def get_current_account(self) -> dict:
            return {"account_id": "account-1"}
        async def get_ads_by_id(self, ids: list[int], *, return_target: bool = True) -> list[dict]:
            return [dict(self.ad)]
        async def call(self, method: str, params: dict, **kwargs: object) -> dict:
            self.writes.append(params)
            self.ad.update(params)
            return dict(self.ad)

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    client = Client()
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(client), "actions_service": ActionService(settings, client)}), user_data={"language": "en", "role": "admin"})
    user = SimpleNamespace(id=10)
    query = SimpleNamespace(data="ad:e:44:title", answer=AsyncMock(), edit_message_text=AsyncMock())
    callback = SimpleNamespace(callback_query=query, effective_user=user, effective_message=None)
    await menu_callback(callback, context)
    if change_stage == "before_preview":
        client.ad["cpm"] = "2.00"
    message = SimpleNamespace(text="Updated", reply_text=AsyncMock())
    update = SimpleNamespace(callback_query=None, effective_user=user, effective_message=message)
    assert await _receive_edit(update, context)
    draft = await get_draft(db, 10)
    assert draft is not None
    if change_stage == "before_preview":
        assert draft[0] == "edit_input" and not client.writes
        return
    assert draft[0] == "edit_preview"
    assert "Original" in message.reply_text.await_args.args[0]
    assert "Updated" in message.reply_text.await_args.args[0]
    if change_stage == "before_confirmation":
        client.ad["cpm"] = "2.00"
    query.data = f"ok:{draft[1]['action_id']}"
    await menu_callback(callback, context)
    if change_stage == "before_confirmation":
        assert not client.writes
        assert "changed" in query.edit_message_text.await_args.args[0].lower()
    else:
        assert client.writes == [{"ad_id": 44, "title": "Updated"}]
        assert await get_draft(db, 10) is None


@pytest.mark.asyncio
async def test_delete_ui_and_restart_finish_only_after_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adsbot.bot.handlers import _receive_delete

    class Client:
        def __init__(self) -> None:
            self.ad = {"ad_id": 44, "title": "Ad", "status": "active", "currency": "EUR", "remaining_budget": "5", "is_paused": False}
            self.calls: list[tuple[str, dict, str | None]] = []
        async def get_current_account(self) -> dict:
            return {"account_id": "account-1"}
        async def get_ads_by_id(self, ids: list[int], *, return_target: bool = True) -> list[dict]:
            return [dict(self.ad)]
        async def call(self, method: str, params: dict, *, idempotency_key: str | None = None, **kwargs: object) -> object:
            self.calls.append((method, dict(params), idempotency_key))
            if method == "editAd":
                self.ad.update(is_paused=True, status="stopped")
                return dict(self.ad)
            if method == "decreaseAdBudget":
                self.ad["remaining_budget"] = "0"
                return dict(self.ad)
            if method == "deleteAd":
                return True
            raise AssertionError(method)

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db, read_only=False)
    client = Client()
    clock = [1_000_000]
    monkeypatch.setattr("adsbot.services.actions.time.time", lambda: clock[0])
    service = ActionService(settings, client)
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings, "ads_service": AdsService(client), "actions_service": service}), user_data={"language": "en", "role": "admin"})
    user = SimpleNamespace(id=10)
    query = SimpleNamespace(data="ad:d:44", answer=AsyncMock(), edit_message_text=AsyncMock())
    callback = SimpleNamespace(callback_query=query, effective_user=user, effective_message=None)
    await menu_callback(callback, context)
    message = SimpleNamespace(text="45", reply_text=AsyncMock())
    update = SimpleNamespace(callback_query=None, effective_user=user, effective_message=message)
    assert await _receive_delete(update, context) and not client.calls
    message.text = "44"
    assert await _receive_delete(update, context)
    assert [call[0] for call in client.calls] == ["editAd"]
    assert await get_draft(db, 10) is None
    restarted = ActionService(settings, client)
    clock[0] += 659
    assert await restarted.run_deletion_jobs() == []
    assert [call[0] for call in client.calls] == ["editAd"]
    clock[0] += 1
    events = await restarted.run_deletion_jobs()
    assert events[0]["state"] == "done"
    assert [call[0] for call in client.calls] == ["editAd", "decreaseAdBudget", "deleteAd"]
    assert client.calls[1][1] == {"ad_id": 44, "amount": "5"} and client.calls[1][2]
    assert await restarted.run_deletion_jobs() == []
