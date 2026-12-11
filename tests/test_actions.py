import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from adsbot.ads_api import AdsApiError, AdsApiUnavailable
from adsbot.config import Settings
from adsbot.db.store import connect, initialize_database, upsert_user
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
        return {"remaining_budget": "100.00"}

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
            return {"website_photo_id": "website-photo-test"}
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
        cursor = await db.execute(
            "SELECT result FROM audit_log WHERE action='upload_photo'"
        )
        assert (await cursor.fetchone())["result"] == "done"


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
    async with connect(settings.database_path) as db:
        cursor = await db.execute("SELECT result FROM audit_log WHERE action='pause'")
        assert (await cursor.fetchone())["result"] == "done"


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
        await db.commit()
    await service.run_deletion_jobs()
    assert [method for method, _, _ in client.calls] == ["decreaseAdBudget"]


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
async def test_delete_waiting_job_can_be_cancelled_by_its_owner(tmp_path: Path) -> None:
    settings, _, service = await setup(tmp_path)
    now = int(time.time())
    async with connect(settings.database_path) as db:
        await db.execute(
            "INSERT INTO deletion_jobs(id,user_id,ad_id,state,run_after,attempts,idempotency_key,created_at) "
            "VALUES('job-2',10,44,'waiting',?,0,'fixed-key',?)",
            (now + 600, now),
        )
        await db.commit()
    assert await service.cancel_deletion_job("job-2", user_id=10)
    assert not await service.cancel_deletion_job("job-2", user_id=20)
