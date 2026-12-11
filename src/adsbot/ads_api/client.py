"""کلاینت async برای Telegram Ads API و قرارداد ثبت‌شده در plan.md."""

import asyncio
import json
import random
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
import simplejson

from adsbot.ads_api.errors import AdsApiError, AdsApiUnavailable

BASE_URL = "https://promoteapi.telegram.org"
_SAFE_RETRY_METHODS = frozenset(
    {
        "getCurrentAccount",
        "getAdsList",
        "getAdsById",
        "getAdStats",
        "getAccountStats",
        "getAccountReport",
        "getAdTransactionsList",
        "getTargetLanguagesList",
        "getTargetTopicsList",
        "getTargetCountriesList",
        "getTargetLocationsList",
        "getTargetChannel",
        "getTargetBot",
        "editAd",
    }
)
_IDEMPOTENT_METHODS = frozenset({"createAd", "increaseAdBudget", "decreaseAdBudget"})
_FLOOD_WAIT = re.compile(r"^FLOOD_WAIT_(\d+)$")


class AdsApiClient:
    """کلاینت HTTP کم‌حافظه؛ توکن فقط در هدر Authorization قرار می‌گیرد."""

    def __init__(
        self,
        token: str,
        *,
        proxy_url: str | None = None,
        timeout: float = 20.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = token
        normalized_proxy = proxy_url.strip() if proxy_url is not None else ""
        self._proxy_url = normalized_proxy or None
        self._timeout = timeout
        self._client = client
        self._owns_client = client is None
        if client is not None:
            client.headers.setdefault("Authorization", f"Bearer {token}")
        self._read_semaphore = asyncio.Semaphore(3)
        self._write_lock = asyncio.Lock()

    async def __aenter__(self) -> "AdsApiClient":
        await self.open()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def open(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=BASE_URL,
                timeout=httpx.Timeout(self._timeout),
                proxy=self._proxy_url,
                headers={"Authorization": f"Bearer {self._token}"},
            )

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
        if self._owns_client:
            self._client = None

    async def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        multipart: Mapping[str, Any] | None = None,
        retry: bool | None = None,
    ) -> Any:
        """یک متد Ads را اجرا و result را برمی‌گرداند.

        درخواست‌های نوشتنی ترتیبی‌اند. فراخوانی‌های فاقد retry خودکار، تنها
        یک بار ارسال می‌شوند تا پس از timeout عملیات تکراری نشود.
        """

        if method not in _SAFE_RETRY_METHODS | _IDEMPOTENT_METHODS | {
            "submitAdForReview",
            "deleteAd",
            "uploadAdPhoto",
            "uploadAdVideo",
            "uploadWebsitePhoto",
        }:
            raise AdsApiError("UNSUPPORTED_METHOD")
        if method in _IDEMPOTENT_METHODS and not idempotency_key:
            raise AdsApiError("IDEMPOTENCY_KEY_REQUIRED")
        body = dict(params or {})
        request_headers: dict[str, str] = {}
        if idempotency_key is not None:
            if len(idempotency_key) > 128:
                raise AdsApiError("IDEMPOTENCY_KEY_TOO_LONG")
            request_headers["Idempotency-Key"] = idempotency_key
        body = _wire_money_values(method, body)
        should_retry = method in _SAFE_RETRY_METHODS | _IDEMPOTENT_METHODS
        if retry is not None:
            should_retry = retry
        attempts = 3
        await self.open()
        assert self._client is not None

        semaphore = self._read_semaphore if method.startswith("get") else self._write_lock
        async with semaphore:
            for attempt in range(attempts):
                try:
                    response = await self._send(method, body, multipart, request_headers)
                    result = self._unwrap(response)
                    if not method.startswith("get"):
                        _validate_write_response(method, body, result)
                    return result
                except AdsApiError as error:
                    wait = self._flood_wait_seconds(error.code)
                    if wait is not None and should_retry and attempt + 1 < attempts:
                        await asyncio.sleep(wait)
                        continue
                    if (
                        error.code == "IDEMPOTENT_REQUEST_IN_PROGRESS"
                        and should_retry
                        and attempt + 1 < attempts
                    ):
                        await asyncio.sleep((2**attempt) * 0.4 + random.random() * 0.25)
                        continue
                    if not should_retry or not error.retryable or attempt + 1 >= attempts:
                        if not method.startswith("get") and (
                            error.code.startswith("HTTP_5")
                            or error.code
                            in {
                                "HTTP_408",
                                "INVALID_JSON",
                                "INVALID_RESPONSE",
                                "RESULT_MISSING",
                                "IDEMPOTENT_REQUEST_IN_PROGRESS",
                            }
                        ):
                            raise AdsApiUnavailable(error.code) from None
                        raise
                except httpx.TransportError as error:
                    if not should_retry or attempt + 1 >= attempts:
                        raise AdsApiUnavailable(type(error).__name__.upper()) from None
                await asyncio.sleep((2**attempt) * 0.4 + random.random() * 0.25)
        raise AdsApiUnavailable()

    async def _send(
        self,
        method: str,
        body: Mapping[str, Any],
        multipart: Mapping[str, Any] | None,
        headers: Mapping[str, str],
    ) -> httpx.Response:
        assert self._client is not None
        try:
            if multipart is None:
                response = await self._client.post(
                    f"/{method}",
                    content=simplejson.dumps(body, use_decimal=True, separators=(",", ":")),
                    headers={"Content-Type": "application/json", **headers},
                )
            else:
                response = await self._client.post(
                    f"/{method}", data=body, files=multipart, headers=headers
                )
        except httpx.TransportError:
            raise
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            wait = retry_after if retry_after.isdecimal() else "1"
            raise AdsApiError(f"FLOOD_WAIT_{wait}", retryable=True)
        if response.status_code >= 500:
            raise AdsApiError(f"HTTP_{response.status_code}", retryable=True)
        if response.status_code >= 400:
            raise AdsApiError(f"HTTP_{response.status_code}")
        return response

    @staticmethod
    def _unwrap(response: httpx.Response) -> Any:
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError):
            raise AdsApiError("INVALID_JSON") from None
        if not isinstance(payload, Mapping):
            raise AdsApiError("INVALID_RESPONSE")
        if payload.get("ok") is False:
            raw_error = payload.get("error") or payload.get("error_code") or "API_ERROR"
            code = str(raw_error)
            raise AdsApiError(code, retryable=code == "IDEMPOTENT_REQUEST_IN_PROGRESS")
        if payload.get("ok") is not True:
            raise AdsApiError("INVALID_RESPONSE")
        if "result" not in payload:
            raise AdsApiError("RESULT_MISSING")
        return payload["result"]

    @staticmethod
    def _flood_wait_seconds(code: str) -> int | None:
        match = _FLOOD_WAIT.fullmatch(code)
        return int(match.group(1)) if match else None

    async def get_current_account(self) -> Any:
        return await self.call("getCurrentAccount")

    async def get_ads_list(
        self, *, offset: str | None = None, limit: int = 100, return_target: bool = False
    ) -> Any:
        if not 1 <= limit <= 100:
            raise AdsApiError("LIMIT_INVALID")
        params: dict[str, Any] = {"limit": limit, "return_target": return_target}
        if offset is not None:
            params["offset"] = offset
        return await self.call("getAdsList", params)

    async def get_ads_by_id(self, ad_ids: Sequence[int], *, return_target: bool = True) -> Any:
        if not ad_ids:
            raise AdsApiError("AD_IDS_REQUIRED")
        return await self.call(
            "getAdsById", {"ad_ids": list(ad_ids), "return_target": return_target}
        )

    async def get_ad_stats(self, ad_id: int, from_time: int, to_time: int, interval: int) -> Any:
        _validate_stats_window(from_time, to_time, interval)
        return await self.call(
            "getAdStats",
            {"ad_id": ad_id, "from_time": from_time, "to_time": to_time, "interval": interval},
        )

    async def get_ad_transactions_list(
        self, ad_id: int, *, offset: int | str = 0, limit: int = 100
    ) -> Any:
        if not 1 <= limit <= 100:
            raise AdsApiError("LIMIT_INVALID")
        return await self.call(
            "getAdTransactionsList",
            {"ad_id": ad_id, "offset": offset, "limit": limit},
        )

    async def get_account_stats(self, from_time: int, to_time: int, interval: int) -> Any:
        _validate_stats_window(from_time, to_time, interval)
        return await self.call(
            "getAccountStats", {"from_time": from_time, "to_time": to_time, "interval": interval}
        )

    async def get_account_report(self, year: int, month: int) -> Any:
        return await self.call("getAccountReport", {"year": year, "month": month})


def _validate_stats_window(from_time: int, to_time: int, interval: int) -> None:
    if to_time <= from_time or interval not in {300, 86400}:
        raise AdsApiError("STATS_WINDOW_INVALID")
    if (to_time - from_time + interval - 1) // interval > 1000:
        raise AdsApiError("STATS_WINDOW_TOO_LARGE")


def _validate_write_response(method: str, body: Mapping[str, Any], result: Any) -> None:
    if method == "deleteAd":
        if result is not True:
            raise AdsApiError("INVALID_RESPONSE")
        return
    media_keys = {
        "uploadAdPhoto": "photo_id",
        "uploadAdVideo": "video_id",
        "uploadWebsitePhoto": "photo_id",
    }
    if method in media_keys:
        if (
            not isinstance(result, Mapping)
            or not isinstance(result.get(media_keys[method]), str)
            or not result[media_keys[method]].strip()
        ):
            raise AdsApiError("INVALID_RESPONSE")
        return
    if not isinstance(result, Mapping):
        raise AdsApiError("INVALID_RESPONSE")
    ad_id = result.get("ad_id")
    if isinstance(ad_id, bool) or not isinstance(ad_id, int) or ad_id <= 0:
        raise AdsApiError("INVALID_RESPONSE")
    expected_id = body.get("ad_id")
    if expected_id is not None and ad_id != expected_id:
        raise AdsApiError("INVALID_RESPONSE")


def _wire_money_values(method: str, params: dict[str, Any]) -> dict[str, Any]:
    money_fields = {
        "createAd": {"cpm", "initial_budget", "daily_budget_limit"},
        "editAd": {"cpm", "daily_budget_limit"},
        "increaseAdBudget": {"amount"},
        "decreaseAdBudget": {"amount"},
    }.get(method, set())
    for field in money_fields:
        value = params.get(field)
        if isinstance(value, str):
            try:
                decimal_value = Decimal(value)
            except InvalidOperation:
                raise AdsApiError("MONEY_INVALID") from None
            if not decimal_value.is_finite():
                raise AdsApiError("MONEY_INVALID")
            params[field] = decimal_value
    return params
