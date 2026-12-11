# plan.md: ربات متن‌باز مدیریت Telegram Ads

تاریخ: 2026-12-11

> **وضعیت منبع API:** نام متدها، پارامترها و محدودیت‌های این سند از کتابخانه‌ی غیررسمی [telead](https://github.com/Elimeshi1/TeleAd) (MIT) گرفته شده است. آن کتابخانه می‌گوید مقادیرش از مستندات رسمی `https://ads.telegram.org/docs/api` (نسخه‌ی 18 سپتامبر 2026) است. مستندات رسمی مستقیم بررسی نشده و در فاز 0 باید تطبیق داده شود.

## فهرست

1. هدف و محدوده
2. معماری
3. ساختار پروژه
4. مرجع Telegram Ads API
5. مشاهده‌ی تبلیغات
6. افزودن تبلیغ
7. ویرایش تبلیغ
8. حذف تبلیغ
9. بودجه، توقف و بررسی
10. رابط ربات
11. دیتابیس
12. خطا، retry و idempotency
13. کارهای زمان‌بندی‌شده
14. امنیت
15. تنظیمات و Docker
16. تست و CI
17. فازهای اجرا
18. ریسک‌ها و موارد نامشخص
19. پرامپت اجرا برای Codex

---

## 1. هدف و محدوده

ربات تلگرامی متن‌باز که هر کاربر روی سرور خودش با `docker compose up -d` بالا می‌آورد و تبلیغات حساب Telegram Ads خودش را **اضافه، ویرایش، حذف و مشاهده** می‌کند.

| داخل v1 | خارج از v1 |
| --- | --- |
| مشاهده، ساخت، ویرایش، حذف، کپی تبلیغ | سرویس میزبانی‌شده‌ی چندکاربره |
| توقف، ادامه، ارسال برای بررسی | پنل وب |
| افزایش و کاهش بودجه‌ی تبلیغ | ساخت متن تبلیغ با AI |
| هر چهار نوع target | Retargeting audience و Pixel (v2) |
| آپلود عکس و ویدئو | حساب‌های related/agency (v2) |
| آمار، CSV، هشدار | قوانین خودکار خرج (v2) |

**فرض‌ها**

- هر نصب یک توکن Ads دارد.
- کاربران دو نقش دارند: `admin` (همه‌ی کارها) و `viewer` (فقط مشاهده).
- رابط فارسی و انگلیسی است.
- «پروژه‌ی عمومی» یعنی کد عمومی با لایسنس MIT.

**معیار موفقیت v1**

- نصب روی سرور تمیز فقط با README.
- هیچ سناریوی دوبار کلیک، قطع شبکه یا restart پول را دو بار جابه‌جا نکند.
- هر عمل نوشتنی در `audit_log` ثبت شود.

---

## 2. معماری

### 2.1 نمای کلی

```mermaid
flowchart TB
    user([Admin / Viewer]) <--> tg[Telegram Bot API]
    subgraph container[Docker container]
        bot[bot: handlers, keyboards, wizard]
        svc[services: ads, budget, delete, stats, alerts]
        jobs[JobQueue]
        api[ads_api: client, models, errors]
        repo[db: repositories]
        bot --> svc
        jobs --> svc
        svc --> api
        svc --> repo
    end
    tg <-->|long polling| bot
    api -->|HTTPS + Bearer| ads[promoteapi.telegram.org]
    repo --> db[(SQLite in /data)]
```

یک process و یک container کافی است. پورت ورودی، دامنه و webhook لازم نیست.

### 2.2 لایه‌ها و قواعد وابستگی

| لایه | مسئولیت | اجازه‌ی import |
| --- | --- | --- |
| `bot` | دریافت update، نمایش، دکمه‌ها، ویزارد | `services`، `i18n` |
| `services` | قواعد کسب‌وکار، قفل‌های ایمنی، تأیید، audit | `ads_api`، `db`، `domain` |
| `ads_api` | HTTP، سریال‌سازی، خطاها، retry | `domain` |
| `db` | کوئری و migration | `domain` |
| `domain` | مدل‌ها، `Money`، enum‌ها، اعتبارسنجی | هیچ‌کدام |

- `handler` هرگز مستقیم `ads_api` را صدا نمی‌زند.
- `ads_api` هیچ چیزی از تلگرام‌ربات نمی‌داند و جدا قابل تست است.
- هر عمل نوشتنی فقط از `services.actions` رد می‌شود. قفل‌ها یک جا هستند.

### 2.3 مسیر یک عمل نوشتنی

```mermaid
sequenceDiagram
    actor A as Admin
    participant B as bot
    participant S as services.actions
    participant D as SQLite
    participant C as ads_api
    A->>B: درخواست تغییر
    B->>S: prepare(action, payload)
    S->>S: نقش، READ_ONLY، سقف‌ها، اعتبارسنجی
    S->>D: pending_action + idempotency_key
    S-->>B: پیش‌نمایش
    B-->>A: دکمه‌ی تأیید / لغو
    A->>B: تأیید
    B->>S: execute(action_id)
    S->>D: pending → executing (اتمیک)
    S->>C: فراخوانی API
    C-->>S: نتیجه یا خطا
    S->>D: done / failed / unknown + audit_log
    S-->>B: نتیجه
    B-->>A: پیام نتیجه
```

تغییر وضعیت `pending → executing` با `UPDATE ... WHERE status='pending'` انجام می‌شود. کلیک دوم هیچ ردیفی را تغییر نمی‌دهد و رد می‌شود.

### 2.4 تصمیم‌های فنی

| موضوع | انتخاب | دلیل |
| --- | --- | --- |
| زبان | Python 3.12+ | اکوسیستم ربات |
| ربات | `python-telegram-bot` با `job-queue` | async و زمان‌بند داخلی |
| HTTP | `httpx` (async، با SOCKS) | عدم انسداد event loop و پشتیبانی proxy |
| دیتابیس | SQLite + `aiosqlite`، حالت WAL | یک نصب، بدون سرویس اضافه |
| مدل و تنظیمات | `pydantic`، `pydantic-settings` | اعتبارسنجی |
| پول | `Decimal`، ذخیره به صورت TEXT | بدون خطای float |
| کلاینت API | نوشته‌ی خودمان | telead همگام است (`requests`)؛ فقط مرجع و کمک تست |

نسخه‌ی وابستگی‌ها هنگام پیاده‌سازی pin شود (`uv lock` یا `pip-tools`).

---

## 3. ساختار پروژه

```text
telegram-ads-bot/
├── src/adsbot/
│   ├── __main__.py            # startup: config, migrate, getCurrentAccount, polling
│   ├── config.py              # Settings
│   ├── healthcheck.py
│   ├── backup.py
│   ├── domain/
│   │   ├── money.py           # Currency precision, Decimal
│   │   ├── enums.py           # status, placement, button, device
│   │   ├── models.py          # Account, Ad, AdStat, Transaction
│   │   ├── targets.py         # 4 target types + limits
│   │   ├── schedule.py        # week_hours_mask
│   │   └── validators.py
│   ├── ads_api/
│   │   ├── client.py          # _call, retry, auth
│   │   ├── ads.py             # ad methods
│   │   ├── catalog.py         # targeting methods
│   │   ├── media.py           # multipart uploads
│   │   ├── stats.py
│   │   └── errors.py
│   ├── services/
│   │   ├── actions.py         # prepare / execute / reconcile
│   │   ├── ads_read.py        # list, detail, cache
│   │   ├── ads_write.py       # create, edit, clone
│   │   ├── deletion.py        # resumable delete job
│   │   ├── budget.py
│   │   ├── stats.py           # totals, CSV
│   │   └── alerts.py
│   ├── bot/
│   │   ├── app.py
│   │   ├── auth.py            # role filter
│   │   ├── callbacks.py       # callback_data encode/decode
│   │   ├── render.py          # messages, HTML escaping
│   │   ├── keyboards.py
│   │   └── handlers/
│   │       ├── start.py
│   │       ├── ads_list.py
│   │       ├── ad_detail.py
│   │       ├── ad_create.py
│   │       ├── ad_edit.py
│   │       ├── ad_delete.py
│   │       ├── budget.py
│   │       ├── stats.py
│   │       └── settings.py
│   ├── db/
│   │   ├── connection.py
│   │   ├── repositories.py
│   │   └── migrations/001_init.sql
│   └── i18n/{fa.json,en.json}
├── tests/{unit,integration,fixtures}/
├── .github/workflows/{ci.yml,release.yml}
├── Dockerfile
├── compose.yaml
├── .env.example
├── .dockerignore
├── .gitignore
├── pyproject.toml
├── README.md  README.fa.md  SECURITY.md  CONTRIBUTING.md  LICENSE
└── plan.md
```

فایل‌های `*.sql` و `*.json` باید در `pyproject.toml` به عنوان package data ثبت شوند.

---

## 4. مرجع Telegram Ads API

### 4.1 قرارداد کلی

- آدرس: `POST https://promoteapi.telegram.org/<method>`
- احراز هویت: `Authorization: Bearer <token>`
- بدنه: JSON؛ آپلودها `multipart/form-data`
- پاسخ موفق: `{"ok": true, "result": ...}`
- پاسخ خطا: `{"ok": false, "error": "CODE"}`، معمولاً با **HTTP 200**. پس فقط status code را بررسی نکنید.

### 4.2 متدهای مورد استفاده

| متد | پارامترهای اصلی | کاربرد |
| --- | --- | --- |
| `getCurrentAccount` | — | ارز و موجودی |
| `getAdsList` | `offset`, `limit` (حداکثر 100), `return_target` | لیست |
| `getAdsById` | `ad_ids`, `return_target` | جزئیات |
| `createAd` | بخش 6 | افزودن |
| `editAd` | `ad_id` + فیلدهای تغییرکرده | ویرایش، توقف، ادامه |
| `submitAdForReview` | `ad_id` | ارسال برای بررسی |
| `deleteAd` | `ad_id` | حذف |
| `increaseAdBudget` | `ad_id`, `amount` | شارژ تبلیغ |
| `decreaseAdBudget` | `ad_id`, `amount` | برگشت بودجه |
| `getAdStats` | `ad_id`, `from_time`, `to_time`, `interval` | آمار تبلیغ |
| `getAccountStats` | `from_time`, `to_time`, `interval` | آمار حساب |
| `getAccountReport` | `year`, `month` | گزارش ماهانه |
| `getAdTransactionsList` | `ad_id`, `offset`, `limit` | تراکنش‌ها |
| `uploadAdPhoto`, `uploadAdVideo`, `uploadWebsitePhoto` | فایل | مدیا |
| `getTargetLanguagesList`, `getTargetTopicsList`, `getTargetCountriesList` | — | کاتالوگ |
| `getTargetLocationsList` | `country_code`, `query`, `offset`, `limit` | شهر و منطقه |
| `getTargetChannel`, `getTargetBot` | `channel_id` / `bot_id` | resolve یوزرنیم |

`editAdStatus` منسوخ است و استفاده نمی‌شود.

### 4.3 مدل `Ad`

`ad_id`, `title`, `text`, `promote_url`, `placement`, `status`, `decline_reason{text, description_html}`, `target`, `photo`, `video`, `website_name`, `website_photo`, `button`, `conversion_event_id`, `additional_info`, `show_userpic`, `impression_frequency`, `currency`, `cpm`, `spent_budget`, `remaining_budget`, `daily_spent_budget`, `daily_budget_limit`, `views`, `clicks`, `opens`, `actions`, `action_type`, `is_paused`, `activate_date`, `deactivate_date`, `schedule`, `created_date`

مدل‌ها فیلد ناشناخته را نادیده بگیرند و `status` ناشناخته را خام نمایش دهند.

### 4.4 دقت پول

| ارز | CPM و بودجه | مبلغ انتقال |
| --- | --- | --- |
| EUR | 2 رقم | 5 رقم |
| TON | 2 رقم | 5 رقم |
| XTR | 0 رقم | 3 رقم |

ورودی کاربر با ارقام فارسی و عربی هم پذیرفته و به انگلیسی تبدیل شود. عدد اضافه‌تر از دقت مجاز **رد** شود، نه گرد.

---

## 5. مشاهده‌ی تبلیغات

### 5.1 لیست (`/ads`)

- هر صفحه 8 تبلیغ، با دکمه برای هر کدام.
- هر ردیف: نشان وضعیت، عنوان، CPM، باقی‌مانده، CTR.
- فیلتر: همه، فعال، متوقف، در بررسی، رد شده.
- مرتب‌سازی: جدیدترین، بیشترین هزینه، بیشترین CTR.
- جستجو با عنوان یا `ad_id`.
- دکمه‌ی refresh.

فیلتر و مرتب‌سازی سمت ربات است: همه‌ی صفحه‌های `getAdsList` با `next_offset` خوانده و 60 ثانیه cache می‌شوند. بعد از هر عمل نوشتنی cache پاک می‌شود.

| وضعیت | معنی | نشان |
| --- | --- | --- |
| `active` | تأیید شده و در حال اجرا | 🟢 |
| `in_review` | در انتظار بررسی | 🟡 |
| `ready_for_review` | هنوز ارسال نشده | ⚪ |
| `declined` | رد شده | 🔴 |
| `on_hold` | نگه داشته شده | ⏸ |
| `stopped` | متوقف | ⏹ |

### 5.2 جزئیات

`getAdsById` با `return_target=true`. نمایش در سه بخش:

1. **محتوا:** عنوان، متن، لینک، دکمه، مدیا، placement
2. **مخاطب و زمان:** target با نام کشور، موضوع و کانال؛ زمان‌بندی؛ تاریخ شروع و پایان؛ frequency
3. **عملکرد و پول:** وضعیت، دلیل رد، CPM، بودجه، هزینه، سقف روزانه، views، clicks، CTR، actions

دکمه‌ها بر اساس وضعیت: ویرایش، توقف/ادامه، بودجه، آمار، تراکنش‌ها، کپی، ارسال برای بررسی، حذف.

`CTR = clicks / views`. اگر views صفر یا clicks خالی است، «—» نمایش داده شود.

### 5.3 آمار

- بازه‌ها: 24 ساعت (interval=300)، 7 روز، 30 روز (interval=86400).
- حداکثر 1000 بازه در هر درخواست.
- خروجی: جمع‌ها، جدول روزانه، فایل CSV (UTF-8 with BOM برای Excel).
- زمان‌ها در API به صورت Unix است؛ نمایش با `TZ` تنظیم‌شده. مرز روز در آمار روزانه UTC است و همین در پیام نوشته شود.

---

## 6. افزودن تبلیغ

### 6.1 مراحل ویزارد (`/new`)

هر مرحله دکمه‌ی «قبلی»، «لغو» و در موارد اختیاری «رد کردن» دارد. پیش‌نویس بعد از هر مرحله در جدول `drafts` ذخیره می‌شود و بعد از restart ادامه پیدا می‌کند.

| # | مرحله | فیلد | قاعده |
| --- | --- | --- | --- |
| 1 | عنوان داخلی | `title` | 1 تا 128 **بایت** UTF-8 (حدود 64 حرف فارسی) |
| 2 | نوع هدف | `target.type` | `channels`, `users`, `bots`, `search` |
| 3 | محل نمایش | `placement` | `channel_post`, `bot_banner`, `search_result`, `video_banner`؛ همیشه ارسال شود |
| 4 | تنظیم هدف | `target` | بخش 6.2 |
| 5 | متن | `text` | 1 تا 160 کاراکتر؛ برای `search` لازم نیست |
| 6 | لینک | `promote_url` | 1 تا 256 کاراکتر |
| 7 | اطلاعات سایت (لینک خارجی) | `website_name`, `website_photo_id`, `button` | نام 1 تا 40 و اجباری |
| 8 | مدیا (اختیاری) | `photo_id` یا `video_id` | فقط `channels` و `users`؛ فقط یکی |
| 9 | CPM | `cpm` | مثبت، طبق دقت ارز، حداکثر `MAX_CPM` |
| 10 | بودجه‌ی اولیه | `initial_budget` | پیش‌فرض 0، حداکثر `MAX_AD_BUDGET` |
| 11 | سقف روزانه | `daily_budget_limit` | 0 یعنی بدون سقف |
| 12 | زمان‌بندی | `schedule`, `activate_date`, `deactivate_date` | بخش 6.3 |
| 13 | تنظیمات اضافه | `impression_frequency` (1 تا 4), `show_userpic`, `additional_info` (تا 64) | اختیاری |
| 14 | پیش‌نمایش و تأیید | — | همه‌ی فیلدها + اثر مالی |

`conversion_event_id` در v1 پشتیبانی نمی‌شود.

### 6.2 انواع target

| نوع | فیلدها و محدودیت |
| --- | --- |
| `channels` | یکی از سه حالت: تا 8 `language_codes`؛ یا موضوع (دقیقاً 1 زبان)؛ یا تا 100 `channel_ids` (بدون زبان و موضوع). `exclude_topic_ids`, `exclude_channel_ids` |
| `users` | `country_codes` تا 8 (همیشه ارسال شود، می‌تواند خالی باشد)؛ `location_ids` تا 20 با دقیقاً 1 کشور؛ زبان تا 8؛ موضوع‌ها؛ `intersect_topics`؛ کانال‌ها؛ `device` (`ios`, `android`, `mobile`, `desktop`)؛ `exclude_political_channels` یا `political_channels_only` |
| `bots` | `bot_ids` تا 100 |
| `search` | `search_queries` تا 10 |

سقف جمع: موضوع included + excluded تا 20 و کانال included + excluded تا 100.

**انتخاب کانال و ربات:** کاربر چند `@username` می‌فرستد. هر کدام با `getTargetChannel` یا `getTargetBot` بررسی می‌شود و خطاها تک‌تک گزارش می‌شوند. آیدی عددی فقط بعد از resolve با یوزرنیم در همان حساب کار می‌کند.

**ترکیب target و placement:** در مرجع کامل مشخص نشده است. ربات ترکیب‌ها را قفل نکند و خطای API را نشان دهد.

### 6.3 زمان‌بندی

- `week_hours_mask`: دقیقاً 7 عدد، از **دوشنبه**؛ بیت n یعنی ساعت n.
- `timezone`: فاصله از UTC به **ثانیه** (تهران = 12600). فقط offsetهای مجاز API.
- `use_viewer_timezone`: فقط برای `users`.
- تاریخ‌ها Unix، در آینده و حداکثر 365 روز.
- اگر `activate_date` یا `deactivate_date` باشد، `is_paused` نادیده گرفته می‌شود. ویزارد این را قبل از تأیید هشدار دهد.
- رابط: دکمه‌های آماده (همیشه، 9 تا 18، 18 تا 24) و انتخاب روز و ساعت.

### 6.4 آپلود مدیا

| نوع | فرمت | حجم | ابعاد |
| --- | --- | --- | --- |
| عکس تبلیغ | JPEG/PNG | تا 5MB | عرض حداقل 640، 16:9 |
| ویدئو | MP4 | تا 20MB | عرض حداقل 640، 16:9، 3 تا 60 ثانیه |
| عکس سایت | JPEG/PNG | تا 1MB | حداقل 150×150 |

- کاربر فایل را به صورت **document** بفرستد تا تلگرام آن را فشرده نکند.
- فرمت از magic bytes و حجم قبل از آپلود بررسی شود.
- فایل در `/tmp` ذخیره و بعد از آپلود پاک شود.
- `photo_id` و `video_id` فقط در همان حساب معتبرند.

### 6.5 رفتار بعد از ساخت

- پیش‌فرض: `is_paused=true` و `initial_budget=0`.
- تبلیغ بدون بودجه خودکار بررسی نمی‌شود. دکمه‌های «شارژ» و «ارسال برای بررسی» نمایش داده شوند.
- تبلیغ دارای بودجه خودکار برای بررسی می‌رود.
- `createAd` با `idempotency_key` ارسال شود.

### 6.6 کپی تبلیغ

`target` و `placement` در پارامترهای `editAd` مرجع نیستند. برای تغییر آن‌ها:

1. `getAdsById` با `return_target=true`
2. تبدیل target خوانده‌شده به شکل ورودی (فقط idها)
3. پر کردن پیش‌نویس ویزارد
4. ساخت تبلیغ جدید
5. پیشنهاد توقف یا حذف تبلیغ قبلی

---

## 7. ویرایش تبلیغ

منوی ویرایش، فیلد به فیلد. فقط فیلدهای تغییرکرده به `editAd` ارسال می‌شوند.

| فیلد | قابل ویرایش | نکته |
| --- | --- | --- |
| `title`, `text`, `promote_url` | بله | همان اعتبارسنجی ساخت |
| `cpm` | بله | سقف `MAX_CPM`؛ دکمه‌های ±10% |
| `photo_id`, `video_id` | بله | مدیای قبلی جایگزین می‌شود |
| `website_name`, `website_photo_id`, `button` | بله | لینک خارجی |
| `impression_frequency`, `show_userpic` | بله | |
| `daily_budget_limit` | بله | 0 = حذف سقف |
| `schedule` | بله | `false` = حذف |
| `activate_date`, `deactivate_date` | بله | |
| `is_paused` | بله | تاریخ‌های شروع و پایان را **پاک می‌کند** |
| `additional_info` | فقط بار اول | بعد از تنظیم قفل است |
| `conversion_event_id` | فقط بار اول | خارج از v1 |
| `target`, `placement` | خیر | از «کپی تبلیغ» استفاده شود |
| بودجه | خیر | متدهای جدا، بخش 9 |

**جریان ویرایش**

1. خواندن تازه‌ی تبلیغ با `getAdsById`.
2. دریافت مقدار جدید و اعتبارسنجی.
3. نمایش «قبل ← بعد».
4. هشدار: **ویرایش تبلیغ دارای بودجه آن را دوباره به بررسی می‌فرستد.**
5. پیش از اجرا، اگر تبلیغ از لحظه‌ی خواندن تغییر کرده (hash فیلدهای قابل ویرایش)، لغو و نمایش دوباره.
6. اجرای `editAd` و نمایش وضعیت جدید.

---

## 8. حذف تبلیغ

حذف چندمرحله‌ای است: تبلیغ باید **حداقل 10 دقیقه غیرفعال** باشد، و برگشت بودجه هم همین شرط را دارد.

```mermaid
stateDiagram-v2
    [*] --> confirmed: تأیید کاربر
    confirmed --> pausing: editAd is_paused=true
    pausing --> waiting: توقف موفق
    waiting --> withdrawing: 11 دقیقه بعد
    withdrawing --> deleting: remaining_budget = 0
    deleting --> done: deleteAd موفق
    waiting --> cancelled: لغو کاربر
    pausing --> failed
    withdrawing --> failed
    deleting --> failed
    done --> [*]
```

**قواعد**

- تأیید دوم: کاربر `ad_id` را تایپ کند.
- پیش‌نمایش: عنوان، وضعیت، بودجه‌ای که برمی‌گردد، زمان تقریبی حذف.
- کار در جدول `deletion_jobs` ذخیره می‌شود و بعد از restart ادامه دارد.
- 11 دقیقه = 10 دقیقه‌ی لازم + حاشیه.
- پیش از `decreaseAdBudget`، `remaining_budget` دوباره خوانده شود. اگر صفر است، این مرحله رد شود.
- هر job یک `idempotency_key` ثابت برای برداشت دارد.
- اگر تبلیغ در زمان انتظار دوباره فعال شد (مثلاً از پنل)، job لغو و اطلاع داده شود.
- `deleteAd` بعد از قطع شبکه خودکار تکرار نمی‌شود؛ ابتدا وجود تبلیغ بررسی شود.
- اگر API خطای «هنوز زود است» داد، با فاصله‌ی افزایشی تا 3 بار دوباره امتحان شود.
- **برداشت ناموفق یعنی حذف ممنوع.**
- حذف گروهی در v1 نیست.

---

## 9. بودجه، توقف و بررسی

| عمل | متد | شرط | تأیید | retry خودکار |
| --- | --- | --- | --- | --- |
| شارژ | `increaseAdBudget` | موجودی حساب کافی، سقف `MAX_AD_BUDGET` | دارد | با همان key |
| برداشت | `decreaseAdBudget` | 10 دقیقه غیرفعال | دارد | با همان key |
| توقف | `editAd(is_paused=true)` | — | دارد | بله |
| ادامه | `editAd(is_paused=false)` | — | دارد | بله |
| ارسال برای بررسی | `submitAdForReview` | `ready_for_review` | دارد | خیر |

سقف‌ها برای **هر عملیات** هستند. علاوه بر آن `MAX_DAILY_TOPUP` جمع شارژهای 24 ساعت اخیر را محدود می‌کند (از `audit_log`).

---

## 10. رابط ربات

### 10.1 دستورها

| دستور | کار | نقش |
| --- | --- | --- |
| `/start` | داشبورد: ارز، موجودی، هزینه، تعداد فعال | همه |
| `/ads` | لیست تبلیغات | همه |
| `/new` | ساخت تبلیغ | admin |
| `/stats` | آمار حساب و CSV | همه |
| `/jobs` | کارهای در انتظار (حذف) | admin |
| `/settings` | زبان، هشدارها | همه |
| `/cancel` | لغو مرحله‌ی فعلی | همه |
| `/help` | راهنما | همه |

ویرایش، حذف و بودجه از صفحه‌ی جزئیات انجام می‌شوند.

### 10.2 `callback_data`

سقف تلگرام 64 بایت است. قالب کوتاه:

```text
ad:v:<ad_id>             # view
ad:e:<ad_id>:<field>     # edit field
ad:d:<ad_id>             # delete
ls:<filter>:<sort>:<page>
ok:<action_id>           # confirm
no:<action_id>           # cancel
```

داده‌ی حجیم در دیتابیس می‌ماند. هر callback دوباره نقش کاربر را بررسی می‌کند.

### 10.3 قواعد نمایش

- متن‌های کاربر و API قبل از `parse_mode=HTML` escape شوند.
- `decline_reason.description_html` خام ارسال نشود؛ فقط تگ‌های مجاز تلگرام.
- پیام قبلی edit شود تا چت شلوغ نشود.
- لینک‌ها، آیدی‌ها و اعداد با `<code>` نمایش داده شوند تا در متن فارسی جابه‌جا نشوند.

---

## 11. دیتابیس

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE users (
  user_id     INTEGER PRIMARY KEY,
  lang        TEXT NOT NULL DEFAULT 'fa',
  alerts_on   INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE drafts (
  user_id     INTEGER PRIMARY KEY,
  step        TEXT NOT NULL,
  data_json   TEXT NOT NULL,
  updated_at  INTEGER NOT NULL
);

CREATE TABLE pending_actions (
  id              TEXT PRIMARY KEY,
  user_id         INTEGER NOT NULL,
  kind            TEXT NOT NULL,
  ad_id           INTEGER,
  payload_json    TEXT NOT NULL,
  idempotency_key TEXT,
  status          TEXT NOT NULL CHECK (status IN
                  ('pending','executing','done','failed','unknown','expired','cancelled')),
  error_code      TEXT,
  created_at      INTEGER NOT NULL,
  expires_at      INTEGER NOT NULL
);

CREATE TABLE deletion_jobs (
  id              TEXT PRIMARY KEY,
  user_id         INTEGER NOT NULL,
  ad_id           INTEGER NOT NULL,
  state           TEXT NOT NULL,
  run_after       INTEGER NOT NULL,
  attempts        INTEGER NOT NULL DEFAULT 0,
  idempotency_key TEXT NOT NULL,
  error_code      TEXT,
  created_at      INTEGER NOT NULL
);

CREATE UNIQUE INDEX one_open_delete ON deletion_jobs(ad_id)
  WHERE state NOT IN ('done','failed','cancelled');

CREATE TABLE audit_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          INTEGER NOT NULL,
  user_id     INTEGER NOT NULL,
  action      TEXT NOT NULL,
  ad_id       INTEGER,
  amount      TEXT,
  result      TEXT NOT NULL,
  detail_json TEXT
);

CREATE TABLE ad_snapshots (
  ad_id            INTEGER PRIMARY KEY,
  status           TEXT NOT NULL,
  remaining_budget TEXT,
  last_alert       TEXT,
  seen_at          INTEGER NOT NULL
);

CREATE TABLE targeting_presets (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL UNIQUE,
  target_json TEXT NOT NULL
);
```

Migrationها با `PRAGMA user_version` مدیریت شوند.

---

## 12. خطا، retry و idempotency

### 12.1 idempotency

متدهای دارای `idempotency_key` که این پروژه استفاده می‌کند: `createAd`, `increaseAdBudget`, `decreaseAdBudget`.

- کلید قبل از ارسال در دیتابیس ذخیره شود (حداکثر 128 کاراکتر).
- سرور کلید را 24 ساعت نگه می‌دارد.
- استفاده‌ی دوباره با پارامتر متفاوت: `IDEMPOTENT_PARAM_MISMATCH`.

### 12.2 سیاست retry

| نوع فراخوانی | خطای شبکه یا 5xx |
| --- | --- |
| همه‌ی `get*` | retry |
| `editAd` | retry |
| `createAd` و متدهای بودجه | retry با همان key |
| `deleteAd`, `submitAdForReview`, uploads | **بدون retry**؛ بررسی وضعیت |

- حداکثر 3 بار، backoff نمایی با jitter.
- HTTP 429 یا `FLOOD_WAIT_<n>`: صبر به همان اندازه. rate limit رسمی منتشر نشده است.
- درخواست‌های نوشتنی ترتیبی؛ خواندن با `Semaphore(3)`.

### 12.3 وضعیت `unknown`

اگر پاسخ نرسید، action به `unknown` می‌رود. در startup و دوره‌ای:

- دارای key و کمتر از 24 ساعت: ارسال دوباره با همان key.
- در غیر این صورت: خواندن وضعیت تبلیغ و تراکنش‌ها، سپس اطلاع به admin. تکرار کورکورانه ممنوع.
- action مانده در `executing` بعد از restart هم `unknown` حساب شود.

### 12.4 خطاها

| کد | پیام به کاربر |
| --- | --- |
| `ACCESS_TOKEN_REQUIRED`, `ACCESS_TOKEN_INVALID` | توکن نامعتبر است؛ توکن جدید بسازید |
| `NOT_ENOUGH_BUDGET` | موجودی کافی نیست |
| `CHANNEL_ID_UNKNOWN`, `BOT_ID_UNKNOWN` | یوزرنیم با @ بفرستید |
| `ACCESS_DENIED`, `*_DISABLED` | این قابلیت برای حساب فعال نیست |
| `IDEMPOTENT_REQUEST_IN_PROGRESS` | در حال انجام است |
| `*_INVALID`, `*_REQUIRED`, `*_TOO_LONG` | نام فیلد + برگشت به همان مرحله |
| سایر | کد خام خطا |

---

## 13. کارهای زمان‌بندی‌شده

| job | فاصله | کار |
| --- | --- | --- |
| `watch_ads` | 5 دقیقه | تغییر وضعیت (تأیید/رد)، کمبود بودجه |
| `delete_runner` | 1 دقیقه | اجرای `deletion_jobs` سررسیدشده |
| `reconcile` | 10 دقیقه + startup | actionهای `unknown` |
| `daily_report` | روزانه 09:00 | هزینه، views، clicks دیروز |
| `cleanup` | روزانه | draft و pending منقضی، `/tmp` |
| `heartbeat` | 30 ثانیه | فایل `/tmp/heartbeat` برای healthcheck |

هشدار فقط هنگام **تغییر** ارسال شود (`ad_snapshots.last_alert`).

---

## 14. امنیت

- `ADMIN_IDS` خالی یعنی ربات اجرا نشود.
- فقط چت خصوصی. کاربر ناشناس پاسخی نگیرد.
- `READ_ONLY=true` پیش‌فرض؛ همه‌ی متدهای نوشتنی در `services.actions` بلاک شوند.
- دکمه‌ی تأیید: یک‌بارمصرف، وابسته به همان کاربر، انقضای 5 دقیقه.
- توکن‌ها فقط در `.env` (مجوز `600`). از لاگ فیلتر شوند، از جمله URLهای Bot API که توکن ربات دارند.
- container غیر root، filesystem فقط‌خواندنی، `cap_drop: ALL`.
- `gitleaks` و `pip-audit` در CI.
- `SECURITY.md`: روش گزارش آسیب‌پذیری و باطل کردن توکن.

---

## 15. تنظیمات و Docker

### 15.1 `.env.example`

```bash
BOT_TOKEN=
TELEGRAM_ADS_TOKEN=
ADMIN_IDS=
VIEWER_IDS=
READ_ONLY=true
MAX_CPM=5
MAX_AD_BUDGET=50
MAX_DAILY_TOPUP=100
LOW_BUDGET_ALERT=5
DEFAULT_LANG=fa
TZ=Asia/Tehran
PROXY_URL=
LOG_LEVEL=INFO
```

اعداد بودجه به ارز حساب هستند؛ قبل از خاموش کردن `READ_ONLY` بررسی شوند.

### 15.2 `Dockerfile`

```dockerfile
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
 && useradd -r -u 10001 app \
 && mkdir /data && chown app /data
USER app
CMD ["python", "-m", "adsbot"]
```

### 15.3 `compose.yaml`

```yaml
services:
  bot:
    build: .
    restart: unless-stopped
    env_file: .env
    environment:
      DB_PATH: /data/adsbot.db
    volumes:
      - adsbot-data:/data
    read_only: true
    tmpfs:
      - /tmp:size=64m
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true
    healthcheck:
      test: ["CMD", "python", "-m", "adsbot.healthcheck"]
      interval: 60s
      timeout: 10s
      retries: 3
    logging:
      options:
        max-size: "10m"
        max-file: "3"

volumes:
  adsbot-data:
```

### 15.4 نصب و نگهداری

```bash
git clone <repo-url> telegram-ads-bot && cd telegram-ads-bot
cp .env.example .env && chmod 600 .env && nano .env
docker compose up -d --build
docker compose logs -f bot
```

```bash
# backup
docker compose exec bot python -m adsbot.backup /data/backup.db
docker compose cp bot:/data/backup.db ./backup.db

# update
git pull && docker compose up -d --build
```

`PROXY_URL` برای هر دو مسیر Bot API و Ads API استفاده شود.

---

## 16. تست و CI

| سطح | موضوع |
| --- | --- |
| unit | `Money`، محدودیت target، schedule mask، callback_data، اعتبارسنجی |
| client | `respx`: هر متد، `ok:false` با HTTP 200، 429، timeout |
| service | READ_ONLY، سقف‌ها، دوبار تأیید، `unknown`، ادامه‌ی حذف بعد از restart |
| bot | ویزارد کامل، دسترسی viewer و ناشناس |
| docker | build، healthcheck، نوشتن در volume |

**سناریوهای اجباری**

1. دو بار زدن تأیید شارژ ← یک تراکنش.
2. timeout بعد از `createAd` ← یک تبلیغ.
3. restart وسط انتظار حذف ← ادامه‌ی کار.
4. برداشت ناموفق ← `deleteAd` صدا نشود.
5. `READ_ONLY=true` ← هیچ درخواست نوشتنی خارج نشود.
6. توکن در هیچ لاگی دیده نشود.

CI روی هر PR: `ruff`، `mypy`، `pytest --cov` (حداقل 80%)، `docker build`، `gitleaks`، `pip-audit`. با tag `v*` ایمیج در GHCR منتشر شود.

---

## 17. فازهای اجرا

### فاز 0: بررسی API
- [ ] گرفتن توکن از `ads.telegram.org/account/api`
- [ ] تطبیق بخش 4 تا 9 با مستندات رسمی
- [ ] ثبت پاسخ واقعی `getCurrentAccount` و `getAdsList` به عنوان fixture (بدون اطلاعات حساس)

**پذیرش:** موجودی و ارز با اسکریپت چاپ شود.

### فاز 1: اسکلت
- [ ] ساختار پروژه، config، لاگ، migration
- [ ] `Dockerfile`، `compose.yaml`، healthcheck
- [ ] نقش‌ها و i18n، `/start`

**پذیرش:** `docker compose up -d` سالم؛ کاربر ناشناس جوابی نگیرد.

### فاز 2: مشاهده
- [ ] کلاینت خواندنی، مدل‌ها، خطاها
- [ ] لیست، فیلتر، جزئیات، آمار، CSV

**پذیرش:** اعداد با پنل رسمی یکی باشد.

### فاز 3: هسته‌ی نوشتن
- [ ] `services.actions`، تأیید، idempotency، audit، سقف‌ها
- [ ] توقف، ادامه، بودجه، ارسال برای بررسی

**پذیرش:** سناریوهای 1 و 5 پاس شوند.

### فاز 4: افزودن
- [ ] ویزارد با `drafts`، چهار نوع target، کاتالوگ
- [ ] آپلود مدیا، زمان‌بندی، کپی تبلیغ

**پذیرش:** هر نوع target یک تبلیغ متوقف با بودجه‌ی صفر بسازد؛ سناریوی 2 پاس شود.

### فاز 5: ویرایش و حذف
- [ ] ویرایش فیلد به فیلد با «قبل ← بعد»
- [ ] حذف چندمرحله‌ای و `/jobs`

**پذیرش:** سناریوهای 3 و 4 پاس شوند.

### فاز 6: هشدار و انتشار
- [ ] `watch_ads`، گزارش روزانه، reconcile
- [ ] README دو زبانه، `SECURITY.md`، CI، GHCR، tag `v1.0.0`

**پذیرش:** نصب توسط فرد دیگر فقط با README.

---

## 18. ریسک‌ها و موارد نامشخص

| مورد | اقدام |
| --- | --- |
| حساب تب API ندارد | قبل از کدنویسی بررسی شود |
| تغییر API | مدل‌های منعطف؛ لایه‌ی جدا |
| ترکیب مجاز target/placement | در فاز 0 آزمایش شود |
| حداقل CPM متدی ندارد | خطای API نمایش داده شود |
| کدهای کامل خطا منتشر نشده | کد خام لاگ شود |
| `getAdsById` برای تبلیغ حذف‌شده چه برمی‌گرداند | در فاز 5 بررسی شود |
| «غیرفعال» برای حذف دقیقاً کدام وضعیت است | در فاز 5 بررسی شود |
| دسترسی از ایران | `PROXY_URL` |
| تبلیغ رد می‌شود | قبل از انتشار تبلیغ، Ad Policies خوانده شود |

---

## 19. پرامپت اجرا برای Codex

```text
Read plan.md fully before writing code.
Implement it phase by phase (section 17). Start with phase 1 only, then stop and report.

Hard rules:
- Verify API method names and fields against https://ads.telegram.org/docs/api.
  If it is unreachable, use section 4 of plan.md and list every assumption. Never invent fields.
- Keep the layer rules in section 2.2.
- All write calls go through services.actions (confirm, idempotency, caps, audit).
- Use Decimal for money. Never log tokens.
- Tests use mocked HTTP only. Never call the real Ads API from tests.
- A phase is done only when ruff, mypy, pytest pass and its acceptance criteria are met.
```
