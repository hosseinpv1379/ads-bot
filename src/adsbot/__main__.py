"""ورودی اجرای `python -m adsbot`."""

import logging
from datetime import time as clock_time
from typing import Any
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import Application, ApplicationBuilder, ContextTypes
from telegram.request import HTTPXRequest

from adsbot.ads_api import AdsApiClient
from adsbot.bot.commands import sync_command_menu
from adsbot.bot.handlers import register_handlers
from adsbot.config import Settings
from adsbot.db.store import get_user_language, initialize_database
from adsbot.diagnostics import install_secret_filter, traceback_frames
from adsbot.i18n import translate
from adsbot.services.actions import ActionService
from adsbot.services.ads import AdsService
from adsbot.services.maintenance import cleanup_database, write_heartbeat
from adsbot.services.monitoring import alert_recipients, daily_report, daily_report_time, watch_ads


def _log_job_error(message: str, error: Exception) -> None:
    logging.getLogger(__name__).error(
        "%s با خطای %s پایان یافت؛ محل خطا:\n%s",
        message,
        type(error).__name__,
        traceback_frames(error),
    )


def build_application(settings: Settings) -> Application[Any, Any, Any, Any, Any, Any]:
    builder: ApplicationBuilder[Any, Any, Any, Any, Any, Any] = (
        Application.builder()
        .token(settings.bot_token.get_secret_value())
        .post_init(post_init)
        .post_shutdown(post_shutdown)
    )
    if settings.proxy_url:
        builder = builder.request(HTTPXRequest(proxy=settings.proxy_url)).get_updates_request(
            HTTPXRequest(proxy=settings.proxy_url)
        )

    application = builder.build()
    application.bot_data["settings"] = settings
    if settings.telegram_ads_token is not None:
        client = AdsApiClient(
            settings.telegram_ads_token.get_secret_value(), proxy_url=settings.proxy_url
        )
        application.bot_data["ads_api"] = client
        application.bot_data["ads_service"] = AdsService(client)
        application.bot_data["actions_service"] = ActionService(settings, client)
    register_handlers(application)
    return application


async def post_init(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    settings: Settings = application.bot_data["settings"]
    await initialize_database(settings.database_path)
    await sync_command_menu(application, settings.default_lang)
    if settings.telegram_ads_token is not None and application.job_queue is not None:
        actions = application.bot_data.get("actions_service")
        if isinstance(actions, ActionService):
            try:
                result = await actions.reconcile_unknown_actions(recover_interrupted=True)
                await notify_reconciled(application, settings, result)
            except Exception as error:
                _log_job_error("بازیابی وضعیت عملیات", error)
        application.job_queue.run_repeating(
            run_deletion_jobs, interval=60, first=10, name="delete_runner"
        )
        application.job_queue.run_repeating(
            run_reconciliation, interval=600, first=20, name="reconcile"
        )
        application.job_queue.run_repeating(run_watch_ads, interval=300, first=20, name="watch_ads")
        application.job_queue.run_daily(
            run_daily_report, time=daily_report_time(settings.tz), name="daily_report"
        )
    if application.job_queue is not None:
        await cleanup_database(settings.database_path)
        application.job_queue.run_repeating(run_heartbeat, interval=30, first=0, name="heartbeat")
        application.job_queue.run_daily(
            run_cleanup,
            time=clock_time(hour=3, minute=0, tzinfo=ZoneInfo(settings.tz)),
            name="cleanup",
        )
    logging.getLogger(__name__).info("ربات آمادهٔ دریافت پیام خصوصی ادمین‌ها است")


async def post_shutdown(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    client = application.bot_data.get("ads_api")
    if isinstance(client, AdsApiClient):
        await client.close()
    logging.getLogger(__name__).info("ربات متوقف شد")


async def run_deletion_jobs(context: ContextTypes.DEFAULT_TYPE) -> None:
    application = context.application
    actions = application.bot_data.get("actions_service")
    settings: Settings = application.bot_data["settings"]
    if not isinstance(actions, ActionService):
        return
    try:
        notifications = await actions.run_deletion_jobs()
    except Exception as error:
        _log_job_error("اجرای کارهای حذف", error)
        return
    finally:
        service = application.bot_data.get("ads_service")
        if isinstance(service, AdsService):
            service.invalidate()
    for item in notifications:
        user_id = int(str(item["user_id"]))
        if settings.role_for(user_id) is None:
            continue
        language = await get_user_language(settings.database_path, user_id, settings.default_lang)
        state = str(item["state"])
        if state == "done":
            key = "delete_completed"
        elif state == "cancelled":
            key = "delete_cancelled_by_reactivation"
        elif state == "unknown":
            key = "delete_unknown_job"
        else:
            key = "delete_failed_job"
        try:
            await application.bot.send_message(
                chat_id=user_id,
                text=translate(language, key, ad_id=item["ad_id"], error=item.get("error", "")),
            )
        except TelegramError:
            logging.getLogger(__name__).warning("ارسال اعلان وضعیت کار حذف انجام نشد")


async def run_reconciliation(context: ContextTypes.DEFAULT_TYPE) -> None:
    application = context.application
    actions = application.bot_data.get("actions_service")
    settings: Settings = application.bot_data["settings"]
    if not isinstance(actions, ActionService):
        return
    try:
        notifications = await actions.reconcile_unknown_actions()
        await notify_reconciled(application, settings, notifications)
    except Exception as error:
        _log_job_error("بازیابی وضعیت عملیات", error)
    finally:
        service = application.bot_data.get("ads_service")
        if isinstance(service, AdsService):
            service.invalidate()


async def notify_reconciled(
    application: Application[Any, Any, Any, Any, Any, Any],
    settings: Settings,
    notifications: list[dict[str, object]],
) -> None:
    for item in notifications:
        user_id = int(str(item["user_id"]))
        if settings.role_for(user_id) is None:
            continue
        language = await get_user_language(settings.database_path, user_id, settings.default_lang)
        state = str(item["state"])
        key = {
            "done": "action_reconciled_done",
            "failed": "action_reconcile_failed",
        }.get(state, "action_reconcile_unknown")
        if state == "unknown" and item.get("error") in {
            "ACCOUNT_CHANGED", "ACCOUNT_BINDING_MISSING", "ACCOUNT_ID_UNKNOWN"
        }:
            key = "action_reconcile_account"
        elif state == "unknown" and item.get("error") == "IDEMPOTENT_PARAM_MISMATCH":
            key = "action_reconcile_key_mismatch"
        ad_id = item.get("ad_id")
        markup = None
        if state == "done" and isinstance(ad_id, int) and not isinstance(ad_id, bool) and ad_id > 0:
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "مشاهدهٔ تبلیغ" if language == "fa" else "View ad",
                            callback_data=f"ad:v:{ad_id}",
                        )
                    ]
                ]
            )
        try:
            await application.bot.send_message(
                chat_id=user_id,
                text=translate(
                    language, key, action_id=item["action_id"], error=item.get("error", "")
                ),
                reply_markup=markup,
            )
        except TelegramError:
            logging.getLogger(__name__).warning("ارسال اعلان بازیابی عملیات انجام نشد")


async def run_watch_ads(context: ContextTypes.DEFAULT_TYPE) -> None:
    application = context.application
    settings: Settings = application.bot_data["settings"]
    service = application.bot_data.get("ads_service")
    if not isinstance(service, AdsService):
        return
    try:
        events = await watch_ads(settings, service)
        recipients = await alert_recipients(settings.database_path)
    except Exception as error:
        _log_job_error("پایش تبلیغ‌ها", error)
        return
    for event in events:
        for user_id in recipients:
            if settings.role_for(user_id) is None:
                continue
            language = await get_user_language(
                settings.database_path, user_id, settings.default_lang
            )
            if event["kind"] == "low_budget":
                text = translate(
                    language,
                    "alert_low_budget",
                    ad_id=event["ad_id"],
                    title=event["title"],
                    remaining=event["remaining"],
                    currency=event["currency"],
                )
            else:
                before = translate(language, f"status_{event['before']}")
                after = translate(language, f"status_{event['after']}")
                text = translate(
                    language,
                    "alert_status",
                    ad_id=event["ad_id"],
                    title=event["title"],
                    before=event["before"] if before == f"status_{event['before']}" else before,
                    after=event["after"] if after == f"status_{event['after']}" else after,
                )
            try:
                await application.bot.send_message(chat_id=user_id, text=text)
            except TelegramError:
                logging.getLogger(__name__).warning("ارسال هشدار تبلیغ انجام نشد")


async def run_daily_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    application = context.application
    settings: Settings = application.bot_data["settings"]
    service = application.bot_data.get("ads_service")
    if not isinstance(service, AdsService):
        return
    try:
        report = await daily_report(service)
        recipients = await alert_recipients(settings.database_path)
    except Exception as error:
        _log_job_error("گزارش روزانه", error)
        return
    for user_id in recipients:
        if settings.role_for(user_id) is None:
            continue
        language = await get_user_language(settings.database_path, user_id, settings.default_lang)
        text = translate(
            language,
            "daily_report",
            date=report["date"],
            views=report["views"],
            clicks=report["clicks"],
            spent=report["spent"],
        )
        try:
            await application.bot.send_message(chat_id=user_id, text=text)
        except TelegramError:
            logging.getLogger(__name__).warning("ارسال گزارش روزانه انجام نشد")


async def run_cleanup(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    try:
        await cleanup_database(settings.database_path)
    except Exception as error:
        _log_job_error("پاک‌سازی پایگاه داده", error)


async def run_heartbeat(_: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        write_heartbeat()
    except OSError as error:
        _log_job_error("ثبت heartbeat", error)


def main() -> None:
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    install_secret_filter(settings)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)

    build_application(settings).run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
