"""سرویس خواندنی حساب و تبلیغ‌ها."""

import time
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from adsbot.ads_api import AdsApiClient, AdsApiError, TargetResolutionError
from adsbot.domain.models import Account, Ad


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    raise AdsApiError("INVALID_RESPONSE")


def _stats_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        value = value.get("items", value.get("stats"))
    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        raise AdsApiError("INVALID_STATS_DATA")
    return [dict(item) for item in value]


def _ads_payload(value: Any) -> tuple[list[Ad], int | str | None, int | None]:
    if isinstance(value, list):
        raw_ads, next_offset, total_count = value, None, None
    else:
        payload = _mapping(value)
        raw_ads = payload.get("ads", payload.get("items"))
        next_offset = payload.get("next_offset")
        total_count = payload.get("total_count")
    if not isinstance(raw_ads, list):
        raise AdsApiError("INVALID_AD_LIST")
    try:
        ads = [Ad.model_validate(ad) for ad in raw_ads]
    except (ValidationError, TypeError):
        raise AdsApiError("INVALID_AD_DATA") from None
    return ads, next_offset, total_count if isinstance(total_count, int) else None


class AdsService:
    def __init__(self, client: AdsApiClient, *, cache_ttl: int = 60) -> None:
        self.client = client
        self.cache_ttl = cache_ttl
        self._ads_cache: tuple[float, list[Ad]] | None = None
        self._cache_generation = 0

    def invalidate(self) -> None:
        self._ads_cache = None
        self._cache_generation += 1

    async def account(self) -> Account:
        try:
            payload = _mapping(await self.client.get_current_account())
            return Account.model_validate(payload)
        except ValidationError:
            raise AdsApiError("INVALID_ACCOUNT_DATA") from None

    async def list_ads(self, *, refresh: bool = False) -> list[Ad]:
        now = time.monotonic()
        if not refresh and self._ads_cache and now - self._ads_cache[0] < self.cache_ttl:
            return list(self._ads_cache[1])
        ads: list[Ad] = []
        generation = self._cache_generation
        offset: str | None = None
        seen_offsets: set[str] = set()
        for _ in range(100):
            page_value = await self.client.get_ads_list(
                offset=offset, limit=100, return_target=True
            )
            page_ads, next_offset, _ = _ads_payload(page_value)
            ads.extend(page_ads)
            if next_offset is not None and not isinstance(next_offset, str):
                raise AdsApiError("INVALID_AD_LIST")
            if next_offset:
                if next_offset == offset or next_offset in seen_offsets:
                    raise AdsApiError("PAGINATION_LOOP")
                seen_offsets.add(next_offset)
                offset = next_offset
            else:
                break
        else:
            raise AdsApiError("TOO_MANY_AD_PAGES")
        if generation == self._cache_generation:
            self._ads_cache = (now, ads)
        return list(ads)

    async def ad(self, ad_id: int) -> Ad:
        value = await self.client.get_ads_by_id([ad_id], return_target=True)
        if isinstance(value, list) and value:
            item: Any = value[0]
        elif isinstance(value, Mapping):
            raw_ads = value.get("ads", value.get("items"))
            if isinstance(raw_ads, list):
                if not raw_ads:
                    raise AdsApiError("AD_NOT_FOUND")
                item = raw_ads[0]
            else:
                item = value
        else:
            raise AdsApiError("AD_NOT_FOUND")
        try:
            ad = Ad.model_validate(item)
        except (ValidationError, TypeError):
            raise AdsApiError("INVALID_AD_DATA") from None
        if ad.ad_id != ad_id:
            raise AdsApiError("AD_NOT_FOUND")
        return ad

    async def account_stats(
        self, from_time: int, to_time: int, interval: int
    ) -> list[dict[str, Any]]:
        return _stats_rows(await self.client.get_account_stats(from_time, to_time, interval))

    async def ad_stats(
        self, ad_id: int, from_time: int, to_time: int, interval: int
    ) -> list[dict[str, Any]]:
        return _stats_rows(await self.client.get_ad_stats(ad_id, from_time, to_time, interval))

    async def ad_transactions(
        self, ad_id: int, *, offset: int | str = 0, limit: int = 20
    ) -> tuple[list[dict[str, Any]], str | None]:
        value = await self.client.get_ad_transactions_list(ad_id, offset=offset, limit=limit)
        if isinstance(value, list):
            rows, next_offset = value, None
        elif isinstance(value, Mapping):
            rows = value.get("transactions", value.get("items"))
            next_offset = value.get("next_offset")
        else:
            raise AdsApiError("INVALID_TRANSACTION_DATA")
        if not isinstance(rows, list) or len(rows) > limit or any(not isinstance(item, Mapping) for item in rows):
            raise AdsApiError("INVALID_TRANSACTION_DATA")
        if next_offset is not None and (not isinstance(next_offset, str) or not next_offset):
            raise AdsApiError("INVALID_TRANSACTION_DATA")
        if next_offset is not None and next_offset == str(offset):
            raise AdsApiError("PAGINATION_LOOP")
        return [dict(item) for item in rows], next_offset

    async def target_catalog(self, kind: str) -> list[dict[str, Any]]:
        methods = {
            "languages": ("getTargetLanguagesList", "language_code"),
            "countries": ("getTargetCountriesList", "country_code"),
            "topics": ("getTargetTopicsList", "topic_id"),
        }
        if kind not in methods:
            raise AdsApiError("INVALID_CATALOG")
        method, key = methods[kind]
        result = await self.client.call(method)
        if not isinstance(result, list):
            raise AdsApiError("INVALID_CATALOG_DATA")
        items = []
        for item in result:
            if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
                raise AdsApiError("INVALID_CATALOG_DATA")
            identifier = item.get(key)
            if isinstance(identifier, bool) or not isinstance(identifier, (int, str)):
                raise AdsApiError("INVALID_CATALOG_DATA")
            items.append({"id": identifier, "name": item["name"]})
        return items

    async def target_locations(self, country: str, query: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset: str | None = None
        seen: set[str] = set()
        for _ in range(10):
            params: dict[str, Any] = {"country_code": country, "query": query, "limit": 100}
            if offset:
                params["offset"] = offset
            result = _mapping(await self.client.call("getTargetLocationsList", params))
            locations = result.get("locations")
            if not isinstance(locations, list):
                raise AdsApiError("INVALID_CATALOG_DATA")
            for location in locations:
                if not isinstance(location, Mapping) or not isinstance(location.get("name"), str):
                    raise AdsApiError("INVALID_CATALOG_DATA")
                identifier = location.get("location_id")
                if isinstance(identifier, bool) or not isinstance(identifier, int):
                    raise AdsApiError("INVALID_CATALOG_DATA")
                region = location.get("region")
                name = location["name"] + (
                    f" ({region})" if isinstance(region, str) and region else ""
                )
                items.append({"id": identifier, "name": name})
            next_offset = result.get("next_offset")
            if not next_offset:
                return items
            if not isinstance(next_offset, str) or next_offset in seen:
                raise AdsApiError("PAGINATION_LOOP")
            seen.add(next_offset)
            offset = next_offset
        raise AdsApiError("TOO_MANY_LOCATIONS_REFINE_QUERY")

    async def resolve_target_usernames(self, target: dict[str, Any]) -> None:
        updates: dict[str, list[Any]] = {}
        failures: list[tuple[str, str]] = []
        for field, method, parameter, result_key in (
            ("channel_ids", "getTargetChannel", "channel_id", "channel_id"),
            ("exclude_channel_ids", "getTargetChannel", "channel_id", "channel_id"),
            ("bot_ids", "getTargetBot", "bot_id", "bot_id"),
        ):
            items = target.get(field)
            if not isinstance(items, list):
                continue
            resolved: list[Any] = []
            for item in items:
                if isinstance(item, str) and item.startswith("@"):
                    params: dict[str, Any] = {parameter: item}
                    if field == "exclude_channel_ids":
                        params["for_excluding"] = True
                    try:
                        result = await self.client.call(method, params)
                    except AdsApiError as error:
                        if error.code not in {"CHANNEL_ID_UNKNOWN", "BOT_ID_UNKNOWN"}:
                            raise
                        failures.append((item, error.code))
                        continue
                    identifier = result.get(result_key) if isinstance(result, Mapping) else None
                    if isinstance(identifier, bool) or not isinstance(identifier, int):
                        failures.append((item, "TARGET_RESOLVE_FAILED"))
                        continue
                    resolved.append(identifier)
                else:
                    resolved.append(item)
            updates[field] = resolved
        if failures:
            raise TargetResolutionError(failures)
        target.update(updates)
