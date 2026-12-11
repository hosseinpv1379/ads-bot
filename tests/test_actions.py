import asyncio
import json
import sqlite3
import time
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Any

import httpx
import pytest

from adsbot.ads_api import AdsApiClient, AdsApiError, AdsApiUnavailable
from adsbot.config import Settings
from adsbot.db.store import connect, get_draft, initialize_database, save_draft, upsert_user
from adsbot.domain.enums import UserRole
from adsbot.domain.models import Ad
from adsbot.services.actions import ActionAlreadyHandled, ActionRejected, ActionService


def make_ad(**updates: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "ad_id": 44,
        "title": "Demo",
        "status": "active",
        "currency": "EUR",
        "cpm": "1.25",
        "remaining_budget": "5.00",
        "is_paused": False,
    }
    values.update(updates)
    return values


class FakeClient:
    def __init__(self) -> None:
        self.ad = make_ad()
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.fail_withdraw = False
        self.fail_create_once = False

    async def get_current_account(self) -> dict[str, str]:
        return {"account_id": "account-1", "currency": "EUR", "remaining_budget": "100.00"}

    async def get_ads_by_id(
        self, _: list[int], *, return_target: bool = True
    ) -> list[dict[str, Any]]:
        return [dict(self.ad)]

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        multipart: Any = None,
        retry: bool | None = None,
    ) -> Any:
        params = params or {}
        self.calls.append((method, dict(params), idempotency_key))
        if method == "editAd":
            self.ad.update({key: value for key, value in params.items() if key != "ad_id"})
            return dict(self.ad)
        if method == "decreaseAdBudget" and self.fail_withdraw:
            raise AdsApiError("NOT_ENOUGH_BUDGET")
        if method == "createAd" and self.fail_create_once:
            self.fail_create_once = False
            raise AdsApiUnavailable()
        if method == "createAd":
            return {"ad_id": 99, "title": params["title"]}
        if method == "uploadAdPhoto":
            return {"photo_id": "photo-test"}
        if method == "uploadAdVideo":
            return {"video_id": "video-test"}
        if method == "uploadWebsitePhoto":
            return {"photo_id": "website-photo-test"}
        return {"ok": True}


async def setup(
    tmp_path: Path, *, read_only: bool = False
) -> tuple[Settings, FakeClient, ActionService]:
    settings = Settings(
        bot_token="123:fake",
        admin_ids="10",
        viewer_ids="20",
        read_only=read_only,
        database_path=tmp_path / "adsbot.sqlite3",
    )
    await initialize_database(settings.database_path)
    await upsert_user(settings.database_path, 10, UserRole.ADMIN)
    await upsert_user(settings.database_path, 20, UserRole.VIEWER)
    client = FakeClient()
    return settings, client, ActionService(settings, client)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_existing_database_migrates_without_losing_delete_jobs(tmp_path: Path) -> None:
    database = tmp_path / "old.db"
    migration = files("adsbot.db").joinpath("migrations/001_init.sql").read_text(encoding="utf-8")
    with sqlite3.connect(database) as db:
        db.executescript(migration)
        db.execute("INSERT INTO users(user_id,role) VALUES(10,'admin')")
        db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,idempotency_key,created_at) VALUES('old',10,44,'waiting',1,'key',1)"
        )
    await initialize_database(database)
    async with connect(database) as db:
        row = await (await db.execute("SELECT id,withdraw_amount FROM deletion_jobs")).fetchone()
        version = await (await db.execute("PRAGMA user_version")).fetchone()
    assert row["id"] == "old" and row["withdraw_amount"] is None
    assert version[0] == 4


@pytest.mark.asyncio
async def test_edit_rejects_invalid_schedule_media_and_dates(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    ad = Ad.model_validate({**client.ad, "target": {"type": "bots"}})
    for changes, error in [
        ({"schedule": {"week_hours_mask": [1], "timezone": 0}}, "SCHEDULE_INVALID"),
        ({"photo_id": "photo"}, "MEDIA_TARGET_INVALID"),
        ({"activate_date": 1}, "DATE_INVALID"),
        ({"button": "invalid"}, "BUTTON_INVALID"),
        ({"promote_url": "https://example.com"}, "WEBSITE_NAME_REQUIRED"),
    ]:
        with pytest.raises(ActionRejected, match=error):
            await service.prepare_edit(user_id=10, role=UserRole.ADMIN, ad=ad, changes=changes)
    assert client.calls == []


@pytest.mark.asyncio
async def test_create_rechecks_target_schedule_and_daily_cap(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels"},
        "cpm": "1",
        "initial_budget": "0",
    }
    for changes, error in [
        ({"daily_budget_limit": "51"}, "MAX_AD_BUDGET"),
        ({"target": {"type": "channels", "language_codes": ["fa"] * 9}}, "TARGET_INVALID"),
        (
            {"schedule": {"week_hours_mask": [1] * 7, "use_viewer_timezone": True}},
            "SCHEDULE_INVALID",
        ),
        ({"activate_date": 1}, "DATE_INVALID"),
        ({"button": "buy"}, "BUTTON_INVALID"),
    ]:
        with pytest.raises(ActionRejected, match=error):
            await service.prepare_create(
                user_id=10, role=UserRole.ADMIN, params={**params, **changes}, currency="EUR"
            )
    assert client.calls == []


@pytest.mark.asyncio
async def test_official_news_feed_placement_is_accepted(tmp_path: Path) -> None:
    settings, _, service = await setup(tmp_path)
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "news_feed",
        "target": {"type": "users", "country_codes": []},
        "cpm": "1",
        "initial_budget": "0",
    }
    action_id = await service.prepare_create(
        user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
    )
    async with connect(settings.database_path) as db:
        row = await (
            await db.execute("SELECT payload_json FROM pending_actions WHERE id=?", (action_id,))
        ).fetchone()
    assert json.loads(row["payload_json"])["params"]["placement"] == "news_feed"


@pytest.mark.asyncio
async def test_read_only_and_viewer_cannot_prepare_writes(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path, read_only=True)
    with pytest.raises(ActionRejected, match="READ_ONLY"):
        await service.prepare(
            user_id=10, role=UserRole.ADMIN, kind="pause", ad=Ad.model_validate(client.ad)
        )
    with pytest.raises(ActionRejected, match="ADMIN_REQUIRED"):
        await service.prepare(
            user_id=20, role=UserRole.VIEWER, kind="pause", ad=Ad.model_validate(client.ad)
        )
    with pytest.raises(ActionRejected, match="READ_ONLY"):
        await service.upload_media(
            user_id=10,
            role=UserRole.ADMIN,
            media_kind="photo",
            filename="photo.jpg",
            data=b"image",
            mime_type="image/jpeg",
        )
    assert client.calls == []


@pytest.mark.asyncio
async def test_read_only_blocks_background_writes_and_periodic_reconcile_preserves_live_action(
    tmp_path: Path,
) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="pause", ad=Ad.model_validate(client.ad)
    )
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='executing' WHERE id=?", (action_id,))
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) VALUES('readonly-job',10,44,'pausing',?,0,'key',?)",
            (now - 1, now),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()
    await service.reconcile_unknown_actions()
    async with connect(settings.database_path) as db:
        row = await (
            await db.execute("SELECT status FROM pending_actions WHERE id=?", (action_id,))
        ).fetchone()
        assert row["status"] == "executing"
    settings.read_only = True
    await service.reconcile_unknown_actions(recover_interrupted=True)
    await service.run_deletion_jobs()
    assert client.calls == []
    async with connect(settings.database_path) as db:
        row = await (
            await db.execute("SELECT status FROM pending_actions WHERE id=?", (action_id,))
        ).fetchone()
        assert row["status"] == "unknown"


@pytest.mark.asyncio
async def test_concurrent_topup_preparations_reserve_daily_limit_atomically(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    ad = Ad.model_validate(client.ad)

    async def prepare() -> str:
        return await service.prepare(
            user_id=10, role=UserRole.ADMIN, kind="increase_budget", ad=ad, amount=Decimal("40")
        )

    results = await asyncio.gather(prepare(), prepare(), prepare(), return_exceptions=True)
    assert sum(isinstance(item, str) for item in results) == 2
    assert (
        sum(isinstance(item, ActionRejected) and str(item) == "MAX_DAILY_TOPUP" for item in results)
        == 1
    )


@pytest.mark.asyncio
async def test_withdrawal_retry_reuses_original_amount(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    now = int(time.time())
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="7.00")
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at,withdraw_amount,withdraw_started_at) VALUES('retry-job',10,44,'unknown',?,1,'fixed-key',?,'5.00',?)",
            (now - 1, now - 700, now - 100),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()
    client.fail_withdraw = True
    await service.run_deletion_jobs()
    assert client.calls[0] == ("decreaseAdBudget", {"ad_id": 44, "amount": "5.00"}, "fixed-key")
    assert not any(method == "deleteAd" for method, _, _ in client.calls)


@pytest.mark.asyncio
async def test_claimed_delete_job_cannot_be_cancelled_mid_execution(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) VALUES('claimed',10,44,'waiting',?,0,'key',?)",
            (now - 1, now - 700),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()
    entered, proceed = asyncio.Event(), asyncio.Event()
    original = client.get_ads_by_id

    async def delayed(ad_ids: list[int], *, return_target: bool = True) -> list[dict[str, Any]]:
        entered.set()
        await proceed.wait()
        return await original(ad_ids, return_target=return_target)

    client.get_ads_by_id = delayed  # type: ignore[method-assign]
    task = asyncio.create_task(service.run_deletion_jobs())
    await entered.wait()
    assert not await service.cancel_deletion_job("claimed", user_id=10)
    proceed.set()
    await task


@pytest.mark.asyncio
async def test_reconciled_pause_is_marked_done(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="pause", ad=Ad.model_validate(client.ad)
    )
    async with connect(settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (action_id,))
        await db.commit()
    client.ad["is_paused"] = True
    result = await service.reconcile_unknown_actions()
    assert result[0]["state"] == "done"
    async with connect(settings.database_path) as db:
        row = await (
            await db.execute("SELECT status FROM pending_actions WHERE id=?", (action_id,))
        ).fetchone()
        assert row["status"] == "done"
    assert await service.reconcile_unknown_actions() == []


@pytest.mark.asyncio
async def test_reconciliation_identifies_applied_edit_without_resending(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare_edit(
        user_id=10,
        role=UserRole.ADMIN,
        ad=Ad.model_validate(client.ad),
        changes={"title": "Updated"},
    )
    async with connect(settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (action_id,))
        await db.commit()
    client.ad["title"] = "Updated"
    result = await service.reconcile_unknown_actions()
    assert result[0]["state"] == "done" and not client.calls
    assert await service.status(action_id, user_id=10) == "done"


@pytest.mark.asyncio
async def test_reconciliation_does_not_overwrite_unrelated_ad_changes(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare_edit(
        user_id=10,
        role=UserRole.ADMIN,
        ad=Ad.model_validate(client.ad),
        changes={"title": "Updated"},
    )
    async with connect(settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (action_id,))
        await db.commit()
    client.ad["cpm"] = "2.00"
    result = await service.reconcile_unknown_actions()
    assert result[0]["state"] == "unknown" and not client.calls


def test_applied_edit_comparison_handles_api_defaults_and_minute_rounding() -> None:
    from adsbot.services.actions import edit_changes_applied

    ad = Ad.model_validate(
        make_ad(
            activate_date=1_800_000_000,
            impression_frequency=None,
            show_userpic=None,
            photo={"photo_id": "p"},
        )
    )
    assert edit_changes_applied(
        ad,
        {
            "activate_date": 1_800_000_045,
            "impression_frequency": 1,
            "show_userpic": False,
            "photo_id": "p",
        },
    )
    assert not edit_changes_applied(ad, {"photo_id": "other"})


@pytest.mark.asyncio
async def test_reconciled_topup_counts_once_toward_daily_limit(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    settings.max_ad_budget = Decimal("100")
    client.fail_create_once = True
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels"},
        "cpm": "1",
        "initial_budget": "60",
    }
    action_id = await service.prepare_create(
        user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
    )
    assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == "unknown"
    assert (await service.reconcile_unknown_actions())[0]["state"] == "done"
    await service.prepare(
        user_id=10,
        role=UserRole.ADMIN,
        kind="increase_budget",
        ad=Ad.model_validate(client.ad),
        amount=Decimal("40"),
    )


@pytest.mark.asyncio
async def test_media_upload_is_admin_only_and_audited(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    media_id = await service.upload_media(
        user_id=10,
        role=UserRole.ADMIN,
        media_kind="photo",
        filename="photo.jpg",
        data=b"image-bytes",
        mime_type="image/jpeg",
    )
    assert media_id == "photo-test"
    assert client.calls[-1][0] == "uploadAdPhoto"
    with pytest.raises(ActionRejected, match="ADMIN_REQUIRED"):
        await service.upload_media(
            user_id=20,
            role=UserRole.VIEWER,
            media_kind="photo",
            filename="photo.jpg",
            data=b"image-bytes",
            mime_type="image/jpeg",
        )
    async with connect(settings.database_path) as db:
        cursor = await db.execute("SELECT result FROM audit_log WHERE action='upload_photo'")
        assert (await cursor.fetchone())["result"] == "done"


@pytest.mark.asyncio
async def test_website_photo_upload_uses_documented_response_field(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    media_id = await service.upload_media(
        user_id=10,
        role=UserRole.ADMIN,
        media_kind="website_photo",
        filename="website.jpg",
        data=b"image-bytes",
        mime_type="image/jpeg",
    )
    assert media_id == "website-photo-test"
    assert client.calls[-1][0] == "uploadWebsitePhoto"


@pytest.mark.asyncio
async def test_confirmation_is_single_use_and_audited(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="pause", ad=Ad.model_validate(client.ad)
    )
    assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == "done"
    with pytest.raises(ActionAlreadyHandled):
        await service.execute(action_id, user_id=10, role=UserRole.ADMIN)
    assert sum(method == "editAd" for method, _, _ in client.calls) == 1
    assert client.calls[-1][1] == {"ad_id": 44, "is_paused": True}
    async with connect(settings.database_path) as db:
        cursor = await db.execute("SELECT result FROM audit_log WHERE action='pause'")
        assert (await cursor.fetchone())["result"] == "done"


@pytest.mark.asyncio
async def test_concurrent_budget_confirmation_makes_one_transfer(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10,
        role=UserRole.ADMIN,
        kind="increase_budget",
        ad=Ad.model_validate(client.ad),
        amount=Decimal("2"),
    )
    results = await asyncio.gather(
        service.execute(action_id, user_id=10, role=UserRole.ADMIN),
        service.execute(action_id, user_id=10, role=UserRole.ADMIN),
        return_exceptions=True,
    )
    assert results.count("done") == 1
    assert sum(isinstance(result, ActionAlreadyHandled) for result in results) == 1
    calls = [call for call in client.calls if call[0] == "increaseAdBudget"]
    assert len(calls) == 1 and calls[0][1] == {"ad_id": 44, "amount": "2"} and calls[0][2]
    async with connect(settings.database_path) as db:
        rows = await (
            await db.execute("SELECT result FROM audit_log WHERE action='increase_budget'")
        ).fetchall()
    assert [row["result"] for row in rows] == ["done"]


@pytest.mark.asyncio
async def test_read_only_blocks_previously_prepared_confirmation(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10,
        role=UserRole.ADMIN,
        kind="increase_budget",
        ad=Ad.model_validate(client.ad),
        amount=Decimal("2"),
    )
    settings.read_only = True
    with pytest.raises(ActionRejected, match="READ_ONLY"):
        await service.execute(action_id, user_id=10, role=UserRole.ADMIN)
    assert not client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account, expected",
    [
        ({"currency": "EUR", "remaining_budget": "1"}, "NOT_ENOUGH_BUDGET"),
        ({"currency": "TON", "remaining_budget": "100"}, "ACCOUNT_CURRENCY_MISMATCH"),
        ({"currency": "EUR"}, "ACCOUNT_DATA_INVALID"),
        ({"currency": "EUR", "remaining_budget": "NaN"}, "ACCOUNT_DATA_INVALID"),
    ],
)
async def test_topup_rechecks_account_before_sending(
    tmp_path: Path, account: dict[str, str], expected: str
) -> None:
    _, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10,
        role=UserRole.ADMIN,
        kind="increase_budget",
        ad=Ad.model_validate(client.ad),
        amount=Decimal("2"),
    )

    async def current_account() -> dict[str, str]:
        return {"account_id": "account-1", **account}

    client.get_current_account = current_account  # type: ignore[method-assign]
    assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == f"failed:{expected}"
    assert not client.calls


@pytest.mark.asyncio
async def test_preflight_timeout_is_failed_without_later_replaying_write(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10,
        role=UserRole.ADMIN,
        kind="increase_budget",
        ad=Ad.model_validate(client.ad),
        amount=Decimal("2"),
    )

    async def unavailable() -> dict[str, str]:
        raise AdsApiUnavailable()

    client.get_current_account = unavailable  # type: ignore[method-assign]
    assert (
        await service.execute(action_id, user_id=10, role=UserRole.ADMIN)
        == "failed:ACCOUNT_CHECK_UNAVAILABLE"
    )
    assert await service.status(action_id, user_id=10) == "failed"
    assert await service.reconcile_unknown_actions() == [] and not client.calls


@pytest.mark.asyncio
async def test_create_with_initial_budget_rechecks_balance_at_confirmation(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels"},
        "cpm": "1",
        "initial_budget": "10",
    }
    action_id = await service.prepare_create(
        user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
    )

    async def lower_balance() -> dict[str, str]:
        return {"account_id": "account-1", "currency": "EUR", "remaining_budget": "5"}

    client.get_current_account = lower_balance  # type: ignore[method-assign]
    assert (
        await service.execute(action_id, user_id=10, role=UserRole.ADMIN)
        == "failed:NOT_ENOUGH_BUDGET"
    )
    assert not client.calls


@pytest.mark.asyncio
async def test_create_unknown_is_reconciled_with_same_idempotency_key(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    client.fail_create_once = True
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels", "language_codes": ["fa"]},
        "cpm": "1.25",
        "initial_budget": "0",
        "daily_budget_limit": "0",
        "is_paused": True,
    }
    action_id = await service.prepare_create(
        user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
    )
    assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == "unknown"
    notifications = await service.reconcile_unknown_actions()
    assert notifications[0]["state"] == "done"
    create_calls = [call for call in client.calls if call[0] == "createAd"]
    assert len(create_calls) == 2
    assert create_calls[0][2] == create_calls[1][2]


@pytest.mark.asyncio
async def test_malformed_create_response_keeps_action_unknown_and_reuses_key(
    tmp_path: Path,
) -> None:
    settings, _, _ = await setup(tmp_path)
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/getCurrentAccount":
            return httpx.Response(200, json={"ok": True, "result": {"account_id": "account-1"}})
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, content=b"incomplete")
        return httpx.Response(200, json={"ok": True, "result": {"ad_id": 99}})

    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels"},
        "cpm": "1",
        "initial_budget": "0",
    }
    async with httpx.AsyncClient(
        base_url="https://promoteapi.telegram.org", transport=httpx.MockTransport(handler)
    ) as session:
        service = ActionService(settings, AdsApiClient("token", client=session))
        action_id = await service.prepare_create(
            user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
        )
        await save_draft(settings.database_path, 10, "preview", {"action_id": action_id})
        assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == "unknown"
        assert await get_draft(settings.database_path, 10) is not None
        async with connect(settings.database_path) as db:
            row = await (
                await db.execute("SELECT status FROM pending_actions WHERE id=?", (action_id,))
            ).fetchone()
            assert row["status"] == "unknown"
        assert (await service.reconcile_unknown_actions())[0]["state"] == "done"
        assert await get_draft(settings.database_path, 10) is None
        assert await service.created_ad_id(action_id, user_id=10) == 99
        assert await service.created_ad_id(action_id, user_id=20) is None
    assert len(requests) == 2
    assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
    assert requests[0].content == requests[1].content


@pytest.mark.asyncio
async def test_reconciled_action_does_not_remove_unrelated_draft(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="pause", ad=Ad.model_validate(client.ad)
    )
    await save_draft(settings.database_path, 10, "title", {"title": "new draft"})
    assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == "done"
    assert await get_draft(settings.database_path, 10) == ("title", {"title": "new draft"})


@pytest.mark.asyncio
async def test_failed_budget_withdrawal_never_deletes_ad(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="5.00")
    client.fail_withdraw = True
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) "
            "VALUES('job-1',10,44,'waiting',?,0,'fixed-key',?)",
            (now - 1, now - 700),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()
    await service.run_deletion_jobs()
    assert [method for method, _, _ in client.calls] == ["decreaseAdBudget"]


@pytest.mark.asyncio
async def test_delete_pause_clears_scheduled_activation_and_waits_from_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, client, service = await setup(tmp_path)
    clock = [1_000_000]
    monkeypatch.setattr("adsbot.services.actions.time.time", lambda: clock[0])
    client.ad = make_ad(is_paused=True, activate_date=clock[0] + 900)

    async def delayed(
        method: str, params: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        client.calls.append((method, params or {}, None))
        clock[0] += 300
        return dict(client.ad)

    client.call = delayed  # type: ignore[method-assign]
    job = await service.confirm_delete(
        user_id=10, role=UserRole.ADMIN, ad=Ad.model_validate(client.ad), typed_ad_id="44"
    )
    assert client.calls == [("editAd", {"ad_id": 44, "is_paused": True}, None)]
    async with connect(settings.database_path) as db:
        row = await (
            await db.execute("SELECT run_after,state FROM deletion_jobs WHERE id=?", (job,))
        ).fetchone()
    assert row["state"] == "waiting" and row["run_after"] == clock[0] + 660


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ad_changes",
    [
        {"is_paused": None, "status": "in_review"},
        {"is_paused": True, "activate_date": 2_000_000_000},
    ],
)
async def test_delete_cancels_when_ad_may_reactivate(
    tmp_path: Path, ad_changes: dict[str, Any]
) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(**ad_changes)
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) VALUES('reactivated',10,44,'waiting',?,0,'key',?)",
            (now - 1, now - 700),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()
    events = await service.run_deletion_jobs()
    assert events[0]["state"] == "cancelled" and client.calls == []


@pytest.mark.asyncio
async def test_manual_withdraw_fails_if_balance_becomes_unknown(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="5")
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO audit_log(at,user_id,action,ad_id,result,detail_json) VALUES(?,10,'pause',44,'done',?)",
            (now - 601, json.dumps({"account_id": "account-1"})),
        )
        await db.commit()
    action = await service.prepare(
        user_id=10,
        role=UserRole.ADMIN,
        kind="decrease_budget",
        ad=Ad.model_validate(client.ad),
        amount=Decimal("2"),
    )
    client.ad["remaining_budget"] = None
    assert await service.execute(action, user_id=10, role=UserRole.ADMIN) == "failed:BUDGET_UNKNOWN"
    assert not client.calls


@pytest.mark.asyncio
async def test_delete_stops_if_ad_reactivates_after_withdrawal(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="5")
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) VALUES('reactivated-after',10,44,'waiting',?,0,'key',?)",
            (now - 1, now - 700),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()

    async def withdraw(
        method: str, params: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        client.calls.append((method, params or {}, None))
        client.ad.update({"remaining_budget": "0", "is_paused": False, "status": "active"})
        return dict(client.ad)

    client.call = withdraw  # type: ignore[method-assign]
    events = await service.run_deletion_jobs()
    assert events[0]["state"] == "cancelled"
    assert [method for method, _, _ in client.calls] == ["decreaseAdBudget"]


@pytest.mark.asyncio
async def test_uncertain_withdrawal_remains_open_and_manual_retry_keeps_key(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="5")
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) VALUES('uncertain',10,44,'waiting',?,4,'stable-key',?)",
            (now - 1, now - 700),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()

    async def lost(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        **_: Any,
    ) -> Any:
        client.calls.append((method, params or {}, idempotency_key))
        raise AdsApiUnavailable()

    client.call = lost  # type: ignore[method-assign]
    events = await service.run_deletion_jobs()
    assert events[0]["state"] == "unknown"
    jobs = await service.list_deletion_jobs(user_id=10)
    assert jobs[0]["state"] == "manual_review"
    with pytest.raises(ActionRejected, match="DELETE_ALREADY_QUEUED"):
        await service.confirm_delete(
            user_id=10, role=UserRole.ADMIN, ad=Ad.model_validate(client.ad), typed_ad_id="44"
        )
    assert not await service.retry_deletion_job("uncertain", user_id=20, role=UserRole.ADMIN)
    settings.read_only = True
    with pytest.raises(ActionRejected, match="READ_ONLY"):
        await service.retry_deletion_job("uncertain", user_id=10, role=UserRole.ADMIN)
    assert (await service.list_deletion_jobs(user_id=10))[0]["state"] == "manual_review"
    settings.read_only = False
    assert await service.retry_deletion_job("uncertain", user_id=10, role=UserRole.ADMIN)
    await service.run_deletion_jobs()
    assert len(client.calls) == 2
    assert (
        client.calls[0]
        == client.calls[1]
        == ("decreaseAdBudget", {"ad_id": 44, "amount": "5"}, "stable-key")
    )


@pytest.mark.asyncio
async def test_expired_unknown_withdrawal_never_sends_new_key(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="5")
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at,withdraw_amount,withdraw_started_at) VALUES('expired-key',10,44,'unknown',?,1,'key',?,'5',?)",
            (now - 1, now - 90000, now - 86401),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()
    events = await service.run_deletion_jobs()
    assert events[0]["state"] == "unknown" and events[0]["error"] == "WITHDRAW_KEY_EXPIRED"
    assert (await service.list_deletion_jobs(user_id=10))[0]["state"] == "manual_review"
    assert client.calls == []


@pytest.mark.asyncio
async def test_interrupted_pause_is_recovered_before_delete_delay(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) "
            "VALUES('job-pause',10,44,'pausing',?,0,'fixed-key',?)",
            (now - 1, now - 10),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()

    await service.run_deletion_jobs()

    assert [method for method, _, _ in client.calls] == ["editAd"]
    async with connect(settings.database_path) as db:
        cursor = await db.execute("SELECT state,run_after FROM deletion_jobs WHERE id='job-pause'")
        row = await cursor.fetchone()
        assert row["state"] == "waiting"
        assert row["run_after"] >= now + 650


@pytest.mark.asyncio
async def test_unknown_remaining_budget_fails_closed(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget=None)
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) "
            "VALUES('job-unknown-budget',10,44,'waiting',?,0,'fixed-key',?)",
            (now - 1, now - 700),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()

    notifications = await service.run_deletion_jobs()

    assert client.calls == []
    assert notifications[0]["error"] == "BUDGET_UNKNOWN"
    async with connect(settings.database_path) as db:
        cursor = await db.execute(
            "SELECT state,error_code FROM deletion_jobs WHERE id='job-unknown-budget'"
        )
        row = await cursor.fetchone()
        assert row["state"] == "failed"
        assert row["error_code"] == "BUDGET_UNKNOWN"


@pytest.mark.asyncio
async def test_pending_initial_budget_counts_toward_daily_topup(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    settings.max_ad_budget = Decimal("100")
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels", "language_codes": ["fa"]},
        "cpm": "1.25",
        "initial_budget": "80",
    }
    await service.prepare_create(user_id=10, role=UserRole.ADMIN, params=params, currency="EUR")

    with pytest.raises(ActionRejected, match="MAX_DAILY_TOPUP"):
        await service.prepare(
            user_id=10,
            role=UserRole.ADMIN,
            kind="increase_budget",
            ad=Ad.model_validate(client.ad),
            amount=Decimal("30"),
        )


@pytest.mark.asyncio
async def test_expired_pending_confirmation_does_not_reserve_budget(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    settings.max_ad_budget = Decimal("100")
    params = {
        "title": "Demo",
        "text": "Text",
        "promote_url": "https://t.me/demo",
        "placement": "channel_post",
        "target": {"type": "channels"},
        "cpm": "1",
        "initial_budget": "80",
    }
    action = await service.prepare_create(
        user_id=10, role=UserRole.ADMIN, params=params, currency="EUR"
    )
    async with connect(settings.database_path) as db:
        await db.execute(
            "UPDATE pending_actions SET expires_at=? WHERE id=?", (int(time.time()) - 1, action)
        )
        await db.commit()
    await service.prepare(
        user_id=10,
        role=UserRole.ADMIN,
        kind="increase_budget",
        ad=Ad.model_validate(client.ad),
        amount=Decimal("30"),
    )


@pytest.mark.asyncio
async def test_delete_waiting_job_can_be_cancelled_by_its_owner(tmp_path: Path) -> None:
    settings, _, service = await setup(tmp_path)
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) "
            "VALUES('job-2',10,44,'waiting',?,0,'fixed-key',?)",
            (now + 600, now),
        )
        await db.execute("UPDATE deletion_jobs SET account_id='account-1' WHERE account_id IS NULL")
        await db.commit()
    assert await service.cancel_deletion_job("job-2", user_id=10)
    assert not await service.cancel_deletion_job("job-2", user_id=20)


@pytest.mark.asyncio
async def test_changed_account_blocks_pending_and_unknown_actions(tmp_path: Path) -> None:
    _, client, service = await setup(tmp_path)
    ad = Ad.model_validate(client.ad)
    pending = await service.prepare(user_id=10, role=UserRole.ADMIN, kind="pause", ad=ad)
    unknown = await service.prepare(user_id=10, role=UserRole.ADMIN, kind="pause", ad=ad)
    async with connect(service.settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (unknown,))
        await db.commit()

    async def other_account() -> dict[str, str]:
        return {"account_id": "account-2", "currency": "EUR", "remaining_budget": "100"}

    client.get_current_account = other_account  # type: ignore[method-assign]
    assert await service.execute(pending, user_id=10, role=UserRole.ADMIN) == "failed:ACCOUNT_CHANGED"
    alerts = await service.reconcile_unknown_actions()
    assert alerts[0]["state"] == "unknown" and alerts[0]["error"] == "ACCOUNT_CHANGED"
    assert not client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", [None, "other-account"])
async def test_delete_job_with_missing_or_changed_account_is_held(
    tmp_path: Path, account_id: str | None
) -> None:
    settings, client, service = await setup(tmp_path)
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,idempotency_key,created_at,account_id) VALUES('bound',10,44,'waiting',?,'key',?,?)",
            (now - 1, now - 700, account_id),
        )
        await db.commit()
    events = await service.run_deletion_jobs()
    assert events[0]["error"] == ("ACCOUNT_BINDING_MISSING" if account_id is None else "ACCOUNT_CHANGED")
    async with connect(settings.database_path) as db:
        row = await (await db.execute("SELECT state FROM deletion_jobs WHERE id='bound'")).fetchone()
    assert row["state"] == "manual_review" and not client.calls


@pytest.mark.asyncio
async def test_removed_admin_cannot_trigger_background_writes(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="pause", ad=Ad.model_validate(client.ad)
    )
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (action_id,))
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,idempotency_key,created_at,account_id) VALUES('revoked',10,44,'waiting',?,'key',?,'account-1')",
            (now - 1, now - 700),
        )
        await db.commit()
    settings.admin_ids = "11"
    await service.reconcile_unknown_actions()
    await service.run_deletion_jobs()
    async with connect(settings.database_path) as db:
        job = await (await db.execute("SELECT state,error_code FROM deletion_jobs WHERE id='revoked'")).fetchone()
        action = await (await db.execute("SELECT status FROM pending_actions WHERE id=?", (action_id,))).fetchone()
    assert job["state"] == "manual_review" and job["error_code"] == "ADMIN_REQUIRED"
    assert action["status"] == "unknown" and not client.calls


@pytest.mark.asyncio
async def test_concurrent_reconciliation_claims_edit_before_resending(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare_edit(
        user_id=10, role=UserRole.ADMIN, ad=Ad.model_validate(client.ad), changes={"title": "Updated"}
    )
    async with connect(settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (action_id,))
        await db.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    original_call = client.call
    async def delayed_call(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await original_call(method, params, **kwargs)
    client.call = delayed_call  # type: ignore[method-assign]
    first = asyncio.create_task(service.reconcile_unknown_actions())
    await entered.wait()
    await service.reconcile_unknown_actions()
    release.set()
    await first
    assert len(client.calls) == 1 and client.calls[0][0] == "editAd"
    assert await service.status(action_id, user_id=10) == "done"


@pytest.mark.asyncio
async def test_resume_reconciliation_requires_explicit_unpaused_state(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(is_paused=True, status="stopped")
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="resume", ad=Ad.model_validate(client.ad)
    )
    async with connect(settings.database_path) as db:
        await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (action_id,))
        await db.commit()
    client.ad["is_paused"] = None
    alerts = await service.reconcile_unknown_actions()
    assert alerts[0]["state"] == "unknown"
    assert await service.status(action_id, user_id=10) == "unknown" and not client.calls


@pytest.mark.asyncio
async def test_slow_initial_pause_cannot_overlap_deletion_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, client, service = await setup(tmp_path)
    clock = [1_000_000]
    monkeypatch.setattr("adsbot.services.actions.time.time", lambda: clock[0])
    entered, release = asyncio.Event(), asyncio.Event()
    original_call = client.call

    async def delayed_call(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await original_call(method, params, **kwargs)

    client.call = delayed_call  # type: ignore[method-assign]
    confirm = asyncio.create_task(service.confirm_delete(
        user_id=10, role=UserRole.ADMIN, ad=Ad.model_validate(client.ad), typed_ad_id="44"
    ))
    await entered.wait()
    clock[0] += 180
    runner = asyncio.create_task(service.run_deletion_jobs())
    await asyncio.sleep(0)
    assert not runner.done() and not client.calls
    release.set()
    job_id = await confirm
    await runner
    async with connect(settings.database_path) as db:
        job = await (await db.execute("SELECT state,run_after FROM deletion_jobs WHERE id=?", (job_id,))).fetchone()
    assert job["state"] == "waiting" and job["run_after"] == clock[0] + 660
    assert len(client.calls) == 1 and client.calls[0][0] == "editAd"


@pytest.mark.asyncio
async def test_slow_delete_runner_does_not_overlap_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, client, service = await setup(tmp_path)
    clock = [1_000_000]
    monkeypatch.setattr("adsbot.services.actions.time.time", lambda: clock[0])
    client.ad = make_ad(is_paused=True, status="stopped", remaining_budget="0")
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,idempotency_key,created_at,account_id) VALUES('slow',10,44,'waiting',?,'key',?,'account-1')",
            (clock[0] - 1, clock[0] - 700),
        )
        await db.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    original_call = client.call

    async def delayed_call(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await original_call(method, params, **kwargs)

    client.call = delayed_call  # type: ignore[method-assign]
    first = asyncio.create_task(service.run_deletion_jobs())
    await entered.wait()
    clock[0] += 180
    second = asyncio.create_task(service.run_deletion_jobs())
    await asyncio.sleep(0)
    assert not second.done() and not client.calls
    release.set()
    await asyncio.gather(first, second)
    assert [call[0] for call in client.calls] == ["deleteAd"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_reconciliation", [False, True])
async def test_idempotency_mismatch_is_held_without_automatic_resend(
    tmp_path: Path, during_reconciliation: bool
) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="increase_budget",
        ad=Ad.model_validate(client.ad), amount=Decimal("2")
    )
    if during_reconciliation:
        async with connect(settings.database_path) as db:
            await db.execute("UPDATE pending_actions SET status='unknown' WHERE id=?", (action_id,))
            await db.commit()
    calls: list[str] = []
    async def mismatch(method: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(method)
        raise AdsApiError("IDEMPOTENT_PARAM_MISMATCH")
    client.call = mismatch  # type: ignore[method-assign]
    if during_reconciliation:
        events = await service.reconcile_unknown_actions()
        assert events[0]["state"] == "unknown"
    else:
        assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == "unknown"
    assert await service.status(action_id, user_id=10) == "unknown"
    events = await service.reconcile_unknown_actions()
    assert events[0]["error"] == "IDEMPOTENT_PARAM_MISMATCH"
    assert calls == ["increaseAdBudget"]


@pytest.mark.asyncio
async def test_key_replay_stops_before_server_deduplication_expires(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    action_id = await service.prepare(
        user_id=10, role=UserRole.ADMIN, kind="increase_budget",
        ad=Ad.model_validate(client.ad), amount=Decimal("2")
    )
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "UPDATE pending_actions SET status='unknown',created_at=? WHERE id=?",
            (now - 86200, action_id),
        )
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,idempotency_key,created_at,account_id,withdraw_amount,withdraw_started_at) VALUES('near-expiry',10,44,'unknown',?,'key',?,'account-1','5',?)",
            (now - 1, now - 86200, now - 86200),
        )
        await db.commit()
    client.ad.update(is_paused=True, status="stopped", remaining_budget="5")
    assert (await service.reconcile_unknown_actions())[0]["state"] == "unknown"
    assert (await service.run_deletion_jobs())[0]["error"] == "WITHDRAW_KEY_EXPIRED"
    assert not client.calls


@pytest.mark.asyncio
async def test_manual_withdraw_requires_pause_from_same_account(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="5")
    now = int(time.time())
    async with connect(settings.database_path) as db:
        for detail in (None, json.dumps({"account_id": "other-account"}), "invalid json"):
            await db.execute(
                "INSERT INTO audit_log(at,user_id,action,ad_id,result,detail_json) VALUES(?,10,'pause',44,'done',?)",
                (now - 700, detail),
            )
        await db.commit()
    with pytest.raises(ActionRejected, match="AD_NOT_INACTIVE_LONG_ENOUGH"):
        await service.prepare(user_id=10, role=UserRole.ADMIN, kind="decrease_budget", ad=Ad.model_validate(client.ad), amount=Decimal("2"))
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO audit_log(at,user_id,action,ad_id,result,detail_json) VALUES(?,10,'pause',44,'done',?)",
            (now - 700, json.dumps({"account_id": "account-1"})),
        )
        await db.commit()
    action_id = await service.prepare(user_id=10, role=UserRole.ADMIN, kind="decrease_budget", ad=Ad.model_validate(client.ad), amount=Decimal("2"))
    assert await service.status(action_id, user_id=10) == "pending"


@pytest.mark.asyncio
async def test_manual_withdraw_rechecks_pause_time_at_confirmation(tmp_path: Path) -> None:
    settings, client, service = await setup(tmp_path)
    client.ad = make_ad(status="stopped", is_paused=True, remaining_budget="5")
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO audit_log(at,user_id,action,ad_id,result,detail_json) VALUES(?,10,'pause',44,'done',?)",
            (now - 700, json.dumps({"account_id": "account-1"})),
        )
        await db.commit()
    action_id = await service.prepare(user_id=10, role=UserRole.ADMIN, kind="decrease_budget", ad=Ad.model_validate(client.ad), amount=Decimal("2"))
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO audit_log(at,user_id,action,ad_id,result,detail_json) VALUES(?,10,'pause',44,'done',?)",
            (now - 30, json.dumps({"account_id": "account-1"})),
        )
        await db.commit()
    assert await service.execute(action_id, user_id=10, role=UserRole.ADMIN) == "failed:AD_NOT_INACTIVE_LONG_ENOUGH"
    assert not client.calls
