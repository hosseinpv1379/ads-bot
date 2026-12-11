import asyncio

import httpx
import pytest

from adsbot.ads_api import AdsApiClient, AdsApiError, AdsApiUnavailable
from adsbot.services.ads import AdsService


@pytest.mark.asyncio
async def test_ad_pagination_uses_only_server_cursors() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            ads = [{"ad_id": i, "title": str(i), "status": "active"} for i in range(100)]
            result = {"ads": ads, "next_offset": "opaque-cursor"}
        else:
            result = {"ads": [{"ad_id": 100, "title": "last", "status": "active"}]}
        return httpx.Response(200, json={"ok": True, "result": result})

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        service = AdsService(AdsApiClient("token", client=session))
        assert len(await service.list_ads()) == 101
    assert b'"offset"' not in requests[0].content
    assert b'"offset":"opaque-cursor"' in requests[1].content


@pytest.mark.asyncio
async def test_invalidation_during_read_does_not_restore_stale_cache() -> None:
    entered, proceed = asyncio.Event(), asyncio.Event()
    count = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            entered.set()
            await proceed.wait()
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {"ads": [{"ad_id": 1, "title": str(count), "status": "active"}]},
            },
        )

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        service = AdsService(AdsApiClient("token", client=session))
        first = asyncio.create_task(service.list_ads())
        await entered.wait()
        service.invalidate()
        proceed.set()
        await first
        updated = await service.list_ads()
    assert count == 2 and updated[0].title == "2"


@pytest.mark.asyncio
async def test_excluded_channel_is_resolved_for_exclusion() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"channel_id": 42}})

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        service = AdsService(AdsApiClient("token", client=session))
        target = {"exclude_channel_ids": ["@excluded"]}
        await service.resolve_target_usernames(target)
    assert target["exclude_channel_ids"] == [42]
    assert b'"for_excluding":true' in requests[0].content


@pytest.mark.asyncio
async def test_money_is_json_number_and_idempotency_is_header() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"ad_id": 9}})

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("secret-token", client=session)
    await client.call(
        "increaseAdBudget",
        {"ad_id": 9, "amount": "1.23456"},
        idempotency_key="stable-key",
    )
    request = seen[0]
    assert request.headers["Authorization"] == "Bearer secret-token"
    assert request.headers["Idempotency-Key"] == "stable-key"
    assert b'"amount":1.23456' in request.content
    assert b"stable-key" not in request.content
    await session.aclose()


@pytest.mark.asyncio
async def test_api_error_is_detected_even_with_http_200() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "ACCESS_DENIED"})

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    with pytest.raises(AdsApiError, match="ACCESS_DENIED"):
        await client.get_current_account()
    await session.aclose()


@pytest.mark.asyncio
async def test_missing_key_blocks_idempotent_write_before_network() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        pytest.fail("a request without idempotency key must not leave the process")

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    with pytest.raises(AdsApiError, match="IDEMPOTENCY_KEY_REQUIRED"):
        await client.call("createAd", {"title": "demo"})
    await session.aclose()


@pytest.mark.asyncio
async def test_delete_is_not_retried_after_server_error() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"ok": False, "error": "SERVER_ERROR"})

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    with pytest.raises(AdsApiUnavailable, match="HTTP_503"):
        await client.call("deleteAd", {"ad_id": 1}, retry=False)
    assert calls == 1
    await session.aclose()


@pytest.mark.asyncio
async def test_media_upload_uses_multipart_and_is_not_retried() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"photo_id": "p-1"}})

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    result = await client.call(
        "uploadAdPhoto",
        multipart={"file": ("photo.jpg", b"raw image data", "image/jpeg")},
        retry=False,
    )
    assert result["photo_id"] == "p-1"
    assert len(seen) == 1
    assert "multipart/form-data" in seen[0].headers["Content-Type"]
    assert b'name="file"' in seen[0].content
    assert b"raw image data" in seen[0].content
    await session.aclose()


@pytest.mark.asyncio
async def test_media_upload_timeout_is_not_retried() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("simulated timeout", request=request)

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    with pytest.raises(AdsApiUnavailable):
        await client.call(
            "uploadAdPhoto",
            multipart={"file": ("photo.jpg", b"raw image data", "image/jpeg")},
            retry=False,
        )
    assert calls == 1
    await session.aclose()


@pytest.mark.asyncio
async def test_flood_wait_retries_a_read() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True, "result": {"currency": "EUR"}})

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    await client.get_current_account()
    assert calls == 2
    await session.aclose()


@pytest.mark.asyncio
async def test_read_retries_server_error() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(502, json={"ok": False, "error": "GATEWAY"})
        return httpx.Response(200, json={"ok": True, "result": {"currency": "TON"}})

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    assert (await client.get_current_account())["currency"] == "TON"
    assert calls == 2
    await session.aclose()


@pytest.mark.asyncio
async def test_list_and_stats_wrappers_validate_arguments() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"ads": [], "next_offset": None}})

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    await client.get_ads_list(offset="opaque-cursor", limit=8, return_target=True)
    assert b'"offset":"opaque-cursor"' in requests[0].content
    with pytest.raises(AdsApiError, match="LIMIT_INVALID"):
        await client.get_ads_list(limit=101)
    with pytest.raises(AdsApiError, match="STATS_WINDOW_INVALID"):
        await client.get_account_stats(10, 10, 86400)
    with pytest.raises(AdsApiError, match="STATS_WINDOW_TOO_LARGE"):
        await client.get_account_stats(0, 1001 * 86400, 86400)
    await session.aclose()


@pytest.mark.asyncio
async def test_non_json_and_unknown_methods_are_safe_errors() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    session = httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    )
    client = AdsApiClient("token", client=session)
    with pytest.raises(AdsApiError, match="UNSUPPORTED_METHOD"):
        await client.call("imaginaryMethod")
    with pytest.raises(AdsApiError, match="INVALID_JSON"):
        await client.get_current_account()
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"{}",
        b'{"ok":true}',
        b'{"ok":true,"result":null}',
        b'{"ok":true,"result":{}}',
        b'{"ok":true,"result":false}',
    ],
)
async def test_malformed_write_response_is_unknown_and_not_retried(body: bytes) -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        client = AdsApiClient("token", client=session)
        with pytest.raises(AdsApiUnavailable):
            await client.call("createAd", {"title": "demo"}, idempotency_key="same-key")
    assert calls == 1


@pytest.mark.asyncio
async def test_idempotent_request_still_processing_remains_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_wait(_: float) -> None:
        return None

    monkeypatch.setattr("adsbot.ads_api.client.asyncio.sleep", no_wait)
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"ok": False, "error": "IDEMPOTENT_REQUEST_IN_PROGRESS"})

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        client = AdsApiClient("token", client=session)
        with pytest.raises(AdsApiUnavailable, match="IDEMPOTENT_REQUEST_IN_PROGRESS"):
            await client.call(
                "increaseAdBudget", {"ad_id": 1, "amount": "2"}, idempotency_key="key"
            )
    assert calls == 3


@pytest.mark.asyncio
async def test_remote_disconnect_during_delete_is_unknown() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.RemoteProtocolError("disconnected", request=request)

    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        with pytest.raises(AdsApiUnavailable, match="REMOTEPROTOCOLERROR"):
            await AdsApiClient("token", client=session).call("deleteAd", {"ad_id": 1})
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [{}, {"ads": None}, {"ads": [], "next_offset": 0}, {"ads": [{"title": "missing id"}]}])
async def test_malformed_ad_page_is_not_cached_as_empty(result: object) -> None:
    class Client:
        async def get_ads_list(self, **kwargs: object) -> object:
            return result
    service = AdsService(Client())  # type: ignore[arg-type]
    with pytest.raises(AdsApiError, match="INVALID_AD_LIST|INVALID_AD_DATA"):
        await service.list_ads()
    assert service._ads_cache is None


@pytest.mark.asyncio
async def test_ads_and_location_pagination_loop_is_rejected() -> None:
    class Client:
        async def get_ads_list(self, **kwargs: object) -> dict:
            return {"ads": [], "next_offset": "same"}
        async def call(self, method: str, params: dict) -> dict:
            return {"locations": [], "next_offset": "same"}
    service = AdsService(Client())  # type: ignore[arg-type]
    with pytest.raises(AdsApiError, match="PAGINATION_LOOP"):
        await service.list_ads()
    with pytest.raises(AdsApiError, match="PAGINATION_LOOP"):
        await service.target_locations("IR", "Tehran")


@pytest.mark.asyncio
async def test_ad_lookup_reports_empty_page_as_not_found() -> None:
    class Client:
        async def get_ads_by_id(self, ids: list[int], **kwargs: object) -> dict:
            return {"ads": []}
    with pytest.raises(AdsApiError, match="AD_NOT_FOUND"):
        await AdsService(Client()).ad(44)  # type: ignore[arg-type]
