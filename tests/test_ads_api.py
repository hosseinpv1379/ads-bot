import httpx
import pytest

from adsbot.ads_api import AdsApiClient, AdsApiError, AdsApiUnavailable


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
    with pytest.raises(AdsApiError):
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
    await client.get_ads_list(offset=10, limit=8, return_target=True)
    assert b'"offset":10' in requests[0].content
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
