#!/usr/bin/env bash

set -euo pipefail

project_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$project_root"

if [[ -e .env ]]; then
  printf 'فایل .env از قبل وجود دارد؛ برای جلوگیری از بازنویسی آن، اسکریپت متوقف شد.\n' >&2
  exit 1
fi

printf 'توکن ربات را از @BotFather وارد کنید: '
IFS= read -r -s bot_token
printf '\n'
if [[ -z "$bot_token" || "$bot_token" =~ [[:space:]] ]]; then
  printf 'توکن خالی یا دارای فاصله است.\n' >&2
  exit 1
fi

printf 'توکن Telegram Ads (اختیاری، برای اتصال حساب): '
IFS= read -r -s ads_token
printf '\n'
if [[ "$ads_token" =~ [[:space:]] ]]; then
  printf 'توکن Ads نباید فاصله داشته باشد.\n' >&2
  exit 1
fi

printf 'شناسهٔ عددی ادمین‌ها را با کاما جدا کنید: '
IFS= read -r admin_ids
if [[ ! "$admin_ids" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
  printf 'ADMIN_IDS باید یک یا چند شناسهٔ عددی و جداشده با کاما باشد.\n' >&2
  exit 1
fi
IFS=',' read -r -a admin_id_list <<< "$admin_ids"
for admin_id in "${admin_id_list[@]}"; do
  if [[ "$admin_id" =~ ^0+$ ]]; then
    printf 'شناسهٔ ادمین باید بزرگ‌تر از صفر باشد.\n' >&2
    exit 1
  fi
done

printf 'شناسهٔ viewerها (اختیاری، با کاما جدا کنید): '
IFS= read -r viewer_ids
if [[ -n "$viewer_ids" && ! "$viewer_ids" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
  printf 'VIEWER_IDS باید خالی یا شامل شناسه‌های عددی و جداشده با کاما باشد.\n' >&2
  exit 1
fi
if [[ -n "$viewer_ids" ]]; then
  IFS=',' read -r -a viewer_id_list <<< "$viewer_ids"
  for viewer_id in "${viewer_id_list[@]}"; do
    if [[ "$viewer_id" =~ ^0+$ ]]; then
      printf 'شناسهٔ viewer باید بزرگ‌تر از صفر باشد.\n' >&2
      exit 1
    fi
  done
fi

umask 077
{
  printf 'BOT_TOKEN=%s\n' "$bot_token"
  printf 'TELEGRAM_ADS_TOKEN=%s\n' "$ads_token"
  printf 'ADMIN_IDS=%s\n' "$admin_ids"
  printf 'VIEWER_IDS=%s\n' "$viewer_ids"
  printf 'READ_ONLY=true\n'
  printf 'MAX_CPM=5\n'
  printf 'MAX_AD_BUDGET=50\n'
  printf 'MAX_DAILY_TOPUP=100\n'
  printf 'LOW_BUDGET_ALERT=5\n'
  printf 'DEFAULT_LANG=fa\n'
  printf 'TZ=Asia/Tehran\n'
  printf 'PROXY_URL=\n'
  printf 'DB_PATH=/data/adsbot.db\n'
  printf 'LOG_LEVEL=INFO\n'
} > .env
chmod 600 .env
unset bot_token ads_token admin_ids admin_id_list viewer_ids viewer_id_list

printf 'فایل .env با دسترسی محدود ساخته شد.\n'

