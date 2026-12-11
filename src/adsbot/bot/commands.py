"""فهرست فرمان‌های قابل‌نمایش در منوی تلگرام."""

import logging
from typing import Any

from telegram import BotCommand, BotCommandScopeChat
from telegram.error import TelegramError
from telegram.ext import Application

from adsbot.i18n import translate

logger = logging.getLogger(__name__)

_COMMANDS = (
    ("start", "command_start"),
    ("ads", "command_ads"),
    ("stats", "command_stats"),
    ("settings", "command_settings"),
    ("cancel", "command_cancel"),
    ("help", "command_help"),
)


def command_list(language: str, *, is_admin: bool = False) -> list[BotCommand]:
    commands = list(_COMMANDS)
    if is_admin:
        commands.insert(2, ("new", "command_new"))
        commands.insert(3, ("jobs", "command_jobs"))
    return [
        BotCommand(command, translate(language, description_key))
        for command, description_key in commands
    ]


async def sync_command_menu(
    application: Application[Any, Any, Any, Any, Any, Any],
    language: str,
    *,
    chat_id: int | None = None,
    is_admin: bool = False,
) -> None:
    """فهرست فرمان‌ها را برای نصب یا یک گفت‌وگوی خصوصی هماهنگ می‌کند."""

    try:
        scope = BotCommandScopeChat(chat_id=chat_id) if chat_id is not None else None
        await application.bot.set_my_commands(
            command_list(language, is_admin=is_admin), scope=scope
        )
    except TelegramError as error:
        # خطای این درخواست نباید مانع راه‌اندازی یا تغییر زبان رابط شود.
        logger.warning("به‌روزرسانی منوی فرمان‌ها ناموفق بود (%s)", type(error).__name__)
