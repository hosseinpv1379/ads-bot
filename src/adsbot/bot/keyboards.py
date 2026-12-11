"""صفحه‌کلیدهای inline ربات."""

from collections.abc import Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from adsbot.domain.models import Ad
from adsbot.i18n import translate


def main_menu(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    translate(language, "menu_dashboard"), callback_data="dashboard"
                ),
                InlineKeyboardButton(translate(language, "menu_ads"), callback_data="ads"),
            ],
            [
                InlineKeyboardButton(translate(language, "menu_stats"), callback_data="stats"),
                InlineKeyboardButton(
                    translate(language, "menu_settings"), callback_data="settings"
                ),
            ],
        ]
    )


def back_to_menu(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(translate(language, "back"), callback_data="start")]]
    )


def settings_menu(language: str, *, alerts_on: bool = True) -> InlineKeyboardMarkup:
    target_language = "en" if language == "fa" else "fa"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    translate(language, f"language_toggle_{target_language}"),
                    callback_data=f"language:{target_language}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🔔 اعلان‌ها: روشن"
                    if language == "fa" and alerts_on
                    else "🔕 اعلان‌ها: خاموش"
                    if language == "fa"
                    else "🔔 Alerts: on"
                    if alerts_on
                    else "🔕 Alerts: off",
                    callback_data=f"alerts:{'off' if alerts_on else 'on'}",
                )
            ],
            [InlineKeyboardButton(translate(language, "back"), callback_data="start")],
        ]
    )


def ads_page(ads: Sequence[Ad], page: int, language: str) -> InlineKeyboardMarkup:
    start = page * 8
    shown = ads[start : start + 8]
    rows = [
        [
            InlineKeyboardButton(
                f"{_status_icon(ad.status)} {ad.title[:45]}",
                callback_data=f"ad:v:{ad.ad_id}",
            )
        ]
        for ad in shown
    ]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("‹", callback_data=f"ls:p:{page - 1}"))
    if start + 8 < len(ads):
        navigation.append(InlineKeyboardButton("›", callback_data=f"ls:p:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append(
        [
            InlineKeyboardButton("همه" if language == "fa" else "All", callback_data="lf:all:0"),
            InlineKeyboardButton(
                "فعال" if language == "fa" else "Active", callback_data="lf:active:0"
            ),
            InlineKeyboardButton(
                "متوقف" if language == "fa" else "Stopped", callback_data="lf:stopped:0"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "بررسی" if language == "fa" else "Review", callback_data="lf:review:0"
            ),
            InlineKeyboardButton(
                "ردشده" if language == "fa" else "Declined", callback_data="lf:declined:0"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "جدیدترین" if language == "fa" else "Newest", callback_data="lo:recent:0"
            ),
            InlineKeyboardButton(
                "بیشترین هزینه" if language == "fa" else "Most spent", callback_data="lo:spent:0"
            ),
            InlineKeyboardButton(
                "بیشترین CTR" if language == "fa" else "Best CTR", callback_data="lo:ctr:0"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "به‌روزرسانی" if language == "fa" else "Refresh",
                callback_data=f"ls:r:{page}",
            ),
            InlineKeyboardButton(translate(language, "back"), callback_data="start"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def ad_detail(ad: Ad, language: str, *, is_admin: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if is_admin:
        rows.append(
            [InlineKeyboardButton(_label(language, "edit"), callback_data=f"ad:edit:{ad.ad_id}")]
        )
        rows.append(
            [InlineKeyboardButton(_label(language, "copy"), callback_data=f"ad:copy:{ad.ad_id}")]
        )
        if ad.is_paused is not True:
            rows.append(
                [
                    InlineKeyboardButton(
                        _label(language, "pause"), callback_data=f"ad:x:{ad.ad_id}:pause"
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        _label(language, "resume"), callback_data=f"ad:x:{ad.ad_id}:resume"
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    _label(language, "increase"), callback_data=f"ad:x:{ad.ad_id}:increase_budget"
                ),
                InlineKeyboardButton(
                    _label(language, "decrease"), callback_data=f"ad:x:{ad.ad_id}:decrease_budget"
                ),
            ]
        )
        if ad.status == "ready_for_review":
            rows.append(
                [
                    InlineKeyboardButton(
                        _label(language, "submit_review"),
                        callback_data=f"ad:x:{ad.ad_id}:submit_review",
                    )
                ]
            )
        rows.append(
            [InlineKeyboardButton(_label(language, "delete"), callback_data=f"ad:d:{ad.ad_id}")]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    _label(language, "ad_stats"), callback_data=f"ad:s:{ad.ad_id}:7d"
                )
            ],
            [
                InlineKeyboardButton(
                    _label(language, "ad_transactions"),
                    callback_data=f"ad:tx:{ad.ad_id}:0",
                )
            ],
            [InlineKeyboardButton(translate(language, "back"), callback_data="ads")],
        ]
    )
    return InlineKeyboardMarkup(rows)


def action_confirmation(
    action_id: str, language: str, *, allow_back: bool = False
) -> InlineKeyboardMarkup:
    yes = "تأیید نهایی" if language == "fa" else "Confirm"
    no = "لغو" if language == "fa" else "Cancel"
    rows = [
        [
            InlineKeyboardButton(yes, callback_data=f"ok:{action_id}"),
            InlineKeyboardButton(no, callback_data=f"no:{action_id}"),
        ]
    ]
    if allow_back:
        rows.append(
            [
                InlineKeyboardButton(
                    "ویرایش پیش‌نویس" if language == "fa" else "Edit draft", callback_data="wiz:back"
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def created_ad_actions(
    ad_id: int, language: str, *, ready_for_review: bool = False, source_ad_id: int | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                "مشاهدهٔ تبلیغ" if language == "fa" else "View ad", callback_data=f"ad:v:{ad_id}"
            )
        ],
        [
            InlineKeyboardButton(
                _label(language, "increase"), callback_data=f"ad:x:{ad_id}:increase_budget"
            )
        ],
    ]
    if ready_for_review:
        rows.append(
            [
                InlineKeyboardButton(
                    _label(language, "submit_review"), callback_data=f"ad:x:{ad_id}:submit_review"
                )
            ]
        )
    if source_ad_id is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    "تبلیغ اصلی" if language == "fa" else "Original ad",
                    callback_data=f"ad:v:{source_ad_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def wizard_choices(step: str, language: str) -> InlineKeyboardMarkup:
    if step == "target_type":
        choices = [
            ("channels", ("کانال‌ها", "Channels")),
            ("users", ("کاربران", "Users")),
            ("bots", ("ربات‌ها", "Bots")),
            ("search", ("جست‌وجو", "Search")),
        ]
        rows = [
            [
                InlineKeyboardButton(
                    label[0 if language == "fa" else 1], callback_data=f"wiz:target:{key}"
                )
            ]
            for key, label in choices
        ]
    elif step == "placement":
        choices = [
            ("channel_post", ("پست کانال", "Channel post")),
            ("news_feed", ("فید اخبار", "News feed")),
            ("bot_banner", ("بنر ربات", "Bot banner")),
            ("search_result", ("نتیجهٔ جست‌وجو", "Search result")),
            ("video_banner", ("بنر ویدئو", "Video banner")),
        ]
        rows = [
            [
                InlineKeyboardButton(
                    label[0 if language == "fa" else 1], callback_data=f"wiz:place:{key}"
                )
            ]
            for key, label in choices
        ]
    elif step == "schedule":
        choices = [
            ("always", ("همیشه فعال", "Always")),
            ("day", ("هر روز ۹ تا ۱۸", "Daily 09–18")),
            ("evening", ("هر روز ۱۸ تا ۲۴", "Daily 18–24")),
            ("custom", ("انتخاب روز و ساعت", "Choose days and hours")),
        ]
        rows = [
            [
                InlineKeyboardButton(
                    label[0 if language == "fa" else 1], callback_data=f"wiz:schedule:{key}"
                )
            ]
            for key, label in choices
        ]
    elif step == "media":
        choices = [
            ("photo", ("عکس تبلیغ", "Ad photo")),
            ("video", ("ویدئوی تبلیغ", "Ad video")),
            ("website_photo", ("عکس سایت", "Website photo")),
        ]
        rows = [
            [
                InlineKeyboardButton(
                    label[0 if language == "fa" else 1], callback_data=f"wiz:media:{key}"
                )
            ]
            for key, label in choices
        ]
        rows.append(
            [
                InlineKeyboardButton(
                    "پاک‌کردن رسانه‌ها" if language == "fa" else "Clear selected media",
                    callback_data="wiz:media:clear",
                ),
                InlineKeyboardButton(
                    "ادامه" if language == "fa" else "Continue",
                    callback_data="wiz:media:done",
                ),
            ]
        )
    else:
        rows = []
    footer = []
    if step != "title":
        footer.append(
            InlineKeyboardButton("قبلی" if language == "fa" else "Back", callback_data="wiz:back")
        )
    if step in {
        "website_info",
        "initial_budget",
        "daily_budget_limit",
        "schedule",
        "advanced",
    }:
        footer.append(
            InlineKeyboardButton(
                "رد کردن" if language == "fa" else "Skip", callback_data="wiz:skip"
            )
        )
    footer.append(
        InlineKeyboardButton("لغو" if language == "fa" else "Cancel", callback_data="wiz:cancel")
    )
    rows.append(footer)
    return InlineKeyboardMarkup(rows)


def weekly_schedule_menu(
    masks: list[int], day: int, language: str, *, viewer_timezone: bool, allow_viewer: bool
) -> InlineKeyboardMarkup:
    days = (
        ("د", "س", "چ", "پ", "ج", "ش", "ی")
        if language == "fa"
        else ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
    )
    rows = [
        [
            InlineKeyboardButton(
                ("•" if index == day else "") + label, callback_data=f"wiz:week:d:{index}"
            )
            for index, label in enumerate(days)
        ]
    ]
    for start in range(0, 24, 4):
        rows.append(
            [
                InlineKeyboardButton(
                    f"{'✓' if masks[day] & (1 << hour) else '·'}{hour:02}",
                    callback_data=f"wiz:week:h:{hour}",
                )
                for hour in range(start, start + 4)
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "همهٔ ساعت‌ها" if language == "fa" else "All hours", callback_data="wiz:week:all"
            ),
            InlineKeyboardButton(
                "پاک‌کردن روز" if language == "fa" else "Clear day", callback_data="wiz:week:clear"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "کپی روز در هفته" if language == "fa" else "Copy day to week",
                callback_data="wiz:week:copy",
            )
        ]
    )
    if allow_viewer:
        label = (
            ("زمان محلی بیننده" if language == "fa" else "Viewer timezone")
            if viewer_timezone
            else ("زمان منطقهٔ نصب" if language == "fa" else "Installation timezone")
        )
        rows.append([InlineKeyboardButton(label, callback_data="wiz:week:tz")])
    rows.append(
        [
            InlineKeyboardButton(
                "تأیید" if language == "fa" else "Done", callback_data="wiz:week:done"
            ),
            InlineKeyboardButton(
                "بازگشت" if language == "fa" else "Back", callback_data="wiz:week:back"
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def website_menu(language: str, selected: str | None) -> InlineKeyboardMarkup:
    choices = [
        ("", "پیش‌فرض", "Default"),
        ("subscribe", "عضویت", "Subscribe"),
        ("view", "مشاهده", "View"),
        ("read", "مطالعه", "Read"),
        ("learn_more", "اطلاعات بیشتر", "Learn more"),
        ("download", "دانلود", "Download"),
        ("open", "بازکردن", "Open"),
        ("sign_up", "ثبت‌نام", "Sign up"),
        ("buy", "خرید", "Buy"),
        ("order", "سفارش", "Order"),
        ("play", "بازی", "Play"),
        ("try", "امتحان", "Try"),
        ("leave_request", "ثبت درخواست", "Leave request"),
    ]
    buttons = [
        InlineKeyboardButton(
            ("✓ " if key == (selected or "") else "") + (fa if language == "fa" else en),
            callback_data=f"wiz:site:b:{key or 'default'}",
        )
        for key, fa, en in choices
    ]
    rows = [buttons[index : index + 3] for index in range(0, len(buttons), 3)]
    rows.append(
        [
            InlineKeyboardButton(
                "ادامه" if language == "fa" else "Continue", callback_data="wiz:site:done"
            ),
            InlineKeyboardButton(
                "رد کردن" if language == "fa" else "Skip", callback_data="wiz:skip"
            ),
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


def advanced_menu(language: str, frequency: int | None, userpic: bool) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                ("✓ " if frequency == value else "") + str(value),
                callback_data=f"wiz:adv:f:{value}",
            )
            for value in range(1, 5)
        ]
    ]
    rows.append(
        [
            InlineKeyboardButton(
                ("✓ " if userpic else "▫️ ")
                + ("نمایش تصویر" if language == "fa" else "Show picture"),
                callback_data="wiz:adv:pic",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "اطلاعات تکمیلی" if language == "fa" else "Additional info",
                callback_data="wiz:adv:info",
            ),
            InlineKeyboardButton(
                "پاک‌کردن" if language == "fa" else "Clear", callback_data="wiz:adv:clear"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "ادامه" if language == "fa" else "Continue", callback_data="wiz:adv:done"
            ),
            InlineKeyboardButton("قبلی" if language == "fa" else "Back", callback_data="wiz:back"),
            InlineKeyboardButton(
                "لغو" if language == "fa" else "Cancel", callback_data="wiz:cancel"
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def stats_menu(language: str) -> InlineKeyboardMarkup:
    labels = (
        ("۲۴ساعت", "24h", "24h"),
        ("۷روز", "7d", "7d"),
        ("۳۰روز", "30d", "30d"),
    )
    rows = [
        [
            InlineKeyboardButton(fa if language == "fa" else en, callback_data=f"stats:r:{period}")
            for fa, en, period in labels
        ]
    ]
    rows.append(
        [
            InlineKeyboardButton(
                "دریافت CSV" if language == "fa" else "Download CSV", callback_data="stats:csv"
            ),
            InlineKeyboardButton(translate(language, "back"), callback_data="start"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def ad_stats_menu(ad_id: int, period: str, language: str) -> InlineKeyboardMarkup:
    choices = (("۲۴ساعت", "24h", "24h"), ("۷روز", "7d", "7d"), ("۳۰روز", "30d", "30d"))
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    ("✓ " if key == period else "") + (fa if language == "fa" else en),
                    callback_data=f"ad:s:{ad_id}:{key}",
                )
                for fa, en, key in choices
            ],
            [
                InlineKeyboardButton(
                    "دریافت CSV" if language == "fa" else "Download CSV",
                    callback_data=f"ad:csv:{ad_id}:{period}",
                )
            ],
            [InlineKeyboardButton(translate(language, "back"), callback_data=f"ad:v:{ad_id}")],
        ]
    )


def edit_fields(ad_id: int, language: str) -> InlineKeyboardMarkup:
    fields = [
        ("title", ("عنوان", "Title")),
        ("text", ("متن", "Text")),
        ("promote_url", ("لینک", "URL")),
        ("cpm", ("CPM", "CPM")),
        ("daily_budget_limit", ("سقف روزانه", "Daily cap")),
        ("impression_frequency", ("تکرار نمایش", "Frequency")),
        ("show_userpic", ("نمایش تصویر", "Show picture")),
        ("additional_info", ("اطلاعات تکمیلی", "Extra info")),
        ("website_name", ("نام سایت", "Website name")),
        ("button", ("دکمه", "Button")),
        ("photo_id", ("عکس تبلیغ", "Ad photo")),
        ("video_id", ("ویدئوی تبلیغ", "Ad video")),
        ("website_photo_id", ("عکس سایت", "Website photo")),
        ("schedule", ("زمان‌بندی", "Schedule")),
        ("activate_date", ("تاریخ شروع", "Activation date")),
        ("deactivate_date", ("تاریخ پایان", "Deactivation date")),
    ]
    rows = [
        [
            InlineKeyboardButton(
                label[0 if language == "fa" else 1], callback_data=f"ad:e:{ad_id}:{key}"
            )
        ]
        for key, label in fields
    ]
    rows.append([InlineKeyboardButton(translate(language, "back"), callback_data=f"ad:v:{ad_id}")])
    return InlineKeyboardMarkup(rows)


def edit_input_controls(
    ad_id: int, language: str, *, cpm_shortcuts: bool = False
) -> InlineKeyboardMarkup:
    rows = []
    if cpm_shortcuts:
        rows.append(
            [
                InlineKeyboardButton("≈ −10%", callback_data=f"edit:cpm:{ad_id}:down"),
                InlineKeyboardButton("≈ +10%", callback_data=f"edit:cpm:{ad_id}:up"),
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    "بازگشت به فهرست ویرایش" if language == "fa" else "Back to edit fields",
                    callback_data=f"ad:edit:{ad_id}",
                ),
                InlineKeyboardButton(
                    "لغو" if language == "fa" else "Cancel", callback_data="edit:cancel"
                ),
            ]
        ]
    )
    return InlineKeyboardMarkup(rows)


def _status_icon(status: str) -> str:
    return {
        "active": "🟢",
        "in_review": "🟡",
        "ready_for_review": "⚪",
        "declined": "🔴",
        "on_hold": "⏸",
        "stopped": "⏹",
    }.get(status, "❔")


def _label(language: str, key: str) -> str:
    labels = {
        "pause": ("⏸ توقف", "⏸ Pause"),
        "resume": ("▶ ادامه", "▶ Resume"),
        "increase": ("➕ شارژ", "➕ Add budget"),
        "decrease": ("➖ برداشت", "➖ Withdraw"),
        "submit_review": ("ارسال برای بررسی", "Submit for review"),
        "ad_stats": ("آمار", "Statistics"),
        "ad_transactions": ("تراکنش‌ها", "Transactions"),
        "delete": ("🗑 حذف با تأخیر", "🗑 Delete with delay"),
        "edit": ("✏️ ویرایش", "✏️ Edit"),
        "copy": ("کپی تبلیغ", "Copy ad"),
    }
    return labels[key][0 if language == "fa" else 1]
