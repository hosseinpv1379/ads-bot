# Open-source Telegram Ads manager bot

[فارسی](README.md)

A private Persian/English Telegram bot for viewing and managing Telegram Ads. It stores
local state in SQLite and runs in Docker.

## API status

The supplied saved official API documentation has been used to check the HTTP contract
and upload methods. Live behavior has not yet been verified against a test account.
Remaining assumptions are listed in [docs/API_ASSUMPTIONS.md](docs/API_ASSUMPTIONS.md).
The saved HTML can include account-specific page data, so it is excluded from Git and
the Docker build context.

`READ_ONLY=true` is the default. Keep it enabled until the integration has been checked
against a test account. The repository contains no real account fixtures or tokens.

## Features

- Admin and viewer roles; private chats only; unknown users receive no reply
- `/start` dashboard with balance, spend, and active-ad count
- `/ads` search, filtering, sorting, pagination, and ad details
- Per-ad stats and UTF-8 BOM CSV for 24 hours, 7 days, or 30 days, and transaction listing
- `/stats` for 24 hours, 7 days, or 30 days, with Excel-friendly UTF-8 BOM CSV
- `/new` draft wizard for four target types, custom schedules, money validation, and confirmation
- Copy an ad into a paused, zero-budget draft
- Pause, resume, field-level edits, budget changes, review submission, and delayed deletion
- Audit log, idempotency keys, spend caps, stale-ad checks, and safe recovery of unknown actions
- Budget and status alerts, daily reports, and persistent background jobs
- Non-root Docker image, read-only filesystem, persistent SQLite volume, and healthcheck

The media wizard accepts documents and validates photos and videos locally. Upload field
names and response shapes were checked against the supplied saved official documentation;
live account validation is still required. Audience selection includes interactive language,
country and topic catalogs, location search, and username resolution. The weekly schedule
can be selected using day and hour buttons.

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
at least 10 minutes. The pause record must identify the same account; older records without an account ID do not authorize a manual withdrawal. Deletion pauses the ad, waits 11 minutes, returns remaining budget,
and only deletes after a successful withdrawal. Automatic retries stop five minutes before the 24-hour idempotency window ends, and uncertain outcomes require review.

Each action, creation or edit draft, and deletion job is bound to the account ID recorded at creation. Review and discard old drafts without an account ID before starting again. After switching accounts, unknown actions are not replayed and deletion jobs are held for manual review. Legacy jobs without a recorded account ID also require manual review. Rotating a token for the same account does not trigger this restriction.

If the initiating administrator is removed from `ADMIN_IDS`, their unknown operations are not replayed and deletion jobs are held for review. After reviewing the situation, restore the original administrator to resume the job.

## Development

```sh
uv run --locked ruff check .
uv run --locked mypy src
uv run --locked pytest --cov=adsbot.domain --cov=adsbot.ads_api --cov-fail-under=80
```

HTTP tests use mocks only. CI also runs dependency and secret scans and builds the Docker
image.
