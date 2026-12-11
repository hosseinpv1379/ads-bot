"""فرمان‌ها، کنترل دسترسی و جریان‌های کاربری ربات."""

import io
import json
import logging
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter, ValidationError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from adsbot.ads_api import AdsApiError, TargetResolutionError
from adsbot.bot.audience import (
    CATALOGS,
    FIELDS,
    audience_menu,
    catalog_menu,
    fields_for,
    parse_field_value,
)
from adsbot.bot.commands import sync_command_menu
from adsbot.bot.keyboards import (
    action_confirmation,
    ad_detail,
    ad_stats_menu,
    ads_page,
    advanced_menu,
    back_to_menu,
    created_ad_actions,
    edit_fields,
    edit_input_controls,
    main_menu,
    settings_menu,
    stats_menu,
    website_menu,
    weekly_schedule_menu,
    wizard_choices,
)
from adsbot.config import Settings
from adsbot.db.store import (
    delete_draft,
    get_draft,
    get_user_alerts,
    get_user_language,
    save_draft,
    set_user_alerts,
    set_user_language,
    upsert_user,
)
from adsbot.diagnostics import traceback_frames
from adsbot.domain.enums import BUTTON_TYPES, UserRole
from adsbot.domain.media import (
    MediaKind,
    MediaValidationError,
    max_media_bytes,
    validate_media_payload,
)
from adsbot.domain.models import Ad
from adsbot.domain.money import (
    MoneyKind,
    adjust_cpm,
    format_money,
    parse_decimal_input,
    validate_money,
)
from adsbot.domain.schedule import Schedule
from adsbot.domain.targets import AdTarget, target_from_api
from adsbot.i18n import translate
from adsbot.services.actions import ActionRejected, ActionService, editable_hash
from adsbot.services.ads import AdsService
from adsbot.services.stats import PERIODS, stats_csv, summarize_stats

logger = logging.getLogger(__name__)


def _user_data(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    if context.user_data is None:
        raise RuntimeError("Private user data is unavailable")
    return context.user_data


def _settings(context: ContextTypes.DEFAULT_TYPE) -> Settings:
    settings = context.application.bot_data.get("settings")
    if not isinstance(settings, Settings):
        raise RuntimeError("Application settings are unavailable")
    return settings


def _language(context: ContextTypes.DEFAULT_TYPE) -> str:
    language = _user_data(context).get("language", _settings(context).default_lang)
    return language if language in {"fa", "en"} else _settings(context).default_lang


def _role(context: ContextTypes.DEFAULT_TYPE) -> UserRole | None:
    role = _user_data(context).get("role")
    try:
        return UserRole(role) if role is not None else None
    except ValueError:
        return None


def _ads(context: ContextTypes.DEFAULT_TYPE) -> AdsService:
    service = context.application.bot_data.get("ads_service")
    if not isinstance(service, AdsService):
        raise AdsApiError("TOKEN_NOT_CONFIGURED")
    return service


def _actions(context: ContextTypes.DEFAULT_TYPE) -> ActionService:
    service = context.application.bot_data.get("actions_service")
    if not isinstance(service, ActionService):
        raise AdsApiError("TOKEN_NOT_CONFIGURED")
    return service


async def authorize_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هر update دوباره در گفت‌وگوی خصوصی و فهرست مجاز بررسی می‌شود."""

    config = _settings(context)
    chat, user = update.effective_chat, update.effective_user
    if chat is None or chat.type != ChatType.PRIVATE:
        raise ApplicationHandlerStop
    role = config.role_for(user.id) if user is not None else None
    if user is None or role is None:
        raise ApplicationHandlerStop
    _user_data(context)["role"] = role.value
    await upsert_user(config.database_path, user.id, role, config.default_lang)
    _user_data(context)["language"] = await get_user_language(
        config.database_path, user.id, config.default_lang
    )
    synced = context.application.bot_data.setdefault("command_scopes_synced", set())
    if user.id not in synced:
        await sync_command_menu(
            context.application,
            _user_data(context)["language"],
            chat_id=user.id,
            is_admin=role is UserRole.ADMIN,
        )
        synced.add(user.id)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await dashboard(update, context)


async def dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    language = _language(context)
    try:
        account = await _ads(context).account()
        ads = await _ads(context).list_ads()
        active = sum(ad.status == "active" and ad.is_paused is not True for ad in ads)
        text = translate(
            language,
            "dashboard_data",
            currency=account.currency,
            balance=format_money(account.remaining_budget, account.currency),
            spent=format_money(account.spent_budget, account.currency),
            active=active,
            total=len(ads),
        )
    except AdsApiError as error:
        text = _api_error_text(language, error.code)
    await _respond(
        update,
        context,
        text,
        reply_markup=main_menu(language),
        edit=update.callback_query is not None,
    )


async def ads(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        all_ads = await _ads(context).list_ads()
    except AdsApiError as error:
        await _respond(update, context, _api_error_text(_language(context), error.code))
        return
    term = " ".join(context.args or []).strip().casefold()
    _user_data(context)["ads_search"] = term
    _user_data(context)["ads_filter"] = "all"
    _user_data(context)["ads_sort"] = "recent"
    await _render_ads(update, context, all_ads, page=0, edit=update.callback_query is not None)


async def new_ad(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    language = _language(context)
    if _role(context) is not UserRole.ADMIN:
        await _reply(update, context, "admin_required")
        return
    if _settings(context).read_only:
        await _reply(update, context, "read_only")
        return
    user = update.effective_user
    if user is None:
        return
    try:
        account = await _ads(context).account()
        if not account.account_id or not account.account_id.strip():
            raise AdsApiError("ACCOUNT_ID_UNKNOWN")
    except AdsApiError as error:
        await _respond(update, context, _api_error_text(language, error.code))
        return
    existing = await get_draft(_settings(context).database_path, user.id)
    if existing is None:
        await save_draft(
            _settings(context).database_path, user.id, "title", {"currency": account.currency, "account_id": account.account_id}
        )
        step = "title"
    else:
        step, _ = existing
        if step == "delete_confirm":
            await _reply(update, context, "delete_pending_exists")
            return
        if step.startswith("edit_"):
            await _reply(update, context, "edit_pending_exists")
            return
        if step == "preview":
            data = existing[1]
            action_id = str(data.get("action_id", ""))
            if not action_id:
                await _prepare_create_preview(update, context, data)
                return
            state = await _actions(context).status(action_id, user_id=user.id)
            if state == "pending":
                await _display_create_preview(update, context, data)
            elif state in {"expired", "failed", "cancelled"}:
                data.pop("action_id", None)
                await _prepare_create_preview(update, context, data)
            elif state == "done":
                await delete_draft(_settings(context).database_path, user.id)
                await _reply(update, context, "create_done")
            else:
                await _reply(update, context, "action_reconcile_unknown", action_id=action_id)
            return
    await _wizard_prompt(update, context, step)


_WIZARD_ORDER = (
    "title",
    "target_type",
    "placement",
    "target_json",
    "text",
    "promote_url",
    "website_info",
    "media",
    "cpm",
    "initial_budget",
    "daily_budget_limit",
    "schedule",
    "advanced",
    "preview",
)


def _wizard_text(language: str, step: str) -> str:
    fa = {
        "title": "۱/۱۳ — عنوان داخلی آگهی را بفرستید (۱ تا ۱۲۸ بایت UTF‑8).",
        "target_type": "۲/۱۳ — نوع مخاطب را انتخاب کنید.",
        "placement": "۳/۱۳ — محل نمایش را انتخاب کنید.",
        "target_json": '۴/۱۳ — مشخصات مخاطب را به شکل JSON بفرستید. نمونه کانال: {"type":"channels","language_codes":["fa"]}؛ نمونه ربات: {"type":"bots","bot_ids":["@mybot"]}.',
        "text": "۵/۱۳ — متن تبلیغ (۱ تا ۱۶۰ نویسه) را بفرستید.",
        "promote_url": "۶/۱۳ — لینک مقصد را بفرستید (حداکثر ۲۵۶ نویسه).",
        "website_info": '۷/۱۳ — برای لینک خارجی JSON مثل {"website_name":"نام سایت","button":"learn_more"} بفرستید؛ برای لینک Telegram رد کنید.',
        "media": "۸/۱۳ — رسانه اختیاری است. نوع رسانه را انتخاب کنید و فایل را به‌شکل document بفرستید تا تلگرام آن را فشرده نکند.",
        "cpm": "۹/۱۳ — CPM به {currency} را وارد کنید. سقف نصب: {max_cpm}.",
        "initial_budget": "۱۰/۱۳ — بودجهٔ اولیه به {currency} را وارد کنید؛ صفر یعنی بدون بودجه و منتظر بررسی. (برای صفر `0` بفرستید.)",
        "daily_budget_limit": "۱۱/۱۳ — سقف روزانه به {currency} را وارد کنید؛ صفر یعنی بدون سقف.",
        "schedule": '۱۲/۱۳ — یکی از گزینه‌های آماده را بزنید یا JSON بفرستید؛ نمونه: {"week_hours_mask":[0,0,0,0,0,0,0],"timezone":12600}.',
        "advanced": '۱۳/۱۳ — تنظیمات اختیاری را به شکل JSON بفرستید؛ مثل {"impression_frequency":2,"show_userpic":true}.',
    }
    en = {
        "title": "1/13 — Send the internal title (1–128 UTF-8 bytes).",
        "target_type": "2/13 — Choose an audience type.",
        "placement": "3/13 — Choose where the ad appears.",
        "target_json": '4/13 — Send audience settings as JSON. Channel example: {"type":"channels","language_codes":["en"]}; bot example: {"type":"bots","bot_ids":["@mybot"]}.',
        "text": "5/13 — Send ad text (1–160 characters).",
        "promote_url": "6/13 — Send the destination URL (up to 256 characters).",
        "website_info": '7/13 — For an external URL, send JSON such as {"website_name":"My site","button":"learn_more"}; skip for Telegram links.',
        "media": "8/13 — Media is optional. Choose a type and send the file as a document so Telegram does not compress it.",
        "cpm": "9/13 — Enter CPM in {currency}. Installation maximum: {max_cpm}.",
        "initial_budget": "10/13 — Enter initial budget in {currency}; zero leaves it unbudgeted for review. Send 0 for zero.",
        "daily_budget_limit": "11/13 — Enter the daily cap in {currency}; zero means no cap.",
        "schedule": '12/13 — Choose a preset or send JSON, e.g. {"week_hours_mask":[0,0,0,0,0,0,0],"timezone":0}.',
        "advanced": '13/13 — Send optional settings as JSON, e.g. {"impression_frequency":2,"show_userpic":true}.',
    }
    if step == "preview":
        return translate(language, "wizard_preview")
    return (fa if language == "fa" else en).get(step, translate(language, "wizard_expired"))


async def _wizard_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    *,
    edit: bool = False,
    data: dict[str, Any] | None = None,
) -> None:
    language = _language(context)
    draft = data
    if draft is None and update.effective_user is not None:
        user = update.effective_user
        if user is None:
            return
        stored = await get_draft(_settings(context).database_path, user.id)
        draft = stored[1] if stored is not None else {}
    if step == "target_json" and draft is not None:
        target = _audience_work(draft)
        prompt = (
            "تنظیمات مخاطب را انتخاب کنید و سپس ادامه را بزنید."
            if language == "fa"
            else "Choose audience settings, then press Continue."
        )
        await _respond(
            update, context, prompt, reply_markup=audience_menu(target, language), edit=edit
        )
        return
    if step == "schedule" and draft is not None and isinstance(draft.get("schedule_editor"), dict):
        await _show_weekly_schedule(update, context, draft, edit=edit)
        return
    if step == "website_info" and draft is not None:
        info = draft.get("website_info", {})
        info = info if isinstance(info, dict) else {}
        name, button = info.get("website_name", "—"), info.get("button")
        prompt = (
            f"نام سایت را بفرستید و دکمه را انتخاب کنید.\nنام فعلی: {name}"
            if language == "fa"
            else f"Send the website name and choose a button.\nCurrent name: {name}"
        )
        await _respond(
            update,
            context,
            prompt,
            reply_markup=website_menu(language, str(button) if button else None),
            edit=edit,
        )
        return
    if step == "advanced" and draft is not None:
        advanced = draft.get("advanced", {})
        advanced = advanced if isinstance(advanced, dict) else {}
        info = advanced.get("additional_info") or "—"
        prompt = (
            f"تنظیمات اختیاری؛ ردیف اول تعداد نمایش روزانه است.\nاطلاعات تکمیلی: {info}"
            if language == "fa"
            else f"Optional settings; the first row is daily impression frequency.\nAdditional info: {info}"
        )
        if draft.get("advanced_input"):
            prompt += "\n" + (
                "متن اطلاعات تکمیلی را بفرستید (حداکثر ۶۴ نویسه)."
                if language == "fa"
                else "Send additional info (up to 64 characters)."
            )
        await _respond(
            update,
            context,
            prompt,
            reply_markup=advanced_menu(
                language, advanced.get("impression_frequency"), bool(advanced.get("show_userpic"))
            ),
            edit=edit,
        )
        return
    currency = str((draft or {}).get("currency", "EUR"))
    prompt = _wizard_text(language, step)
    prompt = prompt.replace("{currency}", currency).replace(
        "{max_cpm}", format_money(_settings(context).max_cpm, currency, "cpm")
    )
    await _respond(
        update,
        context,
        prompt,
        reply_markup=wizard_choices(step, language),
        edit=edit,
    )


async def _advance_wizard(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    data: dict[str, Any],
    next_step: str,
    *,
    edit: bool = False,
) -> None:
    user = update.effective_user
    if user is None:
        return
    await save_draft(_settings(context).database_path, user.id, next_step, data)
    if next_step == "preview":
        await _prepare_create_preview(update, context, data, edit=edit)
    else:
        await _wizard_prompt(update, context, next_step, edit=edit, data=data)


async def _prepare_create_preview(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    data: dict[str, Any],
    *,
    edit: bool = False,
) -> None:
    language = _language(context)
    user = update.effective_user
    if user is None:
        return
    if data.get("action_id"):
        await _display_create_preview(update, context, data, edit=edit)
        return
    params: dict[str, Any] = {
        "title": data["title"],
        "target": data["target"],
        "placement": data["placement"],
        "promote_url": data["promote_url"],
        "cpm": data["cpm"],
        "initial_budget": data["initial_budget"],
        "daily_budget_limit": data["daily_budget_limit"],
        "is_paused": True,
    }
    if data.get("text"):
        params["text"] = data["text"]
    params.update(data.get("website_info", {}))
    params.update(data.get("media_params", {}))
    params.update(data.get("schedule_params", {}))
    params.update(data.get("advanced", {}))
    try:
        await _actions(context).verify_draft_account(data.get("account_id"))
        action_id = await _actions(context).prepare_create(
            user_id=user.id,
            role=_role(context) or UserRole.VIEWER,
            params=params,
            currency=str(data["currency"]),
        )
    except (AdsApiError, ActionRejected) as error:
        code = error.code if isinstance(error, AdsApiError) else str(error)
        await save_draft(_settings(context).database_path, user.id, "advanced", data)
        advanced = data.get("advanced", {})
        advanced = advanced if isinstance(advanced, dict) else {}
        await _respond(
            update,
            context,
            _api_error_text(language, code),
            reply_markup=advanced_menu(
                language, advanced.get("impression_frequency"), bool(advanced.get("show_userpic"))
            ),
            edit=edit,
        )
        return
    data["action_id"] = action_id
    await save_draft(_settings(context).database_path, user.id, "preview", data)
    await _display_create_preview(update, context, data, edit=edit)


async def _display_create_preview(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    data: dict[str, Any],
    *,
    edit: bool = False,
) -> None:
    language = _language(context)
    target_json = json.dumps(data.get("target", {}), ensure_ascii=False, default=str)[:800]
    website = json.dumps(data.get("website_info", {}), ensure_ascii=False, default=str)
    media = json.dumps(data.get("media_params", {}), ensure_ascii=False, default=str)
    schedule = json.dumps(data.get("schedule_params", {}), ensure_ascii=False, default=str)
    advanced = json.dumps(data.get("advanced", {}), ensure_ascii=False, default=str)
    summary = translate(
        language,
        "create_preview",
        title=data["title"],
        target=data["target_type"],
        placement=data["placement"],
        cpm=format_money(Decimal(data["cpm"]), data["currency"], "cpm"),
        budget=format_money(Decimal(data["initial_budget"]), data["currency"], "budget"),
        daily=format_money(Decimal(data["daily_budget_limit"]), data["currency"], "budget"),
        url=data["promote_url"],
        text=data.get("text") or "—",
        target_json=target_json or "—",
        website=website or "—",
        media=media or "—",
        schedule=schedule or "—",
        advanced=advanced or "—",
        source_ad_id=data.get("source_ad_id", "—"),
        paused=translate(language, "yes"),
    )
    schedule_params = data.get("schedule_params", {})
    if isinstance(schedule_params, dict) and (
        "activate_date" in schedule_params or "deactivate_date" in schedule_params
    ):
        summary += "\n\n" + translate(language, "schedule_overrides_pause_warning")
    action_id = str(data.get("action_id", ""))
    await _respond(
        update,
        context,
        summary,
        reply_markup=action_confirmation(action_id, language, allow_back=True),
        edit=edit,
    )


async def _copy_ad(update: Update, context: ContextTypes.DEFAULT_TYPE, ad_id: int) -> None:
    language = _language(context)
    user = update.effective_user
    if user is None or _role(context) is not UserRole.ADMIN:
        await _respond(update, context, translate(language, "admin_required"), edit=True)
        return
    if _settings(context).read_only:
        await _respond(update, context, translate(language, "read_only"), edit=True)
        return
    if await get_draft(_settings(context).database_path, user.id) is not None:
        await _respond(update, context, translate(language, "edit_pending_exists"), edit=True)
        return
    try:
        account_id = await _actions(context).current_account_id()
        ad = await _ads(context).ad(ad_id)
        if ad.target is None or ad.currency is None or ad.cpm is None or ad.placement is None:
            raise ActionRejected("COPY_SOURCE_INCOMPLETE")
        target_data = target_from_api(ad.target)
        suffix = " (copy)"
        title = ad.title
        while len((title + suffix).encode("utf-8")) > 128:
            title = title[:-1]
        if not title:
            raise ActionRejected("TITLE_INVALID")
        params: dict[str, Any] = {
            "title": title + suffix,
            "target": target_data,
            "placement": ad.placement,
            "promote_url": ad.promote_url or "",
            "cpm": format(ad.cpm, "f"),
            "initial_budget": "0",
            "daily_budget_limit": format(ad.daily_budget_limit or Decimal(0), "f"),
            "is_paused": True,
        }
        if ad.text is not None:
            params["text"] = ad.text
        website_info = {
            key: value
            for key, value in {
                "website_name": ad.website_name,
                "button": ad.button,
                "website_photo_id": ad.website_photo.photo_id if ad.website_photo else None,
            }.items()
            if value is not None
        }
        media_params = {
            key: value
            for key, value in {
                "photo_id": ad.photo.photo_id if ad.photo else None,
                "video_id": ad.video.video_id if ad.video else None,
            }.items()
            if value is not None
        }
        params.update(website_info)
        params.update(media_params)
        if ad.show_userpic is not None:
            params["show_userpic"] = ad.show_userpic
        if ad.impression_frequency is not None:
            params["impression_frequency"] = ad.impression_frequency
        if ad.additional_info:
            params["additional_info"] = ad.additional_info
        if ad.schedule is not None:
            params["schedule"] = ad.schedule.model_dump(exclude_none=True)
    except (AdsApiError, ActionRejected, ValidationError, ValueError) as error:
        if isinstance(error, AdsApiError):
            code = error.code
        elif isinstance(error, ActionRejected):
            code = str(error)
        else:
            code = "COPY_SOURCE_INCOMPLETE"
        await _respond(update, context, _api_error_text(language, code), edit=True)
        return
    draft = {
        "title": params["title"],
        "target_type": target_data["type"],
        "target": target_data,
        "placement": params["placement"],
        "cpm": params["cpm"],
        "initial_budget": "0",
        "daily_budget_limit": params["daily_budget_limit"],
        "promote_url": params["promote_url"],
        "text": params.get("text"),
        "currency": ad.currency,
        "account_id": account_id,
        "website_info": website_info,
        "media_params": media_params,
        "advanced": {
            key: params[key]
            for key in ("show_userpic", "impression_frequency", "additional_info")
            if key in params
        },
        "schedule_params": {
            key: params[key]
            for key in ("schedule", "activate_date", "deactivate_date")
            if key in params
        },
        "source_ad_id": ad.ad_id,
    }
    await save_draft(_settings(context).database_path, user.id, "placement", draft)
    await _wizard_prompt(update, context, "placement", edit=True, data=draft)


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    period = str(_user_data(context).get("stats_period", "7d"))
    await _show_stats(update, context, period if period in PERIODS else "7d")


async def _show_stats(
    update: Update, context: ContextTypes.DEFAULT_TYPE, period: str, ad_id: int | None = None
) -> None:
    language = _language(context)
    window, interval = PERIODS[period]
    now = int(time.time())
    try:
        service = _ads(context)
        rows = (
            await service.account_stats(now - window, now, interval)
            if ad_id is None
            else await service.ad_stats(ad_id, now - window, now, interval)
        )
        totals, spent, currency, lines = summarize_stats(rows)
        if not currency:
            currency = (await service.account()).currency
        ctr = f"{100 * totals['clicks'] / totals['views']:.2f}%" if totals["views"] else "—"
        text = translate(
            language,
            "stats_summary",
            period=translate(language, f"period_{period}"),
            views=totals["views"],
            clicks=totals["clicks"],
            opens=totals["opens"],
            actions=totals["actions"],
            ctr=ctr,
            spent=format_money(spent, currency),
            utc="UTC",
        )
        if ad_id is not None:
            text = (f"تبلیغ {ad_id}\n" if language == "fa" else f"Ad {ad_id}\n") + text
        text += "\n" + translate(language, "stats_interval_note_5m" if interval == 300 else "stats_interval_note_daily")
        if lines:
            text += "\n\n" + "\n".join(lines[:31])
    except (AdsApiError, ValueError) as error:
        code = error.code if isinstance(error, AdsApiError) else "INVALID_STATS_DATA"
        await _respond(
            update, context, _api_error_text(language, code), edit=update.callback_query is not None
        )
        return
    controls = stats_menu(language) if ad_id is None else ad_stats_menu(ad_id, period, language)
    await _respond(
        update, context, text, reply_markup=controls, edit=update.callback_query is not None
    )


async def _send_stats_csv(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    ad_id: int | None = None,
    period: str | None = None,
) -> None:
    query, chat = update.callback_query, update.effective_chat
    if query is None or chat is None:
        return
    language = _language(context)
    selected = period or str(_user_data(context).get("stats_period", "7d"))
    if selected not in PERIODS:
        return
    window, interval = PERIODS[selected]
    now = int(time.time())
    try:
        service = _ads(context)
        rows = (
            await service.account_stats(now - window, now, interval)
            if ad_id is None
            else await service.ad_stats(ad_id, now - window, now, interval)
        )
        payload = io.BytesIO(stats_csv(rows))
        prefix = "account" if ad_id is None else f"ad_{ad_id}"
        await context.bot.send_document(
            chat_id=chat.id,
            document=InputFile(payload, filename=f"telegram_ads_{prefix}_{selected}.csv"),
        )
    except AdsApiError as error:
        await _respond(update, context, _api_error_text(language, error.code), edit=True)
        return
    except (TelegramError, OSError):
        await _respond(update, context, translate(language, "csv_failed"), edit=True)
        return
    controls = stats_menu(language) if ad_id is None else ad_stats_menu(ad_id, selected, language)
    await _respond(
        update, context, translate(language, "csv_sent"), reply_markup=controls, edit=True
    )


async def jobs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    language = _language(context)
    if _role(context) is not UserRole.ADMIN:
        await _reply(update, context, "admin_required")
        return
    try:
        items = await _actions(context).list_deletion_jobs()
    except AdsApiError as error:
        await _respond(update, context, _api_error_text(language, error.code))
        return
    if not items:
        await _respond(update, context, translate(language, "jobs_empty"))
        return
    tz = ZoneInfo(_settings(context).tz)
    rows = []
    lines = [translate(language, "jobs_heading")]
    for item in items[:20]:
        deadline = datetime.fromtimestamp(int(item["run_after"]), tz).strftime("%Y-%m-%d %H:%M")
        if item["state"] == "manual_review":
            lines.append(
                f"{item['ad_id']} · {translate(language, 'job_manual_review')} · {item.get('error_code') or '—'}"
            )
        else:
            lines.append(f"{item['ad_id']} · {item['state']} · {deadline}")
        if (
            item["state"] == "waiting"
            and update.effective_user is not None
            and item["user_id"] == update.effective_user.id
        ):
            rows.append(
                [
                    InlineKeyboardButton(
                        translate(language, "cancel_job", ad_id=item["ad_id"]),
                        callback_data=f"job:c:{item['id']}",
                    )
                ]
            )
        elif (
            item["state"] == "manual_review"
            and update.effective_user is not None
            and item["user_id"] == update.effective_user.id
        ):
            rows.append(
                [
                    InlineKeyboardButton(
                        translate(language, "retry_job", ad_id=item["ad_id"]),
                        callback_data=f"job:r:{item['id']}",
                    )
                ]
            )
    await _respond(
        update, context, "\n".join(lines), reply_markup=InlineKeyboardMarkup(rows) if rows else None
    )


async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    language = _language(context)
    user = update.effective_user
    alerts = (
        await get_user_alerts(_settings(context).database_path, user.id)
        if user is not None
        else True
    )
    await _respond(
        update,
        context,
        _settings_text(language, _settings(context), _role(context), alerts),
        reply_markup=settings_menu(language, alerts_on=alerts),
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _user_data(context).pop("budget_ad_id", None)
    _user_data(context).pop("budget_account_id", None)
    _user_data(context).pop("budget_kind", None)
    action_id = _user_data(context).pop("confirm_action_id", None)
    user = update.effective_user
    if action_id and user is not None:
        await _actions(context).cancel(str(action_id), user_id=user.id)
    if user is not None:
        stored = await get_draft(_settings(context).database_path, user.id)
        if stored is not None:
            draft_action = stored[1].get("action_id")
            if draft_action:
                cancelled = await _actions(context).cancel(str(draft_action), user_id=user.id)
                if not cancelled:
                    state = await _actions(context).status(str(draft_action), user_id=user.id)
                    if state in {"unknown", "executing"} or state is None:
                        await _reply(
                            update, context, "action_reconcile_unknown", action_id=draft_action
                        )
                        return
            await delete_draft(_settings(context).database_path, user.id)
    await _reply(update, context, "cancel")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(update, context, "help")


async def _reply(
    update: Update, context: ContextTypes.DEFAULT_TYPE, key: str, **values: object
) -> None:
    message = update.effective_message
    if message is not None:
        await message.reply_text(
            translate(_language(context), key, **values),
            reply_markup=back_to_menu(_language(context)),
        )


async def _respond(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    reply_markup: Any = None,
    edit: bool = False,
) -> None:
    query = update.callback_query
    if edit and query is not None:
        await query.edit_message_text(text[:4000], reply_markup=reply_markup)
        return
    message = update.effective_message
    if message is not None:
        await message.reply_text(text[:4000], reply_markup=reply_markup)


async def _render_ads(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    ads_list: list[Ad],
    page: int,
    *,
    edit: bool = False,
) -> None:
    language = _language(context)
    term = str(_user_data(context).get("ads_search", ""))
    if term:
        ads_list = [ad for ad in ads_list if term in ad.title.casefold() or term == str(ad.ad_id)]
    status_filter = str(_user_data(context).get("ads_filter", "all"))
    if status_filter == "active":
        ads_list = [ad for ad in ads_list if ad.status == "active" and ad.is_paused is not True]
    elif status_filter == "stopped":
        ads_list = [ad for ad in ads_list if ad.status == "stopped" or ad.is_paused is True]
    elif status_filter == "review":
        ads_list = [ad for ad in ads_list if ad.status in {"in_review", "ready_for_review"}]
    elif status_filter == "declined":
        ads_list = [ad for ad in ads_list if ad.status == "declined"]
    sort_key = str(_user_data(context).get("ads_sort", "recent"))
    if sort_key == "spent":
        ads_list = sorted(ads_list, key=lambda ad: ad.spent_budget or Decimal(0), reverse=True)
    elif sort_key == "ctr":
        ads_list = sorted(ads_list, key=lambda ad: ad.ctr or Decimal(0), reverse=True)
    else:
        ads_list = sorted(ads_list, key=lambda ad: ad.created_date or 0, reverse=True)
    page = max(0, min(page, max((len(ads_list) - 1) // 8, 0)))
    text = translate(language, "ads_empty" if not ads_list else "ads_heading", count=len(ads_list))
    for ad in ads_list[page * 8 : page * 8 + 8]:
        status = translate(language, f"status_{ad.status}")
        if status == f"status_{ad.status}":
            status = ad.status
        cpm = _display_money(ad.cpm, ad.currency, "cpm")
        remaining = _display_money(ad.remaining_budget, ad.currency)
        ctr = f"{100 * ad.ctr:.2f}%" if ad.ctr is not None else "—"
        text += f"\n\n{ad.title[:80]} · {status}\nCPM: {cpm} | {'باقی‌مانده' if language == 'fa' else 'Remaining'}: {remaining} | CTR: {ctr}"
    await _respond(
        update, context, text, reply_markup=ads_page(ads_list, page, language), edit=edit
    )


async def _show_ad(update: Update, context: ContextTypes.DEFAULT_TYPE, ad_id: int) -> None:
    language = _language(context)
    try:
        ad = await _ads(context).ad(ad_id)
    except AdsApiError as error:
        await _respond(update, context, _api_error_text(language, error.code), edit=True)
        return
    text = _ad_text(ad, language, _settings(context).tz)
    await _respond(
        update,
        context,
        text,
        reply_markup=ad_detail(ad, language, is_admin=_role(context) is UserRole.ADMIN),
        edit=True,
    )


def _display_money(value: Decimal | None, currency: str | None, kind: MoneyKind = "amount") -> str:
    if value is None or not currency:
        return "—"
    try:
        return format_money(value, currency, kind)
    except ValueError:
        return f"{value} {currency}"


def _transaction_lines(rows: list[dict[str, Any]], language: str, timezone: str) -> str:
    if not rows:
        return translate(language, "transactions_empty")
    lines: list[str] = []
    for row in rows:
        try:
            date = datetime.fromtimestamp(int(row["date"]), ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M")
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            date = "—"
        currency = row.get("currency")
        raw_amount = str(row.get("amount", ""))
        try:
            amount = Decimal(raw_amount)
            if not amount.is_finite() or amount.adjusted() > 24 or len(raw_amount) > 32 or not isinstance(currency, str) or currency not in {"EUR", "TON", "XTR"}:
                raise ValueError("Invalid amount")
            amount_text = format_money(amount, currency, "transfer")
        except (InvalidOperation, ValueError):
            amount_text = "—"
        peer = row.get("peer")
        peer_type = peer.get("type") if isinstance(peer, dict) else None
        if not isinstance(peer_type, str) or peer_type not in {"account", "views"}:
            peer_type = "other"
        label = translate(language, f"transaction_peer_{peer_type}")
        views = peer.get("views") if isinstance(peer, dict) else None
        if peer_type == "views" and isinstance(views, int) and not isinstance(views, bool) and 0 <= views < 10**18:
            label += f" ({views})"
        lines.append(f"{date} · {label} · {amount_text}")
    return "\n".join(lines)


def _target_summary(target: dict[str, Any] | None) -> str:
    if not target:
        return "—"
    parts = []
    for key, value in target.items():
        if isinstance(value, list):
            labels = []
            for item in value:
                if isinstance(item, dict):
                    label = next(
                        (
                            item[field]
                            for field in (
                                "name",
                                "title",
                                "username",
                                "language_code",
                                "country_code",
                                "channel_id",
                                "bot_id",
                                "location_id",
                                "topic_id",
                            )
                            if item.get(field) is not None
                        ),
                        None,
                    )
                    if label is not None:
                        labels.append(str(label))
                else:
                    labels.append(str(item))
            if labels:
                parts.append(f"{key}: {', '.join(labels)}")
        elif value not in (None, False, ""):
            parts.append(f"{key}: {value}")
    return "\n".join(parts) or "—"


def _ad_text(ad: Ad, language: str, timezone: str = "UTC") -> str:
    status = translate(language, f"status_{ad.status}")
    if status == f"status_{ad.status}":
        status = ad.status
    currency = ad.currency or "—"

    def money(value: Decimal | None, kind: MoneyKind = "amount") -> str:
        return _display_money(value, currency if currency != "—" else None, kind)

    ctr = f"{100 * ad.ctr:.2f}%" if ad.ctr is not None else "—"
    target = _target_summary(ad.target)
    schedule = (
        json.dumps(ad.schedule.model_dump(exclude_none=True), ensure_ascii=False)
        if ad.schedule is not None
        else "—"
    )
    decline = (
        ad.decline_reason.text or ad.decline_reason.description_html or "—"
        if ad.decline_reason is not None
        else "—"
    )
    website = ad.website_name or "—"
    button = ad.button or "—"

    def local_date(stamp: int | None) -> str:
        if stamp is None:
            return "—"
        try:
            return datetime.fromtimestamp(stamp, ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M %Z")
        except (ValueError, OSError, OverflowError):
            return str(stamp)

    start, end = local_date(ad.activate_date), local_date(ad.deactivate_date)
    media = (
        ", ".join(
            name
            for present, name in (
                (ad.photo, "photo"),
                (ad.video, "video"),
                (ad.website_photo, "website photo"),
            )
            if present
        )
        or "—"
    )
    if language == "fa":
        return (
            f"{ad.title}\nشناسه: {ad.ad_id}\nوضعیت: {status}\n\n"
            f"متن: {ad.text or '—'}\nلینک: {ad.promote_url or '—'}\nجایگاه: {ad.placement or '—'}\n"
            f"نام سایت/دکمه: {website} / {button}\nرسانه: {media}\nمخاطب:\n{target[:800]}\n"
            f"زمان‌بندی: {schedule[:500]}\nشروع/پایان: {start} / {end}\n"
            f"دلیل رد: {decline[:500]}\n\nCPM: {money(ad.cpm, 'cpm')}\nهزینه: {money(ad.spent_budget)}\n"
            f"باقی‌مانده: {money(ad.remaining_budget)}\nهزینهٔ روزانه: {money(ad.daily_spent_budget)}\nسقف روزانه: {money(ad.daily_budget_limit)}\n"
            f"بازدید: {ad.views if ad.views is not None else '—'} | کلیک: {ad.clicks if ad.clicks is not None else '—'} | "
            f"بازشدن: {ad.opens if ad.opens is not None else '—'} | اقدام: {ad.actions if ad.actions is not None else '—'} | CTR: {ctr}\n"
            f"تکرار نمایش: {ad.impression_frequency if ad.impression_frequency is not None else '—'}"
        )
    return (
        f"{ad.title}\nID: {ad.ad_id}\nStatus: {status}\n\nText: {ad.text or '—'}\n"
        f"URL: {ad.promote_url or '—'}\nPlacement: {ad.placement or '—'}\n"
        f"Website/button: {website} / {button}\nMedia: {media}\nTarget:\n{target[:800]}\n"
        f"Schedule: {schedule[:500]}\nStart/end: {start} / {end}\nDecline reason: {decline[:500]}\n\n"
        f"CPM: {money(ad.cpm, 'cpm')}\nSpent: {money(ad.spent_budget)}\nRemaining: {money(ad.remaining_budget)}\n"
        f"Daily spent: {money(ad.daily_spent_budget)}\nDaily cap: {money(ad.daily_budget_limit)}\nViews: {ad.views if ad.views is not None else '—'} | "
        f"Clicks: {ad.clicks if ad.clicks is not None else '—'} | Opens: {ad.opens if ad.opens is not None else '—'} | "
        f"Actions: {ad.actions if ad.actions is not None else '—'} | CTR: {ctr}\n"
        f"Impression frequency: {ad.impression_frequency if ad.impression_frequency is not None else '—'}"
    )


async def _begin_action(
    update: Update, context: ContextTypes.DEFAULT_TYPE, ad_id: int, kind: str
) -> None:
    user = update.effective_user
    if user is None:
        return
    language = _language(context)
    if _role(context) is not UserRole.ADMIN:
        await _respond(update, context, translate(language, "admin_required"), edit=True)
        return
    if _settings(context).read_only:
        await _respond(update, context, translate(language, "read_only"), edit=True)
        return
    if kind in {"increase_budget", "decrease_budget"}:
        try:
            account_id = await _actions(context).current_account_id()
        except AdsApiError as error:
            await _respond(update, context, _api_error_text(language, error.code), edit=True)
            return
        _user_data(context)["budget_ad_id"] = ad_id
        _user_data(context)["budget_account_id"] = account_id
        _user_data(context)["budget_kind"] = kind
        label = translate(language, "budget_amount_prompt")
        await _respond(update, context, label, edit=True)
        return
    try:
        ad = await _ads(context).ad(ad_id)
        action_id = await _actions(context).prepare(
            user_id=user.id, role=UserRole.ADMIN, kind=kind, ad=ad
        )
    except (AdsApiError, ActionRejected) as error:
        code = error.code if isinstance(error, AdsApiError) else str(error)
        await _respond(update, context, _api_error_text(language, code), edit=True)
        return
    _user_data(context)["confirm_action_id"] = action_id
    title = {"pause": "توقف", "resume": "ادامه", "submit_review": "ارسال برای بررسی"}.get(
        kind, kind
    )
    if language == "en":
        title = {"pause": "pause", "resume": "resume", "submit_review": "submit for review"}.get(
            kind, kind
        )
    await _respond(
        update,
        context,
        translate(language, "action_confirm", action=title, ad_id=ad_id),
        reply_markup=action_confirmation(action_id, language),
        edit=True,
    )


async def _receive_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if user is None:
        return False
    ad_id = _user_data(context).get("budget_ad_id")
    if ad_id is None:
        return False
    language = _language(context)
    raw = update.effective_message.text if update.effective_message else ""
    try:
        amount = parse_decimal_input(raw or "")
        await _actions(context).verify_draft_account(_user_data(context).get("budget_account_id"))
        ad = await _ads(context).ad(int(ad_id))
        action_kind = _user_data(context).get("budget_kind", "increase_budget")
        action_id = await _actions(context).prepare(
            user_id=user.id,
            role=_role(context) or UserRole.VIEWER,
            kind=str(action_kind),
            ad=ad,
            amount=amount,
        )
    except (ValueError, AdsApiError, ActionRejected) as error:
        code = error.code if isinstance(error, AdsApiError) else str(error)
        await _reply(
            update,
            context,
            "invalid_amount" if isinstance(error, ValueError) else "action_error",
            detail=code if isinstance(error, ValueError) else _translate_api_code(language, code),
        )
        return True
    _user_data(context).pop("budget_ad_id", None)
    _user_data(context).pop("budget_account_id", None)
    _user_data(context).pop("budget_kind", None)
    _user_data(context)["confirm_action_id"] = action_id
    amount_text = format_money(amount, ad.currency or "EUR", "transfer")
    await _respond(
        update,
        context,
        translate(
            language,
            "budget_confirm",
            ad_id=ad.ad_id,
            amount=amount_text,
            action=translate(
                language, "increase" if action_kind == "increase_budget" else "decrease"
            ),
        ),
        reply_markup=action_confirmation(action_id, language),
    )
    return True


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    data = query.data or ""
    language = _language(context)
    if data.startswith("wiz:"):
        await wizard_callback(update, context, data)
        return
    if data in {"language:fa", "language:en"}:
        target = data.split(":", 1)[1]
        user = update.effective_user
        if user is None:
            return
        await set_user_language(_settings(context).database_path, user.id, target)
        _user_data(context)["language"] = target
        name = translate(target, f"language_name_{target}")
        alerts = await get_user_alerts(_settings(context).database_path, user.id)
        await query.edit_message_text(
            translate(target, "language_saved", language=name),
            reply_markup=settings_menu(target, alerts_on=alerts),
        )
        await sync_command_menu(
            context.application, target, chat_id=user.id, is_admin=_role(context) is UserRole.ADMIN
        )
        return
    if data == "start" or data == "dashboard":
        await dashboard(update, context)
        return
    if data == "ads":
        await ads(update, context)
        return
    if data == "stats":
        _user_data(context)["stats_period"] = "7d"
        await stats(update, context)
        return
    if data.startswith("stats:r:"):
        period = data.rsplit(":", 1)[1]
        if period in {"24h", "7d", "30d"}:
            _user_data(context)["stats_period"] = period
            await stats(update, context)
        return
    if data == "stats:csv":
        await _send_stats_csv(update, context)
        return
    if data == "settings":
        user = update.effective_user
        alerts = (
            await get_user_alerts(_settings(context).database_path, user.id)
            if user is not None
            else True
        )
        await query.edit_message_text(
            _settings_text(language, _settings(context), _role(context), alerts),
            reply_markup=settings_menu(language, alerts_on=alerts),
        )
        return
    if data in {"alerts:on", "alerts:off"}:
        user = update.effective_user
        if user is None:
            return
        alerts = data == "alerts:on"
        await set_user_alerts(_settings(context).database_path, user.id, alerts)
        await query.edit_message_text(
            _settings_text(language, _settings(context), _role(context), alerts),
            reply_markup=settings_menu(language, alerts_on=alerts),
        )
        return
    if data.startswith("ls:"):
        _, mode, raw_page = (data.split(":", 2) + ["0"])[:3]
        try:
            all_ads = await _ads(context).list_ads(refresh=mode == "r")
            await _render_ads(update, context, all_ads, int(raw_page), edit=True)
        except (AdsApiError, ValueError) as error:
            code = error.code if isinstance(error, AdsApiError) else "PAGE_INVALID"
            await _respond(update, context, _api_error_text(language, code), edit=True)
        return
    if data.startswith("lf:") or data.startswith("lo:"):
        parts = data.split(":", 2)
        try:
            if len(parts) != 3:
                raise ValueError("unsupported list option")
            if parts[0] == "lf" and parts[1] in {"all", "active", "stopped", "review", "declined"}:
                _user_data(context)["ads_filter"] = parts[1]
            elif parts[0] == "lo" and parts[1] in {"recent", "spent", "ctr"}:
                _user_data(context)["ads_sort"] = parts[1]
            else:
                raise ValueError("unsupported list option")
            all_ads = await _ads(context).list_ads()
            await _render_ads(update, context, all_ads, int(parts[2]), edit=True)
        except (AdsApiError, ValueError) as error:
            code = error.code if isinstance(error, AdsApiError) else "LIST_FILTER_INVALID"
            await _respond(update, context, _api_error_text(language, code), edit=True)
        return
    if data.startswith("ad:v:"):
        try:
            await _show_ad(update, context, int(data.split(":")[2]))
        except ValueError:
            await _respond(update, context, _api_error_text(language, "AD_ID_INVALID"), edit=True)
        return
    if data.startswith("ad:copy:"):
        try:
            await _copy_ad(update, context, int(data.split(":")[2]))
        except ValueError:
            await _respond(update, context, _api_error_text(language, "AD_ID_INVALID"), edit=True)
        return
    if data.startswith("ad:edit:"):
        try:
            ad_id = int(data.split(":")[2])
            if _role(context) is not UserRole.ADMIN:
                await _respond(update, context, translate(language, "admin_required"), edit=True)
                return
            user = update.effective_user
            if user is not None:
                draft = await get_draft(_settings(context).database_path, user.id)
                if (
                    draft is not None
                    and draft[0] == "edit_input"
                    and draft[1].get("ad_id") == ad_id
                ):
                    await delete_draft(_settings(context).database_path, user.id)
            ad = await _ads(context).ad(ad_id)
            await _respond(
                update,
                context,
                translate(language, "edit_choose_field", title=ad.title),
                reply_markup=edit_fields(ad_id, language),
                edit=True,
            )
        except (AdsApiError, ValueError) as error:
            code = error.code if isinstance(error, AdsApiError) else "AD_ID_INVALID"
            await _respond(update, context, _api_error_text(language, code), edit=True)
        return
    if data.startswith("ad:e:"):
        parts = data.split(":", 3)
        if len(parts) == 4:
            try:
                await _begin_edit(update, context, int(parts[2]), parts[3])
            except ValueError:
                await _respond(
                    update, context, _api_error_text(language, "AD_ID_INVALID"), edit=True
                )
        return
    if data.startswith("edit:cpm:"):
        parts = data.split(":")
        user = update.effective_user
        if (
            user is None
            or _role(context) is not UserRole.ADMIN
            or len(parts) != 4
            or parts[3] not in {"up", "down"}
            or not parts[2].isdecimal()
        ):
            return
        stored = await get_draft(_settings(context).database_path, user.id)
        if (
            stored is None
            or stored[0] != "edit_input"
            or stored[1].get("field") != "cpm"
            or stored[1].get("ad_id") != int(parts[2])
        ):
            await _respond(update, context, translate(language, "wizard_expired"), edit=True)
            return
        try:
            amount = adjust_cpm(
                parse_decimal_input(str(stored[1]["before"])),
                str(stored[1]["currency"]),
                increase=parts[3] == "up",
            )
        except ValueError as error:
            await _respond(
                update,
                context,
                translate(language, "wizard_invalid", detail=str(error)),
                reply_markup=edit_input_controls(int(parts[2]), language, cpm_shortcuts=True),
                edit=True,
            )
            return
        await _prepare_edit_preview(update, context, stored[1], "cpm", amount, edit=True)
        return
    if data == "edit:cancel":
        user = update.effective_user
        if user is not None:
            await delete_draft(_settings(context).database_path, user.id)
        await _respond(update, context, translate(language, "cancel"), edit=True)
        return
    if data.startswith("ad:x:"):
        parts = data.split(":")
        if len(parts) == 4:
            try:
                await _begin_action(update, context, int(parts[2]), parts[3])
            except ValueError:
                await _respond(
                    update, context, _api_error_text(language, "AD_ID_INVALID"), edit=True
                )
        return
    if data.startswith("ad:d:"):
        try:
            await _begin_delete(update, context, int(data.split(":")[2]))
        except ValueError:
            await _respond(update, context, _api_error_text(language, "AD_ID_INVALID"), edit=True)
        return
    if data.startswith("ad:s:") or data.startswith("ad:csv:"):
        parts = data.split(":")
        if len(parts) not in {3, 4}:
            return
        period = parts[3] if len(parts) == 4 else "7d"
        if period not in PERIODS:
            return
        try:
            ad_id = int(parts[2])
            if ad_id <= 0:
                raise ValueError("Invalid ad id")
            if parts[1] == "csv":
                await _send_stats_csv(update, context, ad_id=ad_id, period=period)
            else:
                await _show_stats(update, context, period, ad_id)
        except ValueError:
            await _respond(update, context, _api_error_text(language, "AD_ID_INVALID"), edit=True)
        return
    if data.startswith("ad:tx:"):
        parts = data.split(":")
        if len(parts) == 4:
            try:
                ad_id = int(parts[2])
                page = int(parts[3])
                if ad_id <= 0 or page < 0:
                    raise ValueError("Invalid transaction page")
                histories = _user_data(context).setdefault("transaction_cursors", {})
                if page == 0:
                    histories[str(ad_id)] = [0]
                cursors = histories.get(str(ad_id), [])
                if page >= len(cursors):
                    raise ValueError("Expired transaction page")
                rows, next_offset = await _ads(context).ad_transactions(
                    ad_id, offset=cursors[page], limit=20
                )
                if next_offset is not None:
                    if next_offset in [str(cursor) for cursor in cursors[: page + 1]]:
                        raise AdsApiError("PAGINATION_LOOP")
                    histories[str(ad_id)] = cursors[: page + 1] + [next_offset]
                text = translate(
                    language,
                    "ad_transactions_raw",
                    data=_transaction_lines(rows, language, _settings(context).tz),
                    timezone=_settings(context).tz,
                )
                controls: list[InlineKeyboardButton] = []
                if page > 0:
                    controls.append(
                        InlineKeyboardButton(
                            "‹", callback_data=f"ad:tx:{ad_id}:{page - 1}"
                        )
                    )
                if next_offset is not None:
                    controls.append(
                        InlineKeyboardButton("›", callback_data=f"ad:tx:{ad_id}:{page + 1}")
                    )
                navigation = [controls] if controls else []
                navigation.append(
                    [
                        InlineKeyboardButton(
                            translate(language, "back"), callback_data=f"ad:v:{ad_id}"
                        )
                    ]
                )
                await _respond(
                    update,
                    context,
                    text,
                    reply_markup=InlineKeyboardMarkup(navigation),
                    edit=True,
                )
            except (AdsApiError, ValueError) as error:
                code = error.code if isinstance(error, AdsApiError) else "AD_ID_INVALID"
                await _respond(update, context, _api_error_text(language, code), edit=True)
        return
    if data.startswith("job:r:"):
        job_id = data.split(":", 2)[2]
        user = update.effective_user
        if user is None or _role(context) is not UserRole.ADMIN:
            await _respond(update, context, translate(language, "admin_required"), edit=True)
            return
        try:
            queued = await _actions(context).retry_deletion_job(
                job_id, user_id=user.id, role=UserRole.ADMIN
            )
            await _respond(
                update,
                context,
                translate(language, "job_retry_queued" if queued else "job_not_cancelled"),
                edit=True,
            )
        except (AdsApiError, ActionRejected) as error:
            code = error.code if isinstance(error, AdsApiError) else str(error)
            await _respond(update, context, _api_error_text(language, code), edit=True)
        return
    if data.startswith("job:c:"):
        job_id = data.split(":", 2)[2]
        user = update.effective_user
        if user is None or _role(context) is not UserRole.ADMIN:
            await _respond(update, context, translate(language, "admin_required"), edit=True)
            return
        try:
            cancelled = await _actions(context).cancel_deletion_job(job_id, user_id=user.id)
            await _respond(
                update,
                context,
                translate(language, "job_cancelled" if cancelled else "job_not_cancelled"),
                edit=True,
            )
        except AdsApiError as error:
            await _respond(update, context, _api_error_text(language, error.code), edit=True)
        return
    if data.startswith("ok:"):
        action_id = data[3:]
        user = update.effective_user
        if user is None:
            return
        try:
            draft = await get_draft(_settings(context).database_path, user.id)
            is_create = (
                draft is not None
                and draft[0] == "preview"
                and draft[1].get("action_id") == action_id
            )
            is_edit = (
                draft is not None
                and draft[0] == "edit_preview"
                and draft[1].get("action_id") == action_id
            )
            result = await _actions(context).execute(
                action_id, user_id=user.id, role=_role(context) or UserRole.VIEWER
            )
            _ads(context).invalidate()
            if (is_create or is_edit) and result == "done":
                success_key = "create_done" if is_create else "edit_done"
                markup = None
                message = translate(language, success_key)
                if is_create:
                    created_id = await _actions(context).created_ad_id(action_id, user_id=user.id)
                    if created_id is not None:
                        try:
                            created = await _ads(context).ad(created_id)
                            ready = created.status == "ready_for_review"
                        except AdsApiError:
                            ready = False
                        source = draft[1].get("source_ad_id") if draft is not None else None
                        markup = created_ad_actions(
                            created_id,
                            language,
                            ready_for_review=ready,
                            source_ad_id=source if isinstance(source, int) else None,
                        )
                        message += f"\nID: {created_id}"
                await _respond(update, context, message, reply_markup=markup, edit=True)
            else:
                result_kind, _, result_code = result.partition(":")
                detail = _translate_api_code(language, result_code) if result_code else result
                await _respond(
                    update,
                    context,
                    translate(language, f"action_result_{result_kind}", detail=detail),
                    edit=True,
                )
        except (AdsApiError, ActionRejected) as error:
            code = error.code if isinstance(error, AdsApiError) else str(error)
            await _respond(update, context, _api_error_text(language, code), edit=True)
        _user_data(context).pop("confirm_action_id", None)
        return
    if data.startswith("no:"):
        action_id = data[3:]
        user = update.effective_user
        cancelled = False
        if user is not None:
            cancelled = await _actions(context).cancel(action_id, user_id=user.id)
            draft = await get_draft(_settings(context).database_path, user.id)
            if cancelled and draft is not None and draft[1].get("action_id") == action_id:
                await delete_draft(_settings(context).database_path, user.id)
        _user_data(context).pop("confirm_action_id", None)
        await _respond(
            update,
            context,
            translate(language, "action_cancelled" if cancelled else "action_already_handled"),
            edit=True,
        )


async def wizard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return
    config = _settings(context)
    stored = await get_draft(config.database_path, user.id)
    if stored is None:
        await _respond(update, context, translate(_language(context), "wizard_expired"), edit=True)
        return
    step, values = stored
    language = _language(context)
    action_id = str(values.get("action_id", ""))
    if data.startswith("wiz:aud:") and step == "target_json":
        await _audience_callback(update, context, data, values)
        return
    if data.startswith("wiz:week:") and step == "schedule":
        await _weekly_schedule_callback(update, context, data, values)
        return
    if data.startswith("wiz:site:") and step == "website_info":
        info = values.get("website_info")
        if not isinstance(info, dict):
            info = {}
            values["website_info"] = info
        action = data.removeprefix("wiz:site:")
        host = (urlsplit(str(values.get("promote_url", ""))).hostname or "").lower()
        external = host not in {"t.me", "telegram.me", "www.t.me"}
        if action.startswith("b:"):
            button = action[2:]
            if not external:
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_website_upload"),
                    reply_markup=website_menu(language, None),
                    edit=True,
                )
                return
            if button == "default":
                info.pop("button", None)
            elif button in BUTTON_TYPES:
                info["button"] = button
            else:
                return
            await save_draft(config.database_path, user.id, step, values)
            await _wizard_prompt(update, context, step, edit=True, data=values)
            return
        if action == "done":
            if external and not info.get("website_name"):
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_website_required"),
                    reply_markup=website_menu(language, info.get("button")),
                    edit=True,
                )
                return
            if not external:
                values.pop("website_info", None)
            await _advance_wizard(update, context, values, "media", edit=True)
            return
    if data.startswith("wiz:adv:") and step == "advanced":
        advanced = values.get("advanced")
        if not isinstance(advanced, dict):
            advanced = {}
            values["advanced"] = advanced
        action = data.removeprefix("wiz:adv:")
        if action == "done":
            values.pop("advanced_input", None)
            await _advance_wizard(update, context, values, "preview", edit=True)
            return
        if action == "info":
            values["advanced_input"] = True
        elif action == "clear":
            advanced.pop("additional_info", None)
            values.pop("advanced_input", None)
        elif action == "pic":
            advanced["show_userpic"] = not bool(advanced.get("show_userpic", False))
            values.pop("advanced_input", None)
        elif action.startswith("f:") and action[2:] in {"1", "2", "3", "4"}:
            advanced["impression_frequency"] = int(action[2:])
            values.pop("advanced_input", None)
        else:
            return
        await save_draft(config.database_path, user.id, step, values)
        await _wizard_prompt(update, context, step, edit=True, data=values)
        return
    if data == "wiz:cancel":
        if action_id:
            cancelled = await _actions(context).cancel(action_id, user_id=user.id)
            if not cancelled:
                state = await _actions(context).status(action_id, user_id=user.id)
                if state in {"unknown", "executing"} or state is None:
                    await _respond(
                        update,
                        context,
                        translate(language, "action_reconcile_unknown", action_id=action_id),
                        edit=True,
                    )
                    return
        await delete_draft(config.database_path, user.id)
        _user_data(context).pop("budget_ad_id", None)
        await _respond(update, context, translate(language, "cancel"), edit=True)
        return
    if data == "wiz:back":
        values.pop("audience_input", None)
        values.pop("audience_catalog", None)
        values.pop("schedule_editor", None)
        values.pop("advanced_input", None)
        if step == "preview" and action_id:
            cancelled = await _actions(context).cancel(action_id, user_id=user.id)
            if not cancelled:
                state = await _actions(context).status(action_id, user_id=user.id)
                if state in {"unknown", "executing"} or state is None:
                    await _respond(
                        update,
                        context,
                        translate(language, "action_reconcile_unknown", action_id=action_id),
                        edit=True,
                    )
                    return
            values.pop("action_id", None)
        try:
            previous_step = _WIZARD_ORDER[max(0, _WIZARD_ORDER.index(step) - 1)]
        except ValueError:
            previous_step = "title"
        await save_draft(config.database_path, user.id, previous_step, values)
        await _wizard_prompt(update, context, previous_step, edit=True, data=values)
        return
    if data == "wiz:skip":
        if step not in {
            "website_info",
            "media",
            "initial_budget",
            "daily_budget_limit",
            "schedule",
            "advanced",
        }:
            await _respond(update, context, translate(language, "wizard_cannot_skip"), edit=True)
            return
        if step == "initial_budget":
            values["initial_budget"] = "0"
        elif step == "daily_budget_limit":
            values["daily_budget_limit"] = "0"
        elif step == "website_info":
            host = urlsplit(str(values.get("promote_url", ""))).hostname or ""
            if host.lower() not in {"t.me", "telegram.me", "www.t.me"}:
                await _respond(
                    update, context, translate(language, "wizard_website_required"), edit=True
                )
                return
            values.pop("website_info", None)
        elif step == "schedule":
            previous = values.get("schedule_params")
            if isinstance(previous, dict):
                previous.pop("schedule", None)
            values.pop("schedule_editor", None)
        if step == "media":
            values.pop("media_upload_type", None)
        next_step = {
            "website_info": "media",
            "media": "cpm",
            "initial_budget": "daily_budget_limit",
            "daily_budget_limit": "schedule",
            "schedule": "advanced",
            "advanced": "preview",
        }[step]
        await _advance_wizard(update, context, values, next_step, edit=True)
        return
    if data.startswith("wiz:media:") and step == "media":
        selection = data.rsplit(":", 1)[1]
        if selection == "done":
            values.pop("media_upload_type", None)
            await _advance_wizard(update, context, values, "cpm", edit=True)
            return
        if selection == "clear":
            values.pop("media_params", None)
            values.pop("media_upload_type", None)
            website_info = values.get("website_info")
            if isinstance(website_info, dict):
                website_info.pop("website_photo_id", None)
            await save_draft(config.database_path, user.id, "media", values)
            await _respond(
                update,
                context,
                translate(language, "wizard_media_cleared"),
                reply_markup=wizard_choices("media", language),
                edit=True,
            )
            return
        if selection not in {"photo", "video", "website_photo"}:
            await _respond(update, context, translate(language, "wizard_expired"), edit=True)
            return
        kind = cast(MediaKind, selection)
        if kind in {"photo", "video"}:
            if values.get("target_type") not in {"channels", "users"}:
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_media_type_not_allowed"),
                    reply_markup=wizard_choices("media", language),
                    edit=True,
                )
                return
            existing_media = values.get("media_params", {})
            other_key = "video_id" if kind == "photo" else "photo_id"
            if isinstance(existing_media, dict) and existing_media.get(other_key):
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_media_conflict"),
                    reply_markup=wizard_choices("media", language),
                    edit=True,
                )
                return
        else:
            host = (urlsplit(str(values.get("promote_url", ""))).hostname or "").lower()
            if host in {"t.me", "telegram.me", "www.t.me"}:
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_website_upload"),
                    reply_markup=wizard_choices("media", language),
                    edit=True,
                )
                return
        values["media_upload_type"] = kind
        await save_draft(config.database_path, user.id, "media", values)
        await _respond(
            update,
            context,
            translate(language, "wizard_media_selected", kind=translate(language, f"media_{kind}")),
            reply_markup=wizard_choices("media", language),
            edit=True,
        )
        return
    if data.startswith("wiz:target:") and step == "target_type":
        target_type = data.rsplit(":", 1)[1]
        if target_type not in {"channels", "users", "bots", "search"}:
            await _respond(update, context, translate(language, "wizard_expired"), edit=True)
            return
        values["target_type"] = target_type
        if target_type not in {"channels", "users"}:
            values.pop("media_params", None)
        await _advance_wizard(update, context, values, "placement", edit=True)
        return
    if data.startswith("wiz:place:") and step == "placement":
        placement = data.rsplit(":", 1)[1]
        if placement not in {
            "channel_post",
            "news_feed",
            "bot_banner",
            "search_result",
            "video_banner",
        }:
            await _respond(update, context, translate(language, "wizard_expired"), edit=True)
            return
        values["placement"] = placement
        await _advance_wizard(update, context, values, "target_json", edit=True)
        return
    if data.startswith("wiz:schedule:") and step == "schedule":
        choice = data.rsplit(":", 1)[1]
        if choice == "custom":
            try:
                offset = datetime.now(ZoneInfo(config.tz)).utcoffset()
                if offset is None:
                    raise ValueError("Timezone offset unavailable")
                previous = values.get("schedule_params", {})
                previous_schedule = previous.get("schedule") if isinstance(previous, dict) else None
                schedule = (
                    Schedule.model_validate(previous_schedule)
                    if isinstance(previous_schedule, dict)
                    else Schedule.every_day(range(24), timezone=int(offset.total_seconds()))
                )
            except (KeyError, ValueError, ValidationError) as error:
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_schedule_error", detail=str(error)),
                    reply_markup=wizard_choices("schedule", language),
                    edit=True,
                )
                return
            values["schedule_editor"] = {
                "masks": schedule.week_hours_mask,
                "day": 0,
                "viewer_timezone": schedule.use_viewer_timezone,
                "timezone": schedule.timezone
                if schedule.timezone is not None
                else int(offset.total_seconds()),
            }
            await save_draft(config.database_path, user.id, "schedule", values)
            await _show_weekly_schedule(update, context, values, edit=True)
            return
        values.pop("schedule_editor", None)
        if choice == "always":
            previous = values.get("schedule_params", {})
            if isinstance(previous, dict):
                previous.pop("schedule", None)
        elif choice in {"day", "evening"}:
            start, end = (9, 18) if choice == "day" else (18, 24)
            try:
                tz = ZoneInfo(config.tz)
                offset = datetime.now(tz).utcoffset()
                if offset is None:
                    raise ValueError("Timezone offset unavailable")
                schedule = Schedule.every_day(
                    range(start, end), timezone=int(offset.total_seconds())
                )
                previous = values.get("schedule_params", {})
                if not isinstance(previous, dict):
                    previous = {}
                previous["schedule"] = schedule.to_wire()
                values["schedule_params"] = previous
            except (KeyError, ValueError) as error:
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_schedule_error", detail=str(error)),
                    edit=True,
                )
                return
        else:
            await _respond(update, context, translate(language, "wizard_expired"), edit=True)
            return
        await _advance_wizard(update, context, values, "advanced", edit=True)
        return
    await _respond(update, context, translate(language, "wizard_expired"), edit=True)


async def _show_weekly_schedule(
    update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict[str, Any], *, edit: bool
) -> None:
    editor = data["schedule_editor"]
    masks, day = editor["masks"], int(editor["day"])
    language = _language(context)
    text = (
        "روز و ساعت‌های نمایش را انتخاب کنید. اگر همهٔ ساعت‌ها در همهٔ روزها خاموش باشند، تبلیغ همیشه نمایش داده می‌شود."
        if language == "fa"
        else "Choose days and hours. If every hour is off, the ad is shown at any time."
    )
    await _respond(
        update,
        context,
        text,
        reply_markup=weekly_schedule_menu(
            masks,
            day,
            language,
            viewer_timezone=bool(editor.get("viewer_timezone")),
            allow_viewer=data.get("target_type") == "users",
        ),
        edit=edit,
    )


async def _weekly_schedule_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE, callback: str, data: dict[str, Any]
) -> None:
    user = update.effective_user
    editor = data.get("schedule_editor")
    if user is None or not isinstance(editor, dict):
        return
    masks = editor.get("masks")
    day = editor.get("day")
    if (
        not isinstance(masks, list)
        or len(masks) != 7
        or not isinstance(day, int)
        or not 0 <= day < 7
        or any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 2**24 for v in masks)
    ):
        return
    action = callback.removeprefix("wiz:week:")
    if action == "back":
        data.pop("schedule_editor", None)
        await save_draft(_settings(context).database_path, user.id, "schedule", data)
        await _wizard_prompt(update, context, "schedule", edit=True, data=data)
        return
    if action == "done":
        try:
            viewer = bool(editor.get("viewer_timezone")) and data.get("target_type") == "users"
            schedule = Schedule(
                week_hours_mask=masks,
                timezone=None if viewer else editor["timezone"],
                use_viewer_timezone=viewer,
            )
        except (ValueError, KeyError) as error:
            await _respond(
                update,
                context,
                translate(_language(context), "wizard_schedule_error", detail=str(error)),
                edit=True,
            )
            return
        previous = data.get("schedule_params", {})
        if not isinstance(previous, dict):
            previous = {}
        previous["schedule"] = schedule.to_wire()
        data["schedule_params"] = previous
        data.pop("schedule_editor", None)
        await _advance_wizard(update, context, data, "advanced", edit=True)
        return
    if action.startswith("d:") and action[2:].isdigit() and 0 <= int(action[2:]) < 7:
        editor["day"] = int(action[2:])
    elif action.startswith("h:") and action[2:].isdigit() and 0 <= int(action[2:]) < 24:
        masks[day] ^= 1 << int(action[2:])
    elif action == "all":
        masks[day] = (1 << 24) - 1
    elif action == "clear":
        masks[day] = 0
    elif action == "copy":
        editor["masks"] = [masks[day]] * 7
    elif action == "tz" and data.get("target_type") == "users":
        editor["viewer_timezone"] = not bool(editor.get("viewer_timezone"))
    else:
        return
    await save_draft(_settings(context).database_path, user.id, "schedule", data)
    await _show_weekly_schedule(update, context, data, edit=True)


async def _receive_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or message.text is None:
        return False
    stored = await get_draft(_settings(context).database_path, user.id)
    if stored is None:
        return False
    step, data = stored
    if step == "target_json" and isinstance(data.get("audience_input"), str):
        code = str(data["audience_input"])
        if code not in fields_for(str(data.get("target_type", ""))):
            data.pop("audience_input", None)
            await save_draft(_settings(context).database_path, user.id, step, data)
            await _wizard_prompt(update, context, step, data=data)
            return True
        if code == "loc":
            target = _audience_work(data)
            countries = target.get("country_codes", [])
            if not isinstance(countries, list) or len(countries) != 1:
                await _respond(
                    update,
                    context,
                    "یک کشور انتخاب کنید."
                    if _language(context) == "fa"
                    else "Select exactly one country.",
                )
                return True
            try:
                items = await _ads(context).target_locations(
                    str(countries[0]), message.text.strip()
                )
            except AdsApiError as error:
                await _respond(
                    update,
                    context,
                    translate(_language(context), "wizard_invalid", detail=error.code),
                )
                return True
            data.pop("audience_input", None)
            data["audience_catalog"] = {"code": code, "items": items, "page": 0}
            await save_draft(_settings(context).database_path, user.id, step, data)
            await _show_audience_catalog(update, context, data, edit=False)
            return True
        try:
            parsed = parse_field_value(code, message.text.strip())
        except ValueError as error:
            await _respond(
                update, context, translate(_language(context), "wizard_invalid", detail=str(error))
            )
            return True
        target = _audience_work(data)
        target[FIELDS[code][0]] = parsed
        data.pop("audience_input", None)
        await save_draft(_settings(context).database_path, user.id, step, data)
        await _wizard_prompt(update, context, step, data=data)
        return True
    if step in {"target_type", "placement", "preview"}:
        await _wizard_prompt(update, context, step, data=data)
        return True
    if step == "media":
        await _wizard_prompt(update, context, step, data=data)
        return True
    raw = message.text.strip()
    language = _language(context)
    if (
        step == "website_info"
        and not raw.startswith("{")
        and raw not in {"-", "skip", "رد", "رد کردن"}
    ):
        if not 1 <= len(raw) <= 40:
            await _respond(
                update,
                context,
                translate(language, "wizard_invalid", detail="Website name: 1–40 characters"),
            )
            return True
        info = data.get("website_info")
        if not isinstance(info, dict):
            info = {}
            data["website_info"] = info
        info["website_name"] = raw
        await save_draft(_settings(context).database_path, user.id, step, data)
        await _wizard_prompt(update, context, step, data=data)
        return True
    if step == "advanced" and data.get("advanced_input"):
        if len(raw) > 64:
            await _respond(
                update,
                context,
                translate(
                    language, "wizard_invalid", detail="Additional info: up to 64 characters"
                ),
            )
            return True
        advanced = data.get("advanced")
        if not isinstance(advanced, dict):
            advanced = {}
            data["advanced"] = advanced
        advanced["additional_info"] = "" if raw == "-" else raw
        data.pop("advanced_input", None)
        await save_draft(_settings(context).database_path, user.id, step, data)
        await _wizard_prompt(update, context, step, data=data)
        return True
    try:
        next_step = await _apply_wizard_value(step, raw, data, context)
    except TargetResolutionError as error:
        await _show_resolution_errors(
            update,
            context,
            error,
            reply_markup=audience_menu(_audience_work(data), language),
            edit=False,
        )
        return True
    except (ValueError, ValidationError, json.JSONDecodeError, AdsApiError) as error:
        detail = error.code if isinstance(error, AdsApiError) else str(error)
        await _respond(update, context, translate(language, "wizard_invalid", detail=detail))
        await _wizard_prompt(update, context, step, data=data)
        return True
    await _advance_wizard(update, context, data, next_step)
    return True


def _audience_work(data: dict[str, Any]) -> dict[str, Any]:
    target_type = str(data.get("target_type", ""))
    target = data.get("audience_work")
    if not isinstance(target, dict) or target.get("type") != target_type:
        existing = data.get("target")
        target = (
            dict(existing)
            if isinstance(existing, dict) and existing.get("type") == target_type
            else {"type": target_type}
        )
        data["audience_work"] = target
    return target


async def _audience_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE, callback: str, data: dict[str, Any]
) -> None:
    user = update.effective_user
    if user is None:
        return
    language = _language(context)
    target = _audience_work(data)
    database = _settings(context).database_path
    action = callback.removeprefix("wiz:aud:")
    if action == "menu":
        data.pop("audience_input", None)
        data.pop("audience_catalog", None)
        await save_draft(database, user.id, "target_json", data)
        await _wizard_prompt(update, context, "target_json", edit=True, data=data)
        return
    if action == "done":
        try:
            validated = cast(AdTarget, TypeAdapter(cast(Any, AdTarget)).validate_python(target))
            normalized = validated.model_dump(mode="json")
            await _resolve_target_usernames(normalized, context)
        except TargetResolutionError as error:
            await _show_resolution_errors(
                update, context, error, reply_markup=audience_menu(target, language), edit=True
            )
            return
        except (ValueError, ValidationError, AdsApiError) as error:
            detail = error.code if isinstance(error, AdsApiError) else str(error)
            await _respond(
                update,
                context,
                translate(language, "wizard_invalid", detail=detail),
                reply_markup=audience_menu(target, language),
                edit=True,
            )
            return
        data["target"] = normalized
        data.pop("audience_input", None)
        data.pop("audience_catalog", None)
        await _advance_wizard(
            update,
            context,
            data,
            "promote_url" if validated.type == "search" else "text",
            edit=True,
        )
        return
    if action.startswith("f:"):
        code = action[2:]
        if code not in fields_for(str(target.get("type", ""))):
            return
        field, fa, en, kind = FIELDS[code]
        if kind == "bool":
            data.pop("audience_input", None)
            data.pop("audience_catalog", None)
            target[field] = not bool(target.get(field, False))
            await save_draft(database, user.id, "target_json", data)
            await _wizard_prompt(update, context, "target_json", edit=True, data=data)
            return
        if kind == "catalog":
            try:
                items = await _ads(context).target_catalog(CATALOGS[code][0])
            except AdsApiError as error:
                await _respond(
                    update,
                    context,
                    translate(language, "wizard_invalid", detail=error.code),
                    reply_markup=audience_menu(target, language),
                    edit=True,
                )
                return
            data["audience_catalog"] = {"code": code, "items": items, "page": 0}
            data.pop("audience_input", None)
            await save_draft(database, user.id, "target_json", data)
            await _show_audience_catalog(update, context, data)
            return
        if kind == "location":
            countries = target.get("country_codes", [])
            if not isinstance(countries, list) or len(countries) != 1:
                await _respond(
                    update,
                    context,
                    "ابتدا دقیقاً یک کشور انتخاب کنید."
                    if language == "fa"
                    else "First select exactly one country.",
                    reply_markup=audience_menu(target, language),
                    edit=True,
                )
                return
            data["audience_input"] = code
            data.pop("audience_catalog", None)
            await save_draft(database, user.id, "target_json", data)
            await _respond(
                update,
                context,
                "نام شهر یا منطقه را برای جست‌وجو بفرستید."
                if language == "fa"
                else "Send a city or region to search.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "بازگشت" if language == "fa" else "Back",
                                callback_data="wiz:aud:menu",
                            )
                        ]
                    ]
                ),
                edit=True,
            )
            return
        data["audience_input"] = code
        data.pop("audience_catalog", None)
        await save_draft(database, user.id, "target_json", data)
        hint = (
            "مقادیر را با ویرگول یا خط جدا کنید؛ برای پاک‌کردن - بفرستید."
            if language == "fa"
            else "Send comma- or newline-separated values; send - to clear."
        )
        if kind == "peers":
            hint += " @username"
        if kind == "device":
            hint += " ios / android / mobile / desktop"
        await _respond(
            update,
            context,
            f"{fa if language == 'fa' else en}\n{hint}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "بازگشت" if language == "fa" else "Back", callback_data="wiz:aud:menu"
                        )
                    ]
                ]
            ),
            edit=True,
        )
        return
    catalog = data.get("audience_catalog")
    if not isinstance(catalog, dict) or catalog.get("code") not in fields_for(
        str(target.get("type", ""))
    ):
        return
    code = str(catalog["code"])
    catalog_items = catalog.get("items")
    if code not in CATALOGS or not isinstance(catalog_items, list):
        return
    if action.startswith("p:") and action[2:].isdigit():
        page = int(action[2:])
        if page > max(0, (len(catalog_items) - 1) // 8):
            return
        catalog["page"] = page
    elif action.startswith("i:") and action[2:].isdigit():
        index = int(action[2:])
        page = int(catalog.get("page", 0))
        if index < page * 8 or index >= min(len(catalog_items), (page + 1) * 8):
            return
        field = FIELDS[code][0]
        selected = target.setdefault(field, [])
        if not isinstance(selected, list) or not isinstance(catalog_items[index], dict):
            return
        identifier = catalog_items[index]["id"]
        if identifier in selected:
            selected.remove(identifier)
        else:
            selected.append(identifier)
        if code == "country":
            target.pop("location_ids", None)
    else:
        return
    await save_draft(database, user.id, "target_json", data)
    await _show_audience_catalog(update, context, data)


async def _show_resolution_errors(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error: TargetResolutionError,
    *,
    reply_markup: InlineKeyboardMarkup,
    edit: bool,
) -> None:
    language = _language(context)
    lines = [f"{name[:60]}: {code}" for name, code in error.failures]
    chunks: list[str] = []
    current = ""
    for line in lines:
        if current and len(current) + len(line) + 1 > 3000:
            chunks.append(current)
            current = ""
        current += ("\n" if current else "") + line
    if current:
        chunks.append(current)
    if not chunks:
        chunks = ["TARGET_RESOLVE_FAILED"]
    await _respond(
        update,
        context,
        translate(language, "wizard_invalid", detail=chunks[0]),
        reply_markup=reply_markup,
        edit=edit,
    )
    message = update.effective_message
    if message is not None:
        for chunk in chunks[1:]:
            await message.reply_text(chunk)


async def _show_audience_catalog(
    update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict[str, Any], *, edit: bool = True
) -> None:
    catalog = data["audience_catalog"]
    code = catalog["code"]
    target = _audience_work(data)
    selected = target.get(FIELDS[code][0], [])
    language = _language(context)
    label = FIELDS[code][1 if language == "fa" else 2]
    await _respond(
        update,
        context,
        label,
        reply_markup=catalog_menu(
            catalog["items"],
            selected if isinstance(selected, list) else [],
            int(catalog.get("page", 0)),
            language,
        ),
        edit=edit,
    )


_EDIT_FIELDS = {
    "title": ("عنوان", "Title"),
    "text": ("متن تبلیغ", "Ad text"),
    "promote_url": ("لینک مقصد", "Destination URL"),
    "cpm": ("CPM", "CPM"),
    "daily_budget_limit": ("سقف روزانه", "Daily budget limit"),
    "impression_frequency": ("تعداد نمایش روزانه برای هر کاربر", "Daily impressions per user"),
    "show_userpic": ("نمایش تصویر کاربر", "Show user picture"),
    "additional_info": ("اطلاعات تکمیلی", "Additional info"),
    "website_name": ("نام سایت", "Website name"),
    "button": ("دکمه", "Button"),
    "photo_id": ("عکس تبلیغ", "Ad photo"),
    "video_id": ("ویدئوی تبلیغ", "Ad video"),
    "website_photo_id": ("عکس سایت", "Website photo"),
    "schedule": ("زمان‌بندی", "Schedule"),
    "activate_date": ("تاریخ شروع", "Activation date"),
    "deactivate_date": ("تاریخ پایان", "Deactivation date"),
}


async def _begin_edit(
    update: Update, context: ContextTypes.DEFAULT_TYPE, ad_id: int, field: str
) -> None:
    language = _language(context)
    user = update.effective_user
    if user is None or _role(context) is not UserRole.ADMIN:
        await _respond(update, context, translate(language, "admin_required"), edit=True)
        return
    if _settings(context).read_only:
        await _respond(update, context, translate(language, "read_only"), edit=True)
        return
    if field not in _EDIT_FIELDS:
        await _respond(
            update, context, _api_error_text(language, "EDIT_FIELD_UNSUPPORTED"), edit=True
        )
        return
    if await get_draft(_settings(context).database_path, user.id) is not None:
        await _respond(update, context, translate(language, "delete_pending_exists"), edit=True)
        return
    try:
        account_id = await _actions(context).current_account_id()
        ad = await _ads(context).ad(ad_id)
    except AdsApiError as error:
        await _respond(update, context, _api_error_text(language, error.code), edit=True)
        return
    if field == "additional_info" and ad.additional_info:
        await _respond(
            update, context, _api_error_text(language, "ADDITIONAL_INFO_LOCKED"), edit=True
        )
        return
    media_field = {
        "photo_id": "photo",
        "video_id": "video",
        "website_photo_id": "website_photo",
    }.get(field)
    before = getattr(ad, media_field or field)
    if media_field and before is not None:
        before = getattr(before, "photo_id" if field != "video_id" else "video_id", None)
    before_text = (
        format(before, "f")
        if isinstance(before, Decimal)
        else (str(before) if before is not None else "—")
    )
    data = {
        "ad_id": ad_id,
        "account_id": account_id,
        "field": field,
        "before": before_text,
        "expected_hash": editable_hash(ad),
        "currency": ad.currency or "EUR",
        "has_budget": bool(ad.remaining_budget and ad.remaining_budget > 0),
    }
    await save_draft(_settings(context).database_path, user.id, "edit_input", data)
    label = _EDIT_FIELDS[field][0 if language == "fa" else 1]
    prompt = translate(language, "edit_enter_value", field=label, current=before_text)
    if media_field:
        prompt += "\n" + (
            "فایل را به صورت document بفرستید."
            if language == "fa"
            else "Send the file as a document."
        )
    elif field == "schedule":
        prompt += '\n{"week_hours_mask":[511,511,511,511,511,0,0],"timezone":12600} / false'
    elif field in {"activate_date", "deactivate_date"}:
        prompt += "\nUnix timestamp"
    elif field == "button":
        prompt += "\nsubscribe / view / read / learn_more / download / open / sign_up / buy / order / play / try / leave_request / -"
    await _respond(
        update,
        context,
        prompt,
        reply_markup=edit_input_controls(
            ad_id, language, cpm_shortcuts=field == "cpm" and isinstance(before, Decimal)
        ),
        edit=True,
    )


async def _receive_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or message.text is None:
        return False
    stored = await get_draft(_settings(context).database_path, user.id)
    if stored is None or stored[0] != "edit_input":
        return False
    values = stored[1]
    language = _language(context)
    field = str(values["field"])
    raw = message.text.strip()
    if field in {"photo_id", "video_id", "website_photo_id"}:
        await _respond(
            update,
            context,
            "فایل را به صورت document بفرستید."
            if language == "fa"
            else "Send the file as a document.",
        )
        return True
    try:
        value = _parse_edit_value(field, raw, str(values["currency"]), context)
    except (ValueError, json.JSONDecodeError) as error:
        await _reply(update, context, "wizard_invalid", detail=str(error))
        return True
    await _prepare_edit_preview(update, context, values, field, value)
    return True


async def _prepare_edit_preview(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    values: dict[str, Any],
    field: str,
    value: Any,
    *,
    edit: bool = False,
) -> None:
    user = update.effective_user
    if user is None:
        return
    language = _language(context)
    try:
        await _actions(context).verify_draft_account(values.get("account_id"))
        changes: dict[str, Any] = {field: value}
        ad = await _ads(context).ad(int(str(values["ad_id"])))
        action_id = await _actions(context).prepare_edit(
            user_id=user.id,
            role=_role(context) or UserRole.VIEWER,
            ad=ad,
            changes=changes,
            expected_hash=str(values["expected_hash"]),
        )
    except (ValueError, AdsApiError, ActionRejected) as error:
        code = error.code if isinstance(error, AdsApiError) else str(error)
        await _respond(
            update,
            context,
            translate(language, "wizard_invalid", detail=_translate_api_code(language, code)),
            reply_markup=edit_input_controls(
                int(str(values["ad_id"])), language, cpm_shortcuts=field == "cpm"
            ),
            edit=edit,
        )
        return
    after_value = changes[field]
    after_text = format(after_value, "f") if isinstance(after_value, Decimal) else str(after_value)
    preview = {
        "ad_id": int(str(values["ad_id"])),
        "field": field,
        "before": values["before"],
        "after": after_text,
        "action_id": action_id,
        "has_budget": bool(values.get("has_budget")),
    }
    await save_draft(_settings(context).database_path, user.id, "edit_preview", preview)
    field_label = _EDIT_FIELDS[field][0 if language == "fa" else 1]
    warning = translate(language, "edit_review_warning") if preview["has_budget"] else ""
    text = translate(
        language,
        "edit_preview",
        field=field_label,
        before=preview["before"],
        after=after_text,
        warning=warning,
    )
    await _respond(
        update, context, text, reply_markup=action_confirmation(action_id, language), edit=edit
    )


def _parse_edit_value(
    field: str, raw: str, currency: str, context: ContextTypes.DEFAULT_TYPE
) -> Any:
    if field in {"title", "text", "promote_url"}:
        if field == "title" and (not raw or len(raw.encode("utf-8")) > 128):
            raise ValueError("عنوان باید ۱ تا ۱۲۸ بایت باشد")
        if field == "text" and (not raw or len(raw) > 160):
            raise ValueError("متن باید ۱ تا ۱۶۰ نویسه باشد")
        if field == "promote_url":
            parsed = urlsplit(raw)
            if len(raw) > 256 or parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("لینک معتبر نیست")
        return raw
    if field == "cpm":
        amount = parse_decimal_input(raw)
        validate_money(amount, currency, "cpm")
        if amount > _settings(context).max_cpm:
            raise ValueError("مبلغ از سقف MAX_CPM بیشتر است")
        return amount
    if field == "daily_budget_limit":
        amount = parse_decimal_input(raw)
        validate_money(amount, currency, "budget", allow_zero=True)
        if amount > _settings(context).max_ad_budget:
            raise ValueError("مبلغ از سقف MAX_AD_BUDGET بیشتر است")
        return amount
    if field == "impression_frequency":
        frequency = int(raw)
        if not 1 <= frequency <= 4:
            raise ValueError("مقدار باید بین ۱ تا ۴ باشد")
        return frequency
    if field == "show_userpic":
        normalized = raw.lower()
        if normalized in {"true", "yes", "بله", "۱", "1"}:
            return True
        if normalized in {"false", "no", "خیر", "۰", "0"}:
            return False
        raise ValueError("فقط true یا false وارد کنید")
    if field == "additional_info":
        if len(raw) > 64:
            raise ValueError("حداکثر ۶۴ نویسه")
        return raw
    if field == "website_name":
        if not 1 <= len(raw) <= 40:
            raise ValueError("Website name must contain 1–40 characters")
        return raw
    if field == "button":
        return "" if raw == "-" else raw
    if field == "schedule":
        value = json.loads(raw)
        if value is False:
            return False
        return Schedule.model_validate(value).to_wire()
    if field in {"activate_date", "deactivate_date"}:
        return int(raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")))
    raise ValueError("فیلد پشتیبانی نمی‌شود")


async def _begin_delete(update: Update, context: ContextTypes.DEFAULT_TYPE, ad_id: int) -> None:
    language = _language(context)
    user = update.effective_user
    if user is None or _role(context) is not UserRole.ADMIN:
        await _respond(update, context, translate(language, "admin_required"), edit=True)
        return
    if _settings(context).read_only:
        await _respond(update, context, translate(language, "read_only"), edit=True)
        return
    draft = await get_draft(_settings(context).database_path, user.id)
    if draft is not None:
        await _respond(update, context, translate(language, "delete_pending_exists"), edit=True)
        return
    try:
        account_id = await _actions(context).current_account_id()
        ad = await _ads(context).ad(ad_id)
    except AdsApiError as error:
        await _respond(update, context, _api_error_text(language, error.code), edit=True)
        return
    await save_draft(
        _settings(context).database_path,
        user.id,
        "delete_confirm",
        {"ad_id": ad_id, "title": ad.title, "account_id": account_id},
    )
    remaining = (
        format_money(ad.remaining_budget, ad.currency)
        if ad.remaining_budget is not None and ad.currency
        else "—"
    )
    prompt = translate(language, "delete_type_id", ad_id=ad_id, title=ad.title, remaining=remaining)
    await _respond(update, context, prompt, edit=True)


async def _receive_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or message.text is None:
        return False
    stored = await get_draft(_settings(context).database_path, user.id)
    if stored is None or stored[0] != "delete_confirm":
        return False
    language = _language(context)
    ad_id = int(str(stored[1]["ad_id"]))
    raw = message.text.strip()
    if raw != str(ad_id):
        await _reply(update, context, "delete_id_mismatch")
        return True
    try:
        await _actions(context).verify_draft_account(stored[1].get("account_id"))
        ad = await _ads(context).ad(ad_id)
        job_id = await _actions(context).confirm_delete(
            user_id=user.id,
            role=_role(context) or UserRole.VIEWER,
            ad=ad,
            typed_ad_id=raw,
        )
        _ads(context).invalidate()
    except (AdsApiError, ActionRejected) as error:
        code = error.code if isinstance(error, AdsApiError) else str(error)
        await _reply(update, context, "action_error", detail=_translate_api_code(language, code))
        return True
    await delete_draft(_settings(context).database_path, user.id)
    await _reply(update, context, "delete_queued", job_id=job_id, ad_id=ad_id)
    return True


async def _apply_wizard_value(
    step: str, raw: str, data: dict[str, Any], context: ContextTypes.DEFAULT_TYPE
) -> str:
    currency = str(data.get("currency", "EUR"))
    if step == "title":
        if not raw or len(raw.encode("utf-8")) > 128:
            raise ValueError("عنوان باید ۱ تا ۱۲۸ بایت UTF-8 باشد")
        data["title"] = raw
        return "target_type"
    if step == "target_json":
        supplied = json.loads(raw)
        if not isinstance(supplied, dict) or supplied.get("type") != data.get("target_type"):
            raise ValueError("نوع target با انتخاب قبلی سازگار نیست")
        target = cast(AdTarget, TypeAdapter(cast(Any, AdTarget)).validate_python(supplied))
        normalized = target.model_dump(mode="json")
        await _resolve_target_usernames(normalized, context)
        data["target"] = normalized
        return "promote_url" if target.type == "search" else "text"
    if step == "text":
        if not raw or len(raw) > 160:
            raise ValueError("متن باید ۱ تا ۱۶۰ نویسه باشد")
        data["text"] = raw
        return "promote_url"
    if step == "promote_url":
        parsed = urlsplit(raw)
        if len(raw) > 256 or parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("لینک باید HTTP(S) معتبر و حداکثر ۲۵۶ نویسه باشد")
        if raw != data.get("promote_url"):
            website_info = data.get("website_info")
            if isinstance(website_info, dict):
                website_info.pop("website_photo_id", None)
            if (parsed.hostname or "").lower() in {"t.me", "telegram.me", "www.t.me"}:
                data.pop("website_info", None)
        data["promote_url"] = raw
        return "website_info"
    if step == "website_info":
        if raw not in {"-", "skip", "رد", "رد کردن"}:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("اطلاعات سایت باید JSON باشد")
            website_name = value.get("website_name")
            button = value.get("button")
            if website_name is not None and (
                not isinstance(website_name, str) or not 1 <= len(website_name) <= 40
            ):
                raise ValueError("نام سایت باید ۱ تا ۴۰ نویسه باشد")
            if button is not None and button not in BUTTON_TYPES:
                raise ValueError("نوع دکمهٔ سایت معتبر نیست")
            data["website_info"] = {
                key: value for key, value in value.items() if key in {"website_name", "button"}
            }
        else:
            host = urlsplit(str(data.get("promote_url", ""))).hostname or ""
            if host.lower() not in {"t.me", "telegram.me", "www.t.me"}:
                raise ValueError("برای لینک خارجی website_name لازم است")
        return "media"
    if step in {"cpm", "initial_budget", "daily_budget_limit"}:
        amount = parse_decimal_input(raw)
        kind: MoneyKind = "cpm" if step == "cpm" else "budget"
        validate_money(amount, currency, kind, allow_zero=step != "cpm")
        if step == "cpm" and amount > _settings(context).max_cpm:
            raise ValueError("مبلغ از سقف MAX_CPM بیشتر است")
        if step != "cpm" and amount > _settings(context).max_ad_budget:
            raise ValueError("مبلغ از سقف MAX_AD_BUDGET بیشتر است")
        data[step] = format(amount, "f")
        return {
            "cpm": "initial_budget",
            "initial_budget": "daily_budget_limit",
            "daily_budget_limit": "schedule",
        }[step]
    if step == "schedule":
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("زمان‌بندی باید یک شیء JSON باشد")
        allowed = {
            "week_hours_mask",
            "timezone",
            "use_viewer_timezone",
            "activate_date",
            "deactivate_date",
        }
        if set(value) - allowed:
            raise ValueError("فیلد زمان‌بندی ناشناخته است")
        schedule_fields = {
            key: value[key]
            for key in ("week_hours_mask", "timezone", "use_viewer_timezone")
            if key in value
        }
        if "timezone" not in schedule_fields and not schedule_fields.get(
            "use_viewer_timezone", False
        ):
            offset = datetime.now(ZoneInfo(_settings(context).tz)).utcoffset()
            if offset is None:
                raise ValueError("Timezone offset unavailable")
            schedule_fields["timezone"] = int(offset.total_seconds())
        schedule = Schedule.model_validate(schedule_fields)
        if schedule.use_viewer_timezone and data.get("target_type") != "users":
            raise ValueError("use_viewer_timezone فقط برای target کاربران مجاز است")
        schedule_params: dict[str, Any] = {"schedule": schedule.to_wire()}
        now = int(time.time())
        dates: dict[str, int] = {}
        for field in ("activate_date", "deactivate_date"):
            if field in value:
                stamp = value[field]
                if isinstance(stamp, bool) or not isinstance(stamp, int):
                    raise ValueError(f"{field} باید Unix timestamp عددی باشد")
                if not now < stamp <= now + 365 * 86400:
                    raise ValueError(f"{field} باید در ۳۶۵ روز آینده باشد")
                dates[field] = stamp
        if (
            "activate_date" in dates
            and "deactivate_date" in dates
            and dates["deactivate_date"] <= dates["activate_date"]
        ):
            raise ValueError("deactivate_date باید بعد از activate_date باشد")
        schedule_params.update(dates)
        data["schedule_params"] = schedule_params
        return "advanced"
    if step == "advanced":
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("تنظیمات باید JSON باشند")
        allowed = {"impression_frequency", "show_userpic", "additional_info"}
        if set(value) - allowed:
            raise ValueError("فقط impression_frequency، show_userpic و additional_info مجازند")
        frequency = value.get("impression_frequency")
        if frequency is not None and (not isinstance(frequency, int) or not 1 <= frequency <= 4):
            raise ValueError("impression_frequency باید بین ۱ تا ۴ باشد")
        if "show_userpic" in value and not isinstance(value["show_userpic"], bool):
            raise ValueError("show_userpic باید true یا false باشد")
        info = value.get("additional_info")
        if info is not None and (not isinstance(info, str) or len(info) > 64):
            raise ValueError("additional_info حداکثر ۶۴ نویسه است")
        data["advanced"] = value
        return "preview"
    raise ValueError("مرحلهٔ ویزارد نامعتبر است")


async def _resolve_target_usernames(
    target: dict[str, Any], context: ContextTypes.DEFAULT_TYPE
) -> None:
    await _ads(context).resolve_target_usernames(target)


async def unknown_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _receive_delete(update, context):
        return
    if await _receive_edit(update, context):
        return
    if await _receive_wizard(update, context):
        return
    if await _receive_budget(update, context):
        return
    await _reply(update, context, "help")


async def unsupported_attachment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        await _reply(update, context, "help")
        return
    config = _settings(context)
    stored = await get_draft(config.database_path, user.id)
    media_edit_fields = {
        "photo_id": "photo",
        "video_id": "video",
        "website_photo_id": "website_photo",
    }
    edit_field = str(stored[1].get("field", "")) if stored and stored[0] == "edit_input" else ""
    editing_media = edit_field in media_edit_fields
    if stored is None or (stored[0] != "media" and not editing_media):
        await _reply(update, context, "help")
        return
    language = _language(context)
    if _role(context) is not UserRole.ADMIN:
        await _reply(update, context, "admin_required")
        return
    if config.read_only:
        await _reply(update, context, "read_only")
        return
    controls = (
        edit_input_controls(int(str(stored[1]["ad_id"])), language)
        if editing_media
        else wizard_choices("media", language)
    )
    raw_kind = (
        media_edit_fields[edit_field] if editing_media else stored[1].get("media_upload_type")
    )
    if raw_kind not in {"photo", "video", "website_photo"}:
        await _respond(
            update,
            context,
            translate(language, "wizard_media_choose"),
            reply_markup=controls,
        )
        return
    kind = cast(MediaKind, raw_kind)
    document = message.document
    if document is None:
        await _respond(
            update,
            context,
            translate(language, "wizard_media_document"),
            reply_markup=controls,
        )
        return
    if document.file_size is not None and document.file_size > max_media_bytes(kind):
        await _respond(
            update,
            context,
            translate(language, "error_MEDIA_SIZE_INVALID"),
            reply_markup=controls,
        )
        return
    media_params = stored[1].get("media_params", {})
    if not editing_media and kind in {"photo", "video"} and isinstance(media_params, dict):
        other_key = "video_id" if kind == "photo" else "photo_id"
        if media_params.get(other_key):
            await _respond(
                update,
                context,
                translate(language, "wizard_media_conflict"),
                reply_markup=controls,
            )
            return
    try:
        await _actions(context).verify_draft_account(stored[1].get("account_id"))
        telegram_file = await context.bot.get_file(document.file_id)
        buffer = io.BytesIO()
        await telegram_file.download_to_memory(buffer)
        payload = buffer.getvalue()
        info = validate_media_payload(payload, kind)
        suffix = {
            "video/mp4": "mp4",
            "image/png": "png",
            "image/jpeg": "jpg",
        }[info.mime_type]
        filename = f"{kind}.{suffix}"
        media_id = await _actions(context).upload_media(
            user_id=user.id,
            role=_role(context) or UserRole.VIEWER,
            media_kind=kind,
            filename=filename,
            data=payload,
            mime_type=info.mime_type,
        )
    except MediaValidationError as error:
        await _respond(
            update,
            context,
            translate(language, f"error_{error.code}"),
            reply_markup=controls,
        )
        return
    except (TelegramError, OSError):
        await _respond(
            update,
            context,
            translate(language, "wizard_media_download_failed"),
            reply_markup=controls,
        )
        return
    except (AdsApiError, ActionRejected) as error:
        code = error.code if isinstance(error, AdsApiError) else str(error)
        await _respond(
            update,
            context,
            _api_error_text(language, code),
            reply_markup=controls,
        )
        return

    values = stored[1]
    if editing_media:
        await _prepare_edit_preview(update, context, values, edit_field, media_id)
        return
    values.pop("media_upload_type", None)
    if kind == "website_photo":
        website_info = values.get("website_info")
        if not isinstance(website_info, dict):
            website_info = {}
            values["website_info"] = website_info
        website_info["website_photo_id"] = media_id
    else:
        if not isinstance(media_params, dict):
            media_params = {}
        values["media_params"] = media_params
        media_params["photo_id" if kind == "photo" else "video_id"] = media_id
    await save_draft(config.database_path, user.id, "media", values)
    await _respond(
        update,
        context,
        translate(language, "wizard_media_uploaded", kind=translate(language, f"media_{kind}")),
        reply_markup=controls,
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    error_name = type(error).__name__ if error is not None else "UnknownError"
    trace = traceback_frames(error) if error is not None else "traceback در دسترس نیست"
    logger.error("پردازش update با خطای %s پایان یافت؛ محل خطا:\n%s", error_name, trace)


def _settings_text(
    language: str, config: Settings, role: UserRole | None, alerts: bool = True
) -> str:
    language_name = translate(language, f"language_name_{language}")
    mode_key = "read_only_label" if config.read_only else "write_enabled_label"
    role_key = role.value if role is not None else "viewer"
    return translate(
        language,
        "settings",
        language=language_name,
        timezone=config.tz,
        mode=translate(language, mode_key),
        role=translate(language, f"role_{role_key}"),
        alerts=translate(language, "alerts_on" if alerts else "alerts_off"),
    )


def _api_error_text(language: str, code: str) -> str:
    detail = _translate_api_code(language, code)
    return translate(language, "api_error", detail=detail)


def _translate_api_code(language: str, code: str) -> str:
    known = {
        "TOKEN_NOT_CONFIGURED",
        "ACCESS_TOKEN_REQUIRED",
        "ACCESS_TOKEN_INVALID",
        "NOT_ENOUGH_BUDGET",
        "ACCOUNT_DATA_INVALID",
        "ACCOUNT_CURRENCY_MISMATCH",
        "ACCOUNT_CHECK_UNAVAILABLE",
        "ACCOUNT_ID_UNKNOWN",
        "ACCOUNT_BINDING_MISSING",
        "ACCOUNT_CHANGED",
        "READ_ONLY",
        "ADMIN_REQUIRED",
        "ACTION_EXPIRED",
        "ACTION_ALREADY_HANDLED",
        "ALREADY_IN_STATE",
        "AD_NOT_READY_FOR_REVIEW",
        "MAX_AD_BUDGET",
        "MAX_DAILY_TOPUP",
        "MAX_CPM",
        "CREATE_AMOUNT_INVALID",
        "AMOUNT_REQUIRED",
        "AD_NOT_FOUND",
        "NETWORK_ERROR",
        "TARGET_RESOLVE_FAILED",
        "ACTION_NOT_FOUND",
        "AD_REQUIRED",
        "ACTION_UNSUPPORTED",
        "COPY_SOURCE_INCOMPLETE",
        "WEBSITE_NAME_REQUIRED",
        "UPLOAD_RESPONSE_INVALID",
    }
    key = f"error_{code}" if code in known else "error_unknown"
    return translate(language, key, code=code)


def register_handlers(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    application.add_handler(TypeHandler(Update, authorize_update), group=-1)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("ads", ads))
    application.add_handler(CommandHandler("new", new_ad))
    application.add_handler(CommandHandler("stats", stats))
    application.add_handler(CommandHandler("jobs", jobs))
    application.add_handler(CommandHandler("settings", settings))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(menu_callback))
    application.add_handler(MessageHandler(filters.ATTACHMENT, unsupported_attachment))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_text))
    application.add_error_handler(error_handler)
