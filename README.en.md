# Open-source Telegram Ads manager bot

[فارسی](README.md)

A private Persian/English Telegram bot for viewing and managing Telegram Ads. It stores
local state in SQLite and runs in Docker.

## API status

The official `https://ads.telegram.org/docs/api` URL redirects to the public Ads page,
and `/account/api` redirects to account sign-in. The current HTTP contract follows section 4 of `plan.md` and the
unofficial [TeleAd](https://github.com/Elimeshi1/TeleAd) guide. TeleAd is not an official
Telegram source and is not an application dependency. Unverified assumptions are listed
in [docs/API_ASSUMPTIONS.md](docs/API_ASSUMPTIONS.md).

`READ_ONLY=true` is the default. Keep it enabled until the method names and fields have
been checked against official documentation and a test account. The repository contains
no real account fixtures or tokens.

## Features

- Admin and viewer roles; private chats only; unknown users receive no reply
- `/start` dashboard with balance, spend, and active-ad count
- `/ads` search, filtering, sorting, pagination, and ad details
- Per-ad stats and transaction listing
- `/stats` for 24 hours, 7 days, or 30 days, with Excel-friendly UTF-8 BOM CSV
- `/new` draft wizard for four target types, custom schedules, money validation, and confirmation
- Copy an ad into a paused, zero-budget draft
- Pause, resume, field-level edits, budget changes, review submission, and delayed deletion
- Audit log, idempotency keys, spend caps, stale-ad checks, and safe recovery of unknown actions
- Budget and status alerts, daily reports, and persistent background jobs
- Non-root Docker image, read-only filesystem, persistent SQLite volume, and healthcheck

The media wizard, document-based file intake, and local photo/video validation are
implemented. The multipart field and upload response shape remain assumptions; keep the
default `READ_ONLY=true` until the official Telegram Ads reference is available and these
endpoints can be checked. Interactive target catalogs are not implemented yet. Target
details in the creation wizard are entered as JSON; `@channel` and `@bot` values are
resolved before the draft is prepared.

## Run with Docker

Requirements: Docker Engine, Docker Compose, a bot token from `@BotFather`, and numeric
Telegram user IDs for admins. An Ads token is needed to read the Ads account.

```sh
./scripts/configure-env.sh
docker compose up -d --build
docker compose logs -f bot
```

The setup script writes `.env` with mode `0600`. `ADMIN_IDS` is required; `VIEWER_IDS` is
optional. A user ID cannot appear in both lists. `docker compose down` stops the bot while
keeping its named data volume. Removing that volume deletes the database.

To make a WAL-safe backup and copy it to the host:

```sh
docker compose exec bot python -m adsbot.backup /data/backup.db
docker compose cp bot:/data/backup.db ./backup.db
```

## Run locally

Python 3.12 and `uv` 0.13.14 are required to install the exact versions in `uv.lock`.

```sh
python3.12 -m pip install uv==0.13.14
uv sync --locked --extra dev
./scripts/configure-env.sh
```

Set `DB_PATH=./data/adsbot.db` in `.env`, then run `uv run --locked python -m adsbot`.

## Configuration

`BOT_TOKEN` and `ADMIN_IDS` are required. Optional values include `TELEGRAM_ADS_TOKEN`,
`VIEWER_IDS`, `READ_ONLY`, `MAX_CPM`, `MAX_AD_BUDGET`, `MAX_DAILY_TOPUP`,
`LOW_BUDGET_ALERT`, `DEFAULT_LANG`, `TZ`, `PROXY_URL`, `DB_PATH`, and `LOG_LEVEL`.

When `READ_ONLY=true`, the bot can read account pages and reports, while all Ads write
actions are blocked. Manual budget withdrawals require the bot to have paused the ad for
at least 10 minutes. Deletion pauses the ad, waits 11 minutes, returns remaining budget,
and only deletes after a successful withdrawal.

## Development

```sh
uv run --locked ruff check .
uv run --locked mypy src
uv run --locked pytest --cov=adsbot.domain --cov=adsbot.ads_api --cov-fail-under=80
```

HTTP tests use mocks only. CI also runs dependency and secret scans and builds the Docker
image.
