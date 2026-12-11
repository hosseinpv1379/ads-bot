import json
import time
from pathlib import Path

import pytest
from telegram.ext import Application

from adsbot.bot.handlers import _apply_wizard_value, _settings_text, register_handlers
from adsbot.config import Settings
from adsbot.domain.enums import UserRole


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
