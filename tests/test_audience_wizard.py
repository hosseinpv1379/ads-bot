from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from adsbot.ads_api import AdsApiError, AdsApiUnavailable, TargetResolutionError
from adsbot.bot.audience import parse_field_value
from adsbot.bot.handlers import _receive_wizard, wizard_callback
from adsbot.config import Settings
from adsbot.db.store import get_draft, initialize_database, save_draft, upsert_user
from adsbot.domain.enums import UserRole
from adsbot.services.ads import AdsService


class CatalogClient:
    async def call(self, method: str, params: Any = None) -> Any:
        if method == "getTargetCountriesList":
            return [
                {"country_code": "IR", "name": "Iran"},
                {"country_code": "DE", "name": "Germany"},
            ]
        if method == "getTargetChannel":
            return {"channel_id": 55}
        if method == "getTargetLocationsList":
            assert params["country_code"] == "IR" and params["query"] == "Teh"
            return {"locations": [{"location_id": 12, "name": "Tehran"}]}
        raise AssertionError(method)


@pytest.mark.asyncio
async def test_audience_editor_persists_catalog_selection_and_resolves_channels(
    tmp_path: Path,
) -> None:
    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": settings, "ads_service": AdsService(CatalogClient())}
        ),
        user_data={"language": "en", "role": "admin"},
    )
    user = SimpleNamespace(id=10)
    query = SimpleNamespace(edit_message_text=AsyncMock())
    callback = SimpleNamespace(callback_query=query, effective_user=user, effective_message=None)
    await save_draft(db, 10, "target_json", {"target_type": "users"})

    await wizard_callback(callback, context, "wiz:aud:f:country")
    await wizard_callback(callback, context, "wiz:aud:i:0")
    stored = await get_draft(db, 10)
    assert stored is not None and stored[1]["audience_work"]["country_codes"] == ["IR"]

    await wizard_callback(callback, context, "wiz:aud:menu")
    await wizard_callback(callback, context, "wiz:aud:f:loc")
    message = SimpleNamespace(text="Teh", reply_text=AsyncMock())
    update = SimpleNamespace(callback_query=None, effective_user=user, effective_message=message)
    assert await _receive_wizard(update, context)
    await wizard_callback(callback, context, "wiz:aud:i:0")
    await wizard_callback(callback, context, "wiz:aud:menu")
    await wizard_callback(callback, context, "wiz:aud:f:chan")
    message = SimpleNamespace(text="@example", reply_text=AsyncMock())
    update = SimpleNamespace(callback_query=None, effective_user=user, effective_message=message)
    assert await _receive_wizard(update, context)
    await wizard_callback(callback, context, "wiz:aud:done")
    stored = await get_draft(db, 10)
    assert stored is not None and stored[0] == "text"
    assert stored[1]["target"]["country_codes"] == ["IR"]
    assert stored[1]["target"]["location_ids"] == [12]
    assert stored[1]["target"]["channel_ids"] == [55]


def test_audience_input_rejects_unresolved_numeric_peers() -> None:
    assert parse_field_value("query", "sports, music\nnews") == ["sports", "music", "news"]
    with pytest.raises(ValueError, match="@username"):
        parse_field_value("chan", "123")


@pytest.mark.asyncio
async def test_username_resolution_reports_all_bad_names_without_partial_changes() -> None:
    class Client:
        async def call(self, method: str, params: dict[str, Any]) -> dict[str, int]:
            name = params.get("channel_id") or params.get("bot_id")
            if name in {"@bad_channel", "@bad_bot"}:
                raise AdsApiError(
                    "CHANNEL_ID_UNKNOWN" if method == "getTargetChannel" else "BOT_ID_UNKNOWN"
                )
            return {"channel_id" if method == "getTargetChannel" else "bot_id": 55}

    target = {"channel_ids": ["@good", "@bad_channel"], "bot_ids": ["@bad_bot"]}
    service = AdsService(Client())
    with pytest.raises(TargetResolutionError) as caught:
        await service.resolve_target_usernames(target)
    assert caught.value.failures == [
        ("@bad_channel", "CHANNEL_ID_UNKNOWN"),
        ("@bad_bot", "BOT_ID_UNKNOWN"),
    ]
    assert target == {"channel_ids": ["@good", "@bad_channel"], "bot_ids": ["@bad_bot"]}


@pytest.mark.asyncio
async def test_username_resolution_aborts_on_network_failure_without_partial_changes() -> None:
    class Client:
        async def call(self, method: str, params: dict[str, Any]) -> dict[str, int]:
            if params["channel_id"] == "@offline":
                raise AdsApiUnavailable()
            return {"channel_id": 55}

    target = {"channel_ids": ["@good", "@offline"]}
    with pytest.raises(AdsApiUnavailable):
        await AdsService(Client()).resolve_target_usernames(target)
    assert target["channel_ids"] == ["@good", "@offline"]


@pytest.mark.asyncio
async def test_wizard_displays_each_failed_username(tmp_path: Path) -> None:
    class Client:
        async def call(self, method: str, params: dict[str, Any]) -> dict[str, int]:
            raise AdsApiError("BOT_ID_UNKNOWN")

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": settings, "ads_service": AdsService(Client())}
        ),
        user_data={"language": "en", "role": "admin"},
    )
    await save_draft(
        db,
        10,
        "target_json",
        {"target_type": "bots", "audience_work": {"type": "bots", "bot_ids": ["@bad1", "@bad2"]}},
    )
    query = SimpleNamespace(edit_message_text=AsyncMock())
    update = SimpleNamespace(
        callback_query=query, effective_user=SimpleNamespace(id=10), effective_message=None
    )
    await wizard_callback(update, context, "wiz:aud:done")
    text = query.edit_message_text.await_args.args[0]
    assert "@bad1: BOT_ID_UNKNOWN" in text and "@bad2: BOT_ID_UNKNOWN" in text
    stored = await get_draft(db, 10)
    assert stored is not None and stored[0] == "target_json"


@pytest.mark.asyncio
async def test_many_failed_usernames_are_split_across_messages(tmp_path: Path) -> None:
    class Client:
        async def call(self, method: str, params: dict[str, Any]) -> dict[str, int]:
            raise AdsApiError("BOT_ID_UNKNOWN")

    db = tmp_path / "bot.db"
    await initialize_database(db)
    await upsert_user(db, 10, UserRole.ADMIN)
    settings = Settings(bot_token="123:fake", admin_ids="10", database_path=db)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": settings, "ads_service": AdsService(Client())}
        ),
        user_data={"language": "en", "role": "admin"},
    )
    names = [f"@{'a' * 26}{index:03d}" for index in range(100)]
    await save_draft(
        db,
        10,
        "target_json",
        {"target_type": "bots", "audience_work": {"type": "bots", "bot_ids": names}},
    )
    query = SimpleNamespace(edit_message_text=AsyncMock())
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        callback_query=query, effective_user=SimpleNamespace(id=10), effective_message=message
    )
    await wizard_callback(update, context, "wiz:aud:done")
    messages = [
        query.edit_message_text.await_args.args[0],
        *(call.args[0] for call in message.reply_text.await_args_list),
    ]
    assert len(messages) > 1 and all(len(text) <= 4000 for text in messages)
    assert all(any(name in text for text in messages) for name in names)
