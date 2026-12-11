"""تأیید یک‌بارمصرف، سقف‌ها و ثبت audit برای همهٔ تغییرات Ads."""

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from adsbot.ads_api import AdsApiClient, AdsApiError, AdsApiUnavailable
from adsbot.config import Settings
from adsbot.db.store import connect
from adsbot.domain.enums import UserRole
from adsbot.domain.media import MediaKind
from adsbot.domain.models import Ad
from adsbot.domain.money import validate_money


class ActionRejected(RuntimeError):
    """درخواست تغییر به علت نقش، وضعیت یا سقف‌ها رد شد."""


class ActionExpired(ActionRejected):
    pass


class ActionAlreadyHandled(ActionRejected):
    pass


class ActionService:
    def __init__(self, settings: Settings, client: AdsApiClient) -> None:
        self.settings = settings
        self.client = client

    async def prepare(
        self,
        *,
        user_id: int,
        role: UserRole,
        kind: str,
        ad: Ad | None = None,
        amount: Decimal | None = None,
    ) -> str:
        self._require_writes(role)
        if kind not in {"pause", "resume", "increase_budget", "decrease_budget", "submit_review"}:
            raise ActionRejected("ACTION_UNSUPPORTED")
        if ad is None:
            raise ActionRejected("AD_REQUIRED")
        payload: dict[str, Any] = {
            "ad_id": ad.ad_id,
            "expected_status": ad.status,
            "expected_is_paused": ad.is_paused,
        }
        idempotency_key: str | None = None
        if kind in {"pause", "resume"}:
            if (kind == "pause" and ad.is_paused is True) or (
                kind == "resume" and ad.is_paused is False
            ):
                raise ActionRejected("ALREADY_IN_STATE")
        elif kind in {"increase_budget", "decrease_budget"}:
            if amount is None or ad.currency is None:
                raise ActionRejected("AMOUNT_REQUIRED")
            validate_money(amount, ad.currency, "transfer")
            if amount > self.settings.max_ad_budget:
                raise ActionRejected("MAX_AD_BUDGET")
            payload["amount"] = _decimal_text(amount)
            idempotency_key = str(uuid.uuid4())
            if kind == "increase_budget":
                if amount > self.settings.max_daily_topup:
                    raise ActionRejected("MAX_DAILY_TOPUP")
                account = await self.client.get_current_account()
                balance = account.get("remaining_budget") if isinstance(account, dict) else None
                if balance is not None and Decimal(str(balance)) < amount:
                    raise ActionRejected("NOT_ENOUGH_BUDGET")
            else:
                if ad.is_paused is not True and ad.status != "stopped":
                    raise ActionRejected("AD_MUST_BE_INACTIVE")
                if ad.remaining_budget is not None and amount > ad.remaining_budget:
                    raise ActionRejected("AMOUNT_EXCEEDS_AD_BUDGET")
        elif kind == "submit_review" and ad.status != "ready_for_review":
            raise ActionRejected("AD_NOT_READY_FOR_REVIEW")

        action_id = uuid.uuid4().hex[:32]
        now = int(time.time())
        async with connect(self.settings.database_path) as db:
            if kind == "increase_budget":
                total = await _recent_topups(db, now - 86400)
                if total + (amount or Decimal(0)) > self.settings.max_daily_topup:
                    raise ActionRejected("MAX_DAILY_TOPUP")
            elif kind == "decrease_budget":
                cursor = await db.execute(
                    "SELECT MAX(at) AS paused_at FROM audit_log "
                    "WHERE ad_id=? AND action='pause' AND result='done'",
                    (ad.ad_id,),
                )
                row = await cursor.fetchone()
                paused_at = int(row["paused_at"]) if row and row["paused_at"] is not None else 0
                if paused_at == 0 or now - paused_at < 600:
                    raise ActionRejected("AD_NOT_INACTIVE_LONG_ENOUGH")
            await db.execute(
                "INSERT INTO pending_actions "
                "(id,user_id,kind,ad_id,payload_json,idempotency_key,status,created_at,expires_at) "
                "VALUES (?,?,?,?,?,?, 'pending', ?,?)",
                (
                    action_id,
                    user_id,
                    kind,
                    ad.ad_id,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    idempotency_key,
                    now,
                    now + 300,
                ),
            )
            await db.commit()
        return action_id

    async def prepare_create(
        self, *, user_id: int, role: UserRole, params: dict[str, Any], currency: str
    ) -> str:
        self._require_writes(role)
        title = str(params.get("title", ""))
        placement = params.get("placement")
        target = params.get("target")
        promote_url = str(params.get("promote_url", ""))
        parsed_url = urlsplit(promote_url)
        target_type = target.get("type") if isinstance(target, dict) else None
        if not title or len(title.encode("utf-8")) > 128:
            raise ActionRejected("TITLE_INVALID")
        if placement not in {"channel_post", "bot_banner", "search_result", "video_banner"}:
            raise ActionRejected("PLACEMENT_INVALID")
        if target_type not in {"channels", "users", "bots", "search"}:
            raise ActionRejected("TARGET_INVALID")
        if (
            not promote_url
            or len(promote_url) > 256
            or parsed_url.scheme not in {"http", "https"}
            or not parsed_url.netloc
        ):
            raise ActionRejected("URL_INVALID")
        text = params.get("text")
        if target_type != "search" and (not isinstance(text, str) or not text or len(text) > 160):
            raise ActionRejected("TEXT_INVALID")
        website_name = params.get("website_name")
        if website_name is not None and (
            not isinstance(website_name, str) or not 1 <= len(website_name) <= 40
        ):
            raise ActionRejected("WEBSITE_NAME_INVALID")
        if (
            (parsed_url.hostname or "").lower() not in {"t.me", "telegram.me", "www.t.me"}
            and not website_name
        ):
            raise ActionRejected("WEBSITE_NAME_REQUIRED")
        if params.get("photo_id") and params.get("video_id"):
            raise ActionRejected("MEDIA_CONFLICT")
        if (params.get("photo_id") or params.get("video_id")) and target_type not in {
            "channels",
            "users",
        }:
            raise ActionRejected("MEDIA_TARGET_INVALID")
        try:
            cpm = Decimal(str(params["cpm"]))
            initial_budget = Decimal(str(params.get("initial_budget", "0")))
            validate_money(cpm, currency, "cpm")
            validate_money(initial_budget, currency, "budget", allow_zero=True)
        except (KeyError, ValueError, ArithmeticError) as error:
            raise ActionRejected("CREATE_AMOUNT_INVALID") from error
        if cpm > self.settings.max_cpm:
            raise ActionRejected("MAX_CPM")
        if initial_budget > self.settings.max_ad_budget:
            raise ActionRejected("MAX_AD_BUDGET")
        if initial_budget > self.settings.max_daily_topup:
            raise ActionRejected("MAX_DAILY_TOPUP")
        if initial_budget > 0:
            account = await self.client.get_current_account()
            balance = account.get("remaining_budget") if isinstance(account, dict) else None
            if balance is not None and Decimal(str(balance)) < initial_budget:
                raise ActionRejected("NOT_ENOUGH_BUDGET")

        action_id = uuid.uuid4().hex[:32]
        idempotency_key = str(uuid.uuid4())
        now = int(time.time())
        params = _json_ready(params)
        async with connect(self.settings.database_path) as db:
            if initial_budget > 0:
                total = await _recent_topups(db, now - 86400)
                if total + initial_budget > self.settings.max_daily_topup:
                    raise ActionRejected("MAX_DAILY_TOPUP")
            payload = {
                "params": params,
                "amount": _decimal_text(initial_budget),
                "currency": currency,
            }
            await db.execute(
                "INSERT INTO pending_actions "
                "(id,user_id,kind,ad_id,payload_json,idempotency_key,status,created_at,expires_at) "
                "VALUES (?,?, 'create_ad',NULL,?,?, 'pending', ?,?)",
                (
                    action_id,
                    user_id,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    idempotency_key,
                    now,
                    now + 300,
                ),
            )
            await db.commit()
        return action_id

    async def prepare_edit(
        self,
        *,
        user_id: int,
        role: UserRole,
        ad: Ad,
        changes: dict[str, Any],
        expected_hash: str | None = None,
    ) -> str:
        self._require_writes(role)
        allowed = {
            "title",
            "text",
            "promote_url",
            "cpm",
            "photo_id",
            "video_id",
            "website_name",
            "website_photo_id",
            "button",
            "impression_frequency",
            "show_userpic",
            "daily_budget_limit",
            "schedule",
            "activate_date",
            "deactivate_date",
            "additional_info",
        }
        if not changes or set(changes) - allowed:
            raise ActionRejected("EDIT_FIELD_UNSUPPORTED")
        if "title" in changes and (
            not changes["title"] or len(str(changes["title"]).encode("utf-8")) > 128
        ):
            raise ActionRejected("TITLE_INVALID")
        if "text" in changes and (not changes["text"] or len(str(changes["text"])) > 160):
            raise ActionRejected("TEXT_INVALID")
        if "promote_url" in changes and (
            not changes["promote_url"] or len(str(changes["promote_url"])) > 256
        ):
            raise ActionRejected("URL_INVALID")
        if "cpm" in changes:
            if ad.currency is None:
                raise ActionRejected("CURRENCY_UNKNOWN")
            amount = Decimal(str(changes["cpm"]))
            validate_money(amount, ad.currency, "cpm")
            if amount > self.settings.max_cpm:
                raise ActionRejected("MAX_CPM")
            changes["cpm"] = _decimal_text(amount)
        if "daily_budget_limit" in changes:
            if ad.currency is None:
                raise ActionRejected("CURRENCY_UNKNOWN")
            amount = Decimal(str(changes["daily_budget_limit"]))
            validate_money(amount, ad.currency, "budget", allow_zero=True)
            if amount > self.settings.max_ad_budget:
                raise ActionRejected("MAX_AD_BUDGET")
            changes["daily_budget_limit"] = _decimal_text(amount)
        if "impression_frequency" in changes and not 1 <= int(changes["impression_frequency"]) <= 4:
            raise ActionRejected("IMPRESSION_FREQUENCY_INVALID")
        if "show_userpic" in changes and not isinstance(changes["show_userpic"], bool):
            raise ActionRejected("BOOLEAN_INVALID")
        if "additional_info" in changes:
            value = str(changes["additional_info"])
            if len(value) > 64:
                raise ActionRejected("ADDITIONAL_INFO_TOO_LONG")
            if ad.additional_info:
                raise ActionRejected("ADDITIONAL_INFO_LOCKED")
        if (
            "schedule" in changes
            and changes["schedule"] is not False
            and not isinstance(changes["schedule"], dict)
        ):
            raise ActionRejected("SCHEDULE_INVALID")

        current_hash = editable_hash(ad)
        if expected_hash is not None and current_hash != expected_hash:
            raise ActionRejected("AD_CHANGED")
        payload = {
            "ad_id": ad.ad_id,
            "changes": _json_ready(changes),
            "expected_hash": expected_hash or current_hash,
        }
        action_id = uuid.uuid4().hex[:32]
        now = int(time.time())
        async with connect(self.settings.database_path) as db:
            await db.execute(
                "INSERT INTO pending_actions "
                "(id,user_id,kind,ad_id,payload_json,idempotency_key,status,created_at,expires_at) "
                "VALUES (?,?,?,?,?,NULL,'pending',?,?)",
                (
                    action_id,
                    user_id,
                    "edit_ad",
                    ad.ad_id,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    now,
                    now + 300,
                ),
            )
            await db.commit()
        return action_id

    async def upload_media(
        self,
        *,
        user_id: int,
        role: UserRole,
        media_kind: MediaKind,
        filename: str,
        data: bytes,
        mime_type: str,
    ) -> str:
        """ارسال مدیای انتخاب‌شده توسط مدیر؛ uploadها retry خودکار ندارند."""

        self._require_writes(role)
        method, result_key = {
            "photo": ("uploadAdPhoto", "photo_id"),
            "video": ("uploadAdVideo", "video_id"),
            "website_photo": ("uploadWebsitePhoto", "website_photo_id"),
        }[media_kind]
        audit_action = f"upload_{media_kind}"
        try:
            result = await self.client.call(
                method,
                multipart={"file": (filename, data, mime_type)},
                retry=False,
            )
        except AdsApiUnavailable:
            await self._audit(user_id, audit_action, None, "unknown", None, "NETWORK_ERROR")
            raise
        except AdsApiError as error:
            await self._audit(user_id, audit_action, None, "failed", None, error.code)
            raise
        returned_id = result.get(result_key) if isinstance(result, Mapping) else None
        if isinstance(returned_id, bool) or not isinstance(returned_id, (int, str)):
            await self._audit(
                user_id, audit_action, None, "failed", None, "UPLOAD_RESPONSE_INVALID"
            )
            raise AdsApiError("UPLOAD_RESPONSE_INVALID")
        media_id = str(returned_id)
        if not media_id.strip():
            await self._audit(
                user_id, audit_action, None, "failed", None, "UPLOAD_RESPONSE_INVALID"
            )
            raise AdsApiError("UPLOAD_RESPONSE_INVALID")
        await self._audit(user_id, audit_action, None, "done", None, None)
        return media_id

    async def confirm_delete(
        self, *, user_id: int, role: UserRole, ad: Ad, typed_ad_id: str
    ) -> str:
        """پس از تایپ شناسه، تبلیغ را متوقف و حذف را برای ۱۱ دقیقه بعد صف می‌کند."""

        self._require_writes(role)
        if typed_ad_id != str(ad.ad_id):
            raise ActionRejected("DELETE_ID_MISMATCH")
        job_id = uuid.uuid4().hex[:24]
        now = int(time.time())
        idempotency_key = str(uuid.uuid4())
        async with connect(self.settings.database_path) as db:
            try:
                await db.execute(
                    "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) "
                    "VALUES(?,?,?,'pausing',?,0,?,?)",
                    (job_id, user_id, ad.ad_id, now + 120, idempotency_key, now),
                )
                await db.commit()
            except sqlite3.IntegrityError as error:
                await db.rollback()
                if "UNIQUE constraint failed" in str(error):
                    raise ActionRejected("DELETE_ALREADY_QUEUED") from None
                raise
        try:
            if ad.is_paused is not True and ad.status != "stopped":
                await self.client.call(
                    "editAd",
                    {
                        "ad_id": ad.ad_id,
                        "is_paused": True,
                        "activate_date": None,
                        "deactivate_date": None,
                    },
                )
        except AdsApiUnavailable:
            await self._set_delete_job(job_id, "unknown", now + 60, "NETWORK_ERROR")
            await self._audit(user_id, "delete_pause", ad.ad_id, "unknown", None, "NETWORK_ERROR")
            return job_id
        except AdsApiError as error:
            await self._set_delete_job(job_id, "failed", now, error.code)
            await self._audit(user_id, "delete_pause", ad.ad_id, "failed", None, error.code)
            raise
        await self._set_delete_job(job_id, "waiting", now + 660, None)
        await self._audit(user_id, "delete_pause", ad.ad_id, "done", None, None)
        return job_id

    async def list_deletion_jobs(self, *, user_id: int | None = None) -> list[dict[str, Any]]:
        async with connect(self.settings.database_path) as db:
            if user_id is None:
                cursor = await db.execute(
                    "SELECT id,user_id,ad_id,state,run_after,attempts,error_code FROM deletion_jobs "
                    "WHERE state NOT IN ('done','failed','cancelled') ORDER BY created_at"
                )
            else:
                cursor = await db.execute(
                    "SELECT id,user_id,ad_id,state,run_after,attempts,error_code FROM deletion_jobs "
                    "WHERE user_id=? AND state NOT IN ('done','failed','cancelled') ORDER BY created_at",
                    (user_id,),
                )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def cancel_deletion_job(self, job_id: str, *, user_id: int) -> bool:
        async with connect(self.settings.database_path) as db:
            cursor = await db.execute(
                "UPDATE deletion_jobs SET state='cancelled' WHERE id=? AND user_id=? AND state='waiting'",
                (job_id, user_id),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def run_deletion_jobs(self) -> list[dict[str, Any]]:
        """پردازش کارهای موعدرسیده؛ برداشت ناموفق هرگز به حذف منجر نمی‌شود."""

        now = int(time.time())
        async with connect(self.settings.database_path) as db:
            cursor = await db.execute(
                "SELECT * FROM deletion_jobs WHERE state IN ('pausing','waiting','withdrawing','deleting','unknown') "
                "AND run_after <= ? ORDER BY run_after LIMIT 20",
                (now,),
            )
            jobs = [dict(row) for row in await cursor.fetchall()]
        notifications: list[dict[str, Any]] = []
        for job in jobs:
            job_id = str(job["id"])
            ad_id = int(job["ad_id"])
            user_id = int(job["user_id"])
            key = str(job["idempotency_key"])
            if not await self._claim_delete_job(job, now):
                continue
            job_state = str(job["state"])
            if job_state == "pausing" or (
                job_state == "unknown" and job.get("error_code") == "NETWORK_ERROR"
            ):
                try:
                    ad = await self._read_ad(ad_id)
                except AdsApiError as error:
                    if error.code in {"AD_NOT_FOUND", "AD_ID_UNKNOWN", "AD_ID_INVALID"}:
                        await self._set_delete_job(job_id, "done", now, None)
                        notifications.append({"user_id": user_id, "ad_id": ad_id, "state": "done"})
                    else:
                        await self._retry_delete_job(job, now, error.code)
                    continue
                if ad.is_paused is not True and ad.status != "stopped":
                    try:
                        await self.client.call(
                            "editAd",
                            {
                                "ad_id": ad_id,
                                "is_paused": True,
                                "activate_date": None,
                                "deactivate_date": None,
                            },
                        )
                    except AdsApiUnavailable:
                        await self._retry_delete_job(job, now, "NETWORK_ERROR")
                        continue
                    except AdsApiError as error:
                        await self._set_delete_job(job_id, "failed", now, error.code)
                        await self._audit(
                            user_id, "delete_pause", ad_id, "failed", None, error.code
                        )
                        notifications.append(
                            {
                                "user_id": user_id,
                                "ad_id": ad_id,
                                "state": "failed",
                                "error": error.code,
                            }
                        )
                        continue
                await self._set_delete_job(job_id, "waiting", now + 660, None)
                await self._audit(user_id, "delete_pause", ad_id, "done", None, None)
                continue
            try:
                ad = await self._read_ad(ad_id)
            except AdsApiError as error:
                if error.code in {"AD_NOT_FOUND", "AD_ID_UNKNOWN", "AD_ID_INVALID"}:
                    await self._set_delete_job(job_id, "done", now, None)
                    notifications.append({"user_id": user_id, "ad_id": ad_id, "state": "done"})
                else:
                    await self._retry_delete_job(job, now, error.code)
                continue
            if ad.is_paused is False or (ad.is_paused is None and ad.status == "active"):
                await self._set_delete_job(job_id, "cancelled", now, "AD_REACTIVATED")
                notifications.append({"user_id": user_id, "ad_id": ad_id, "state": "cancelled"})
                continue
            if ad.remaining_budget is None:
                await self._set_delete_job(job_id, "failed", now, "BUDGET_UNKNOWN")
                await self._audit(user_id, "delete_withdraw", ad_id, "failed", None, "BUDGET_UNKNOWN")
                notifications.append(
                    {"user_id": user_id, "ad_id": ad_id, "state": "failed", "error": "BUDGET_UNKNOWN"}
                )
                continue
            if ad.remaining_budget > 0:
                withdrawn_amount = format(ad.remaining_budget, "f")
                await self._set_delete_job(job_id, "withdrawing", now + 60, None)
                try:
                    await self.client.call(
                        "decreaseAdBudget",
                        {"ad_id": ad_id, "amount": withdrawn_amount},
                        idempotency_key=key,
                    )
                except AdsApiUnavailable:
                    await self._retry_delete_job(job, now, "WITHDRAW_UNKNOWN")
                    continue
                except AdsApiError as error:
                    await self._set_delete_job(job_id, "failed", now, error.code)
                    await self._audit(
                        user_id, "delete_withdraw", ad_id, "failed", withdrawn_amount, error.code
                    )
                    notifications.append(
                        {"user_id": user_id, "ad_id": ad_id, "state": "failed", "error": error.code}
                    )
                    continue
                try:
                    ad = await self._read_ad(ad_id)
                except AdsApiError as error:
                    await self._retry_delete_job(job, now, error.code)
                    continue
                if ad.remaining_budget is None or ad.remaining_budget > 0:
                    error_code = "BUDGET_UNKNOWN" if ad.remaining_budget is None else "BUDGET_REMAINS"
                    await self._set_delete_job(job_id, "failed", now, error_code)
                    await self._audit(
                        user_id, "delete_withdraw", ad_id, "unknown", withdrawn_amount, error_code
                    )
                    notifications.append(
                        {
                            "user_id": user_id,
                            "ad_id": ad_id,
                            "state": "failed",
                            "error": error_code,
                        }
                    )
                    continue
                await self._audit(
                    user_id,
                    "delete_withdraw",
                    ad_id,
                    "done",
                    withdrawn_amount,
                    None,
                )
            await self._set_delete_job(job_id, "deleting", now + 60, None)
            try:
                await self.client.call("deleteAd", {"ad_id": ad_id}, retry=False)
            except AdsApiUnavailable:
                # بررسی وضعیت قبل از هر ارسال دوباره، چون deleteAd فاقد retry خودکار است.
                try:
                    await self._read_ad(ad_id)
                except AdsApiError as error:
                    if error.code in {"AD_NOT_FOUND", "AD_ID_UNKNOWN", "AD_ID_INVALID"}:
                        await self._set_delete_job(job_id, "done", now, None)
                        notifications.append({"user_id": user_id, "ad_id": ad_id, "state": "done"})
                        continue
                await self._retry_delete_job(job, now, "DELETE_UNKNOWN")
                continue
            except AdsApiError as error:
                attempts = int(job["attempts"]) + 1
                if attempts < 3 and error.code in {"AD_NOT_INACTIVE", "AD_ACTIVE", "AD_NOT_READY"}:
                    await self._set_delete_job(
                        job_id, "deleting", now + 60 * (2**attempts), error.code, attempts
                    )
                else:
                    await self._set_delete_job(job_id, "failed", now, error.code, attempts)
                    notifications.append(
                        {"user_id": user_id, "ad_id": ad_id, "state": "failed", "error": error.code}
                    )
                continue
            await self._set_delete_job(job_id, "done", now, None)
            await self._audit(user_id, "delete_ad", ad_id, "done", None, None)
            notifications.append({"user_id": user_id, "ad_id": ad_id, "state": "done"})
        return notifications

    async def reconcile_unknown_actions(self) -> list[dict[str, Any]]:
        now = int(time.time())
        async with connect(self.settings.database_path) as db:
            await db.execute(
                "UPDATE pending_actions SET status='unknown',error_code='PROCESS_RESTARTED' "
                "WHERE status='executing'"
            )
            cursor = await db.execute(
                "SELECT * FROM pending_actions WHERE status='unknown' ORDER BY created_at LIMIT 100"
            )
            rows = [dict(row) for row in await cursor.fetchall()]
            await db.commit()
        alerts: list[dict[str, Any]] = []
        for row in rows:
            action_id = str(row["id"])
            user_id = int(row["user_id"])
            kind = str(row["kind"])
            ad_id = int(row["ad_id"]) if row["ad_id"] is not None else None
            payload = json.loads(row["payload_json"])
            key = row["idempotency_key"]
            age = now - int(row["created_at"])
            if key and age < 86400:
                async with connect(self.settings.database_path) as db:
                    updated = await db.execute(
                        "UPDATE pending_actions SET status='executing' WHERE id=? AND status='unknown'",
                        (action_id,),
                    )
                    await db.commit()
                if updated.rowcount != 1:
                    continue
                try:
                    response = await self._execute_api(kind, ad_id, payload, str(key))
                except AdsApiUnavailable:
                    await self._finish(
                        action_id, user_id, kind, ad_id, payload, "unknown", "NETWORK_ERROR"
                    )
                    alerts.append({"user_id": user_id, "action_id": action_id, "state": "unknown"})
                except AdsApiError as error:
                    await self._finish(
                        action_id, user_id, kind, ad_id, payload, "failed", error.code
                    )
                    alerts.append(
                        {
                            "user_id": user_id,
                            "action_id": action_id,
                            "state": "failed",
                            "error": error.code,
                        }
                    )
                else:
                    result_ad_id = ad_id
                    if isinstance(response, Mapping) and response.get("ad_id") is not None:
                        result_ad_id = int(response["ad_id"])
                    await self._finish(action_id, user_id, kind, result_ad_id, payload, "done")
                    alerts.append({"user_id": user_id, "action_id": action_id, "state": "done"})
                continue

            resolved = False
            if ad_id is not None and kind in {"pause", "resume", "edit_ad", "submit_review"}:
                try:
                    current = await self._read_ad(ad_id)
                    if kind == "pause" and current.is_paused is True:
                        resolved = True
                    elif kind == "resume" and current.is_paused is False:
                        resolved = True
                    elif kind == "edit_ad" and editable_hash(current) != payload.get(
                        "expected_hash"
                    ):
                        # The ad changed; do not resend a stale edit.
                        resolved = False
                    elif kind == "submit_review" and current.status in {
                        "in_review",
                        "active",
                        "declined",
                    }:
                        resolved = True
                    elif kind == "edit_ad":
                        changes = payload.get("changes", {})
                        if isinstance(changes, dict):
                            await self.client.call("editAd", {"ad_id": ad_id, **changes})
                            resolved = True
                except AdsApiError:
                    resolved = False
            if resolved:
                await self._finish(action_id, user_id, kind, ad_id, payload, "done")
                alerts.append({"user_id": user_id, "action_id": action_id, "state": "done"})
            else:
                alerts.append({"user_id": user_id, "action_id": action_id, "state": "unknown"})
        return alerts

    async def _read_ad(self, ad_id: int) -> Ad:
        value = await self.client.get_ads_by_id([ad_id], return_target=False)
        raw: Any = value[0] if isinstance(value, list) and value else value
        if isinstance(raw, Mapping):
            items = raw.get("ads", raw.get("items"))
            if isinstance(items, list):
                raw = items[0] if items else None
        if not isinstance(raw, Mapping):
            raise AdsApiError("AD_NOT_FOUND")
        try:
            return Ad.model_validate(raw)
        except ValidationError:
            raise AdsApiError("INVALID_AD_DATA") from None

    async def _claim_delete_job(self, job: dict[str, Any], now: int) -> bool:
        """Lease due work before network calls so overlapping scheduler ticks cannot duplicate it."""

        async with connect(self.settings.database_path) as db:
            cursor = await db.execute(
                "UPDATE deletion_jobs SET run_after=? WHERE id=? AND state=? AND run_after<=?",
                (now + 120, job["id"], job["state"], now),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def _set_delete_job(
        self,
        job_id: str,
        state: str,
        run_after: int,
        error_code: str | None,
        attempts: int | None = None,
    ) -> None:
        async with connect(self.settings.database_path) as db:
            if attempts is None:
                await db.execute(
                    "UPDATE deletion_jobs SET state=?,run_after=?,error_code=? WHERE id=?",
                    (state, run_after, error_code, job_id),
                )
            else:
                await db.execute(
                    "UPDATE deletion_jobs SET state=?,run_after=?,error_code=?,attempts=? WHERE id=?",
                    (state, run_after, error_code, attempts, job_id),
                )
            await db.commit()

    async def _retry_delete_job(self, job: dict[str, Any], now: int, error_code: str) -> None:
        attempts = int(job["attempts"]) + 1
        if attempts >= 5:
            await self._set_delete_job(str(job["id"]), "failed", now, error_code, attempts)
        else:
            await self._set_delete_job(
                str(job["id"]), "unknown", now + min(60 * 2**attempts, 1800), error_code, attempts
            )

    async def _audit(
        self,
        user_id: int,
        action: str,
        ad_id: int | None,
        result: str,
        amount: str | None,
        error_code: str | None,
    ) -> None:
        async with connect(self.settings.database_path) as db:
            await db.execute(
                "INSERT INTO audit_log(at,user_id,action,ad_id,amount,result,detail_json) VALUES(?,?,?,?,?,?,?)",
                (
                    int(time.time()),
                    user_id,
                    action,
                    ad_id,
                    amount,
                    result,
                    json.dumps(
                        {"error_code": error_code} if error_code else {}, ensure_ascii=False
                    ),
                ),
            )
            await db.commit()

    async def cancel(self, action_id: str, *, user_id: int) -> bool:
        async with connect(self.settings.database_path) as db:
            cursor = await db.execute(
                "UPDATE pending_actions SET status='cancelled' WHERE id=? AND user_id=? "
                "AND status='pending' AND expires_at > ?",
                (action_id, user_id, int(time.time())),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def execute(self, action_id: str, *, user_id: int, role: UserRole) -> str:
        self._require_writes(role)
        now = int(time.time())
        async with connect(self.settings.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT * FROM pending_actions WHERE id=? AND user_id=?", (action_id, user_id)
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                raise ActionRejected("ACTION_NOT_FOUND")
            if row["status"] != "pending":
                await db.rollback()
                raise ActionAlreadyHandled("ACTION_ALREADY_HANDLED")
            if row["expires_at"] <= now:
                await db.execute(
                    "UPDATE pending_actions SET status='expired' WHERE id=?", (action_id,)
                )
                await db.commit()
                raise ActionExpired("ACTION_EXPIRED")
            update = await db.execute(
                "UPDATE pending_actions SET status='executing' WHERE id=? AND status='pending'",
                (action_id,),
            )
            if update.rowcount != 1:
                await db.rollback()
                raise ActionAlreadyHandled("ACTION_ALREADY_HANDLED")
            await db.commit()
            action_kind = str(row["kind"])
            ad_id = int(row["ad_id"]) if row["ad_id"] is not None else None
            payload = json.loads(row["payload_json"])
            key = row["idempotency_key"]

        try:
            if action_kind == "edit_ad" and ad_id is not None:
                current = await self._read_ad(ad_id)
                if editable_hash(current) != payload.get("expected_hash"):
                    raise AdsApiError("AD_CHANGED")
            elif ad_id is not None and action_kind not in {"create_ad"}:
                current = await self._read_ad(ad_id)
                if current.status != payload.get("expected_status"):
                    raise AdsApiError("AD_CHANGED")
                if current.is_paused != payload.get("expected_is_paused"):
                    raise AdsApiError("AD_CHANGED")
                if action_kind == "decrease_budget" and current.remaining_budget is not None:
                    if Decimal(str(payload["amount"])) > current.remaining_budget:
                        raise AdsApiError("AMOUNT_EXCEEDS_AD_BUDGET")
                    if current.is_paused is not True and current.status != "stopped":
                        raise AdsApiError("AD_MUST_BE_INACTIVE")
                if action_kind == "increase_budget":
                    account = await self.client.get_current_account()
                    balance = account.get("remaining_budget") if isinstance(account, dict) else None
                    if balance is not None and Decimal(str(balance)) < Decimal(
                        str(payload["amount"])
                    ):
                        raise AdsApiError("NOT_ENOUGH_BUDGET")
            response = await self._execute_api(action_kind, ad_id, payload, key)
        except AdsApiUnavailable:
            await self._finish(action_id, user_id, action_kind, ad_id, payload, "unknown")
            return "unknown"
        except AdsApiError as error:
            await self._finish(
                action_id, user_id, action_kind, ad_id, payload, "failed", error.code
            )
            return f"failed:{error.code}"
        except Exception:
            await self._finish(
                action_id, user_id, action_kind, ad_id, payload, "unknown", "INTERNAL_ERROR"
            )
            return "unknown"

        result_ad_id = ad_id
        if isinstance(response, dict) and response.get("ad_id") is not None:
            try:
                result_ad_id = int(response["ad_id"])
            except (TypeError, ValueError):
                pass
        await self._finish(action_id, user_id, action_kind, result_ad_id, payload, "done")
        return "done"

    async def _execute_api(
        self, kind: str, ad_id: int | None, payload: dict[str, Any], key: str | None
    ) -> Any:
        if kind == "create_ad":
            return await self.client.call("createAd", payload["params"], idempotency_key=key)
        if ad_id is None:
            raise AdsApiError("AD_REQUIRED")
        if kind in {"pause", "resume"}:
            params: dict[str, Any] = {"ad_id": ad_id, "is_paused": kind == "pause"}
            params.update({"activate_date": None, "deactivate_date": None})
            return await self.client.call("editAd", params)
        if kind == "edit_ad":
            params = {"ad_id": ad_id, **payload["changes"]}
            return await self.client.call("editAd", params)
        if kind in {"increase_budget", "decrease_budget"}:
            method = "increaseAdBudget" if kind == "increase_budget" else "decreaseAdBudget"
            return await self.client.call(
                method,
                {"ad_id": ad_id, "amount": payload["amount"]},
                idempotency_key=key,
            )
        if kind == "submit_review":
            return await self.client.call("submitAdForReview", {"ad_id": ad_id}, retry=False)
        raise AdsApiError("ACTION_UNSUPPORTED")

    async def _finish(
        self,
        action_id: str,
        user_id: int,
        kind: str,
        ad_id: int | None,
        payload: dict[str, Any],
        result: str,
        error_code: str | None = None,
    ) -> None:
        now = int(time.time())
        amount = payload.get("amount")
        async with connect(self.settings.database_path) as db:
            await db.execute(
                "UPDATE pending_actions SET status=?, error_code=? WHERE id=? AND status='executing'",
                (result, error_code, action_id),
            )
            await db.execute(
                "INSERT INTO audit_log(at,user_id,action,ad_id,amount,result,detail_json) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    now,
                    user_id,
                    kind,
                    ad_id,
                    amount,
                    result,
                    json.dumps(
                        {
                            "action_id": action_id,
                            **({"error_code": error_code} if error_code else {}),
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            await db.commit()

    def _require_writes(self, role: UserRole) -> None:
        if role is not UserRole.ADMIN:
            raise ActionRejected("ADMIN_REQUIRED")
        if self.settings.read_only:
            raise ActionRejected("READ_ONLY")


async def _recent_topups(db: Any, since: int) -> Decimal:
    cursor = await db.execute(
        "SELECT amount,detail_json FROM audit_log WHERE action IN ('increase_budget','create_ad') "
        "AND at >= ? AND result IN ('done','unknown') AND amount IS NOT NULL",
        (since,),
    )
    rows = await cursor.fetchall()
    audited_ids: set[str] = set()
    total = Decimal(0)
    for row in rows:
        total += Decimal(str(row["amount"]))
        try:
            action_id = json.loads(row["detail_json"]).get("action_id")
        except (json.JSONDecodeError, TypeError, AttributeError):
            action_id = None
        if action_id:
            audited_ids.add(str(action_id))
    cursor = await db.execute(
        "SELECT id,payload_json FROM pending_actions WHERE kind IN ('increase_budget','create_ad') "
        "AND status IN ('pending','executing','unknown') AND created_at >= ?",
        (since,),
    )
    pending = await cursor.fetchall()
    for row in pending:
        if str(row["id"]) in audited_ids:
            continue
        try:
            amount = json.loads(row["payload_json"]).get("amount")
            if amount is not None:
                total += Decimal(str(amount))
        except (json.JSONDecodeError, TypeError, ArithmeticError):
            continue
    return total


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def _json_ready(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    return value


def editable_hash(ad: Ad) -> str:
    fields = {
        "title",
        "text",
        "promote_url",
        "cpm",
        "photo",
        "video",
        "website_name",
        "website_photo",
        "button",
        "impression_frequency",
        "show_userpic",
        "daily_budget_limit",
        "schedule",
        "activate_date",
        "deactivate_date",
        "additional_info",
    }
    values = ad.model_dump(include=fields, mode="python")
    payload = json.dumps(values, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
