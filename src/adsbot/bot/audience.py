"""Controls and parsing for the persistent audience editor."""

from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

# Short callback codes keep Telegram's 64-byte callback limit well within reach.
FIELDS: dict[str, tuple[str, str, str, str]] = {
    "lang": ("language_codes", "زبان‌ها", "Languages", "catalog"),
    "country": ("country_codes", "کشورها", "Countries", "catalog"),
    "topic": ("topic_ids", "موضوع‌ها", "Topics", "catalog"),
    "xtopic": ("exclude_topic_ids", "موضوع‌های مستثنا", "Excluded topics", "catalog"),
    "chan": ("channel_ids", "کانال‌ها", "Channels", "peers"),
    "xchan": ("exclude_channel_ids", "کانال‌های مستثنا", "Excluded channels", "peers"),
    "bot": ("bot_ids", "ربات‌ها", "Bots", "peers"),
    "query": ("search_queries", "عبارت‌های جست‌وجو", "Search phrases", "lines"),
    "loc": ("location_ids", "موقعیت‌ها", "Locations", "location"),
    "device": ("device", "دستگاه", "Device", "device"),
    "intersect": ("intersect_topics", "اشتراک موضوع‌ها", "Match all topics", "bool"),
    "xpolitic": ("exclude_political_channels", "حذف کانال سیاسی", "Exclude political", "bool"),
    "politic": ("political_channels_only", "فقط کانال سیاسی", "Political only", "bool"),
}
TARGET_FIELDS = {
    "channels": ("lang", "topic", "xtopic", "chan", "xchan"),
    "users": (
        "country",
        "loc",
        "lang",
        "topic",
        "xtopic",
        "chan",
        "xchan",
        "device",
        "intersect",
        "xpolitic",
        "politic",
    ),
    "bots": ("bot",),
    "search": ("query",),
}
CATALOGS = {
    "lang": ("languages", "language_code"),
    "country": ("countries", "country_code"),
    "topic": ("topics", "topic_id"),
    "xtopic": ("topics", "topic_id"),
    "loc": ("locations", "location_id"),
}


def fields_for(target_type: str) -> tuple[str, ...]:
    return TARGET_FIELDS.get(target_type, ())


def audience_menu(target: dict[str, Any], language: str) -> InlineKeyboardMarkup:
    rows = []
    for code in fields_for(str(target.get("type", ""))):
        field, fa, en, kind = FIELDS[code]
        value = target.get(field)
        suffix = (
            ("✓" if value else "—")
            if kind == "bool"
            else str(len(value or []))
            if isinstance(value, list)
            else str(value or "—")
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"{fa if language == 'fa' else en}: {suffix}", callback_data=f"wiz:aud:f:{code}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "ادامه" if language == "fa" else "Continue", callback_data="wiz:aud:done"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("قبلی" if language == "fa" else "Back", callback_data="wiz:back"),
            InlineKeyboardButton(
                "لغو" if language == "fa" else "Cancel", callback_data="wiz:cancel"
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def catalog_menu(
    items: list[dict[str, Any]], selected: list[Any], page: int, language: str
) -> InlineKeyboardMarkup:
    page_size = 8
    last = max(0, (len(items) - 1) // page_size)
    page = max(0, min(page, last))
    rows = []
    for index in range(page * page_size, min(len(items), (page + 1) * page_size)):
        item = items[index]
        mark = "✅" if item["id"] in selected else "▫️"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark} {str(item['name'])[:45]}", callback_data=f"wiz:aud:i:{index}"
                )
            ]
        )
    nav = []
    if page:
        nav.append(InlineKeyboardButton("‹", callback_data=f"wiz:aud:p:{page - 1}"))
    if page < last:
        nav.append(InlineKeyboardButton("›", callback_data=f"wiz:aud:p:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                "انجام شد" if language == "fa" else "Done", callback_data="wiz:aud:menu"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def parse_field_value(code: str, raw: str) -> Any:
    kind = FIELDS[code][3]
    if kind == "device":
        value = raw.strip().lower()
        if value in {"-", "none"}:
            return None
        if value not in {"ios", "android", "mobile", "desktop"}:
            raise ValueError("ios / android / mobile / desktop / -")
        return value
    if raw.strip() == "-":
        return []
    parts = [part.strip() for line in raw.splitlines() for part in line.split(",") if part.strip()]
    if kind == "peers":
        if any(not item.startswith("@") or len(item) < 2 for item in parts):
            raise ValueError("@username required")
        return parts
    if kind == "numbers":
        if any(not item.isdecimal() for item in parts):
            raise ValueError("Numeric IDs required")
        return [int(item) for item in parts]
    if kind == "lines":
        return parts
    raise ValueError("Unsupported field")
