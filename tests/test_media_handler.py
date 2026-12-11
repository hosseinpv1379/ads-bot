from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from PIL import Image

from adsbot.bot.handlers import unsupported_attachment, wizard_callback
from adsbot.config import Settings
from adsbot.db.store import get_draft, initialize_database, save_draft, upsert_user
from adsbot.domain.enums import UserRole
from adsbot.services.actions import ActionService


class FakeMediaClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None, Any, bool | None]] = []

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
            bot_data={"settings": settings, "actions_service": service}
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
    assert message.reply_text.await_args.args[0] == "حالت فقط‌خواندنی روشن است؛ هیچ تغییری ارسال نشد."
