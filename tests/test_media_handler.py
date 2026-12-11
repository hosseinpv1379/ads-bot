from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from adsbot.bot.handlers import (
    _begin_edit,
    _receive_wizard,
    menu_callback,
    unsupported_attachment,
    wizard_callback,
)
from adsbot.config import Settings
from adsbot.db.store import get_draft, initialize_database, save_draft, upsert_user
from adsbot.domain.enums import UserRole
from adsbot.services.actions import ActionService
from adsbot.services.ads import AdsService


class FakeMediaClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None, Any, bool | None]] = []

    async def get_current_account(self) -> dict[str, str]:
        return {"account_id": "account-1", "currency": "EUR", "remaining_budget": "100"}

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        multipart: Any = None,
        retry: bool | None = None,
    ) -> dict[str, str]:
        self.calls.append((method, params, multipart, retry))
        return {"photo_id": "uploaded-photo"}

    async def get_ads_by_id(
        self, ad_ids: list[int], *, return_target: bool = True
    ) -> list[dict[str, Any]]:
        return [
            {
                "ad_id": ad_ids[0],
                "title": "Test",
                "status": "active",
                "currency": "EUR",
                "cpm": "1.25",
                "target": {"type": "channels"},
                "remaining_budget": "1",
            }
        ]


class FakeTelegramFile:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def download_to_memory(self, output: BytesIO) -> None:
        output.write(self.data)


class FakeBot:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.file_ids: list[str] = []

    async def get_file(self, file_id: str) -> FakeTelegramFile:
        self.file_ids.append(file_id)
        return FakeTelegramFile(self.data)


def make_jpeg() -> bytes:
    output = BytesIO()
    Image.new("RGB", (640, 360), color=(100, 30, 50)).save(output, format="JPEG")
    return output.getvalue()


async def setup_media_context(
    database_path: Path, *, read_only: bool = False, role: str = "admin"
) -> tuple[Any, Any, FakeMediaClient]:
    settings = Settings(
        bot_token="123:fake",
        admin_ids="10",
        viewer_ids="20",
        read_only=read_only,
        database_path=database_path,
    )
    await initialize_database(database_path)
    await upsert_user(database_path, 10, UserRole.ADMIN)
    await upsert_user(database_path, 20, UserRole.VIEWER)
    client = FakeMediaClient()
    service = ActionService(settings, client)  # type: ignore[arg-type]
    payload = make_jpeg()
    bot = FakeBot(payload)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "settings": settings,
                "actions_service": service,
                "ads_service": AdsService(client),
            }
        ),
        user_data={"language": "fa", "role": role},
        bot=bot,
    )
    return context, bot, client


async def save_media_draft(database_path: Path, user_id: int = 10) -> None:
    await save_draft(
        database_path,
        user_id,
        "media",
        {
            "target_type": "channels",
            "account_id": "account-1",
            "promote_url": "https://t.me/example",
            "website_info": {},
        },
    )


def make_message(*, document: Any = None) -> SimpleNamespace:
    return SimpleNamespace(document=document, reply_text=AsyncMock())


def make_callback_update(query: Any) -> SimpleNamespace:
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=10),
        effective_message=None,
    )


def make_attachment_update(message: Any) -> SimpleNamespace:
    return SimpleNamespace(
        callback_query=None,
        effective_user=SimpleNamespace(id=10),
        effective_message=message,
    )


async def test_media_wizard_selection_uploads_document_and_saves_only_id(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "adsbot.sqlite3"
    context, bot, client = await setup_media_context(database_path)
    await save_media_draft(database_path)
    query = SimpleNamespace(edit_message_text=AsyncMock())
    callback_update = make_callback_update(query)

    await wizard_callback(callback_update, context, "wiz:media:photo")
    stored = await get_draft(database_path, 10)
    assert stored is not None and stored[1]["media_upload_type"] == "photo"

    payload = bot.data
    document = SimpleNamespace(file_id="telegram-file-1", file_size=len(payload))
    message = make_message(document=document)
    await unsupported_attachment(make_attachment_update(message), context)

    stored = await get_draft(database_path, 10)
    assert stored is not None
    assert stored[1]["media_params"] == {"photo_id": "uploaded-photo"}
    assert "media_upload_type" not in stored[1]
    assert bot.file_ids == ["telegram-file-1"]
    method, params, multipart, retry = client.calls[0]
    assert method == "uploadAdPhoto"
    assert params is None
    assert multipart["file"][0] == "photo.jpg"
    assert multipart["file"][1] == payload
    assert multipart["file"][2] == "image/jpeg"
    assert retry is False


async def test_edit_photo_upload_prepares_confirmation_without_editing_ad(tmp_path: Path) -> None:
    database_path = tmp_path / "adsbot.sqlite3"
    context, bot, client = await setup_media_context(database_path)
    query = SimpleNamespace(edit_message_text=AsyncMock())
    await _begin_edit(make_callback_update(query), context, 44, "photo_id")
    document = SimpleNamespace(file_id="image-id", file_size=len(bot.data))
    message = make_message(document=document)
    await unsupported_attachment(make_attachment_update(message), context)
    draft = await get_draft(database_path, 10)
    assert draft is not None and draft[0] == "edit_preview"
    assert draft[1]["after"] == "uploaded-photo"
    assert [call[0] for call in client.calls] == ["uploadAdPhoto"]


async def test_back_from_edit_input_allows_selecting_another_field(tmp_path: Path) -> None:
    database_path = tmp_path / "adsbot.sqlite3"
    context, _, _ = await setup_media_context(database_path)
    query = SimpleNamespace(edit_message_text=AsyncMock(), answer=AsyncMock(), data="ad:edit:44")
    update = make_callback_update(query)
    await _begin_edit(update, context, 44, "title")
    await menu_callback(update, context)
    assert await get_draft(database_path, 10) is None
    await _begin_edit(update, context, 44, "text")
    draft = await get_draft(database_path, 10)
    assert draft is not None and draft[1]["field"] == "text"


async def test_cpm_shortcut_prepares_confirmation_without_writing(tmp_path: Path) -> None:
    database_path = tmp_path / "adsbot.sqlite3"
    context, _, client = await setup_media_context(database_path)
    query = SimpleNamespace(
        edit_message_text=AsyncMock(), answer=AsyncMock(), data="edit:cpm:44:up"
    )
    update = make_callback_update(query)
    await _begin_edit(update, context, 44, "cpm")
    await menu_callback(update, context)
    draft = await get_draft(database_path, 10)
    assert draft is not None and draft[0] == "edit_preview"
    assert draft[1]["before"] == "1.25" and draft[1]["after"] == "1.38"
    assert client.calls == []


async def test_website_and_advanced_wizard_without_json(tmp_path: Path) -> None:
    database_path = tmp_path / "adsbot.sqlite3"
    context, _, client = await setup_media_context(database_path)
    values = {
        "title": "Demo",
        "target_type": "users",
        "target": {"type": "users", "country_codes": []},
        "placement": "channel_post",
        "promote_url": "https://example.com",
        "text": "Text",
        "cpm": "1",
        "initial_budget": "0",
        "daily_budget_limit": "0",
        "currency": "EUR",
        "account_id": "account-1",
    }
    await save_draft(database_path, 10, "website_info", values)
    query = SimpleNamespace(edit_message_text=AsyncMock())
    callback = make_callback_update(query)
    await wizard_callback(callback, context, "wiz:site:done")
    assert (await get_draft(database_path, 10))[0] == "website_info"
    message = make_message()
    message.text = "Example site"
    assert await _receive_wizard(make_attachment_update(message), context)
    await wizard_callback(callback, context, "wiz:site:b:learn_more")
    await wizard_callback(callback, context, "wiz:site:done")
    stored = await get_draft(database_path, 10)
    assert stored is not None and stored[0] == "media"
    assert stored[1]["website_info"] == {"website_name": "Example site", "button": "learn_more"}
    await save_draft(database_path, 10, "advanced", stored[1])
    await wizard_callback(callback, context, "wiz:adv:f:3")
    await wizard_callback(callback, context, "wiz:adv:pic")
    await wizard_callback(callback, context, "wiz:adv:info")
    message.text = "Additional details"
    assert await _receive_wizard(make_attachment_update(message), context)
    await wizard_callback(callback, context, "wiz:adv:done")
    stored = await get_draft(database_path, 10)
    assert stored is not None and stored[0] == "preview"
    assert stored[1]["advanced"] == {
        "impression_frequency": 3,
        "show_userpic": True,
        "additional_info": "Additional details",
    }
    assert "action_id" in stored[1] and client.calls == []


async def test_failed_create_preview_returns_to_editable_draft(tmp_path: Path) -> None:
    database_path = tmp_path / "adsbot.sqlite3"
    context, _, client = await setup_media_context(database_path)
    values = {
        "title": "Demo",
        "target_type": "channels",
        "target": {"type": "channels"},
        "placement": "channel_post",
        "promote_url": "https://t.me/demo",
        "text": "Text",
        "cpm": "1",
        "initial_budget": "51",
        "daily_budget_limit": "0",
        "currency": "EUR",
    }
    await save_draft(database_path, 10, "advanced", values)
    query = SimpleNamespace(edit_message_text=AsyncMock())
    await wizard_callback(make_callback_update(query), context, "wiz:adv:done")
    draft = await get_draft(database_path, 10)
    assert draft is not None and draft[0] == "advanced" and "action_id" not in draft[1]
    assert draft[1]["initial_budget"] == "51" and client.calls == []
    buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert any(button.callback_data == "wiz:back" for row in buttons for button in row)


async def test_read_only_media_attachment_never_downloads_or_uploads(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "adsbot.sqlite3"
    context, bot, client = await setup_media_context(database_path, read_only=True)
    await save_media_draft(database_path)
    await save_draft(
        database_path,
        10,
        "media",
        {
            "target_type": "channels",
            "promote_url": "https://t.me/example",
            "website_info": {},
            "media_upload_type": "photo",
        },
    )
    document = SimpleNamespace(file_id="telegram-file-2", file_size=20)
    message = make_message(document=document)

    await unsupported_attachment(make_attachment_update(message), context)

    assert bot.file_ids == []
    assert client.calls == []
    assert (
        message.reply_text.await_args.args[0] == "حالت فقط‌خواندنی روشن است؛ هیچ تغییری ارسال نشد."
    )


@pytest.mark.asyncio
async def test_media_upload_rejects_draft_from_another_account(tmp_path: Path) -> None:
    db = tmp_path / "bot.db"
    context, bot, client = await setup_media_context(db)
    await save_media_draft(db)
    await wizard_callback(make_callback_update(SimpleNamespace(edit_message_text=AsyncMock())), context, "wiz:media:photo")
    async def other_account() -> dict[str, str]:
        return {"account_id": "account-2", "currency": "EUR", "remaining_budget": "100"}
    client.get_current_account = other_account  # type: ignore[method-assign]
    document = SimpleNamespace(file_id="file", file_size=len(bot.data))
    await unsupported_attachment(make_attachment_update(make_message(document=document)), context)
    assert bot.file_ids == [] and client.calls == []
