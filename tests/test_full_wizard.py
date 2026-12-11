from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from adsbot.bot.handlers import _receive_wizard, menu_callback, new_ad, wizard_callback
from adsbot.config import Settings
from adsbot.db.store import get_draft, initialize_database, upsert_user
from adsbot.domain.enums import UserRole
from adsbot.services.actions import ActionService
from adsbot.services.ads import AdsService


class WizardClient:
    def __init__(self) -> None:
        self.created: list[tuple[dict[str, Any], str | None]] = []

    async def get_current_account(self) -> dict[str, str]:
        return {
            "account_id": "account-1",
            "currency": "EUR",
            "remaining_budget": "100",
            "spent_budget": "0",
            "ads_budget": "0",
        }

    async def get_ads_by_id(
        self, ids: list[int], *, return_target: bool = True
    ) -> list[dict[str, Any]]:
        return [{"ad_id": ids[0], "title": "New", "status": "ready_for_review", "currency": "EUR"}]

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        **_: Any,
    ) -> Any:
        if method == "getTargetChannel":
            return {"channel_id": 55}
        if method == "getTargetBot":
            return {"bot_id": 77}
        if method == "getTargetCountriesList":
            return [{"country_code": "IR", "name": "Iran"}]
        if method == "createAd":
            self.created.append((params or {}, idempotency_key))
            return {"ad_id": 99}
        raise AssertionError(method)


@pytest.mark.asyncio
@pytest.mark.parametrize("target_type", ["channels", "users", "bots", "search"])
async def test_wizard_builds_paused_zero_budget_ad_and_confirms_once(
    tmp_path: Path, target_type: str
) -> None:
    database = tmp_path / "bot.db"
    await initialize_database(database)
    await upsert_user(database, 10, UserRole.ADMIN)
    settings = Settings(
        bot_token="123:fake", admin_ids="10", database_path=database, read_only=False
    )
    client = WizardClient()
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "settings": settings,
                "ads_service": AdsService(client),
                "actions_service": ActionService(settings, client),
            }
        ),
        user_data={"role": "admin", "language": "en"},
    )
    user = SimpleNamespace(id=10)
    message = SimpleNamespace(text="", reply_text=AsyncMock())
    text_update = SimpleNamespace(
        effective_user=user, effective_message=message, callback_query=None
    )
    query = SimpleNamespace(edit_message_text=AsyncMock(), answer=AsyncMock(), data="")
    callback = SimpleNamespace(effective_user=user, effective_message=None, callback_query=query)

    async def send(value: str) -> None:
        message.text = value
        assert await _receive_wizard(text_update, context)

    async def press(value: str) -> None:
        await wizard_callback(callback, context, value)

    await new_ad(text_update, context)
    await send("Internal title")
    await press(f"wiz:target:{target_type}")
    await press("wiz:place:channel_post")
    if target_type in {"channels", "bots"}:
        await press("wiz:aud:f:chan" if target_type == "channels" else "wiz:aud:f:bot")
        await send("@example")
    elif target_type == "users":
        await press("wiz:aud:f:country")
        await press("wiz:aud:i:0")
        await press("wiz:aud:menu")
    else:
        await press("wiz:aud:f:query")
        await send("hello, world")
    await press("wiz:aud:done")
    if target_type != "search":
        await send("Ad text")
    await send("https://t.me/example")
    await press("wiz:skip")
    await press("wiz:skip")
    await send("۱٫۲۵")
    await press("wiz:skip")
    await press("wiz:skip")
    await press("wiz:skip")
    await press("wiz:adv:done")
    draft = await get_draft(database, 10)
    assert draft is not None and draft[0] == "preview"
    assert client.created == []
    old_action = str(draft[1]["action_id"])
    buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert any(button.callback_data == "wiz:back" for row in buttons for button in row)
    await press("wiz:back")
    draft = await get_draft(database, 10)
    assert draft is not None and draft[0] == "advanced" and "action_id" not in draft[1]
    query.data = f"ok:{old_action}"
    await menu_callback(callback, context)
    assert client.created == []
    await press("wiz:adv:done")
    draft = await get_draft(database, 10)
    assert draft is not None and draft[0] == "preview"
    action_id = str(draft[1]["action_id"])
    assert action_id != old_action
    query.data = f"ok:{action_id}"
    await menu_callback(callback, context)
    await menu_callback(callback, context)
    assert len(client.created) == 1
    body, key = client.created[0]
    assert key and body["target"]["type"] == target_type
    assert body["initial_budget"] == "0" and body["is_paused"] is True
    if target_type == "channels":
        assert body["target"]["channel_ids"] == [55]
    elif target_type == "users":
        assert body["target"]["country_codes"] == ["IR"]
    elif target_type == "bots":
        assert body["target"]["bot_ids"] == [77]
    else:
        assert body["target"]["search_queries"] == ["hello", "world"]
    assert await get_draft(database, 10) is None
