"""مدل‌های دامنه برای پاسخ‌های خواندنی Ads API."""

from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class DomainModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class Account(DomainModel):
    account_id: str | None = None
    title: str | None = None
    currency: str
    spent_budget: Decimal = Decimal("0")
    remaining_budget: Decimal = Decimal("0")
    ads_budget: Decimal = Decimal("0")


class DeclineReason(DomainModel):
    text: str | None = None
    description_html: str | None = None


class Media(DomainModel):
    photo_id: str | None = None
    video_id: str | None = None
    photo_url: str | None = None
    video_url: str | None = None


class AdSchedule(DomainModel):
    week_hours_mask: list[int] = Field(default_factory=list)
    timezone: int | None = None
    use_viewer_timezone: bool = False


class Ad(DomainModel):
    ad_id: int
    title: str
    text: str | None = None
    promote_url: str | None = None
    placement: str | None = None
    status: str
    decline_reason: DeclineReason | None = None
    target: dict[str, Any] | None = None
    photo: Media | None = None
    video: Media | None = None
    website_name: str | None = None
    website_photo: Media | None = None
    button: str | None = None
    conversion_event_id: int | None = None
    additional_info: str | None = None
    show_userpic: bool | None = None
    impression_frequency: int | None = None
    currency: str | None = None
    cpm: Decimal | None = None
    spent_budget: Decimal | None = None
    remaining_budget: Decimal | None = None
    daily_spent_budget: Decimal | None = None
    daily_budget_limit: Decimal | None = None
    views: int | None = None
    clicks: int | None = None
    opens: int | None = None
    actions: int | None = None
    action_type: str | None = None
    is_paused: bool | None = None
    activate_date: int | None = None
    deactivate_date: int | None = None
    schedule: AdSchedule | None = None
    created_date: int | None = None

    @property
    def ctr(self) -> Decimal | None:
        if not self.views or self.clicks is None:
            return None
        return Decimal(self.clicks) / Decimal(self.views)

    @property
    def is_active(self) -> bool:
        return self.status == "active"


class AdPage(DomainModel):
    ads: list[Ad] = Field(default_factory=list)
    next_offset: int | str | None = None
    total_count: int | None = None


class AdStatItem(DomainModel):
    from_time: int
    to_time: int
    views: int = 0
    opens: int = 0
    clicks: int = 0
    actions: int = 0
    currency: str
    spent_budget: Decimal = Decimal("0")

    @property
    def ctr(self) -> Decimal | None:
        if self.views <= 0:
            return None
        return Decimal(self.clicks) / Decimal(self.views)


class AccountReportItem(DomainModel):
    ad_id: int
    ad_title: str
    ad_is_deleted: bool = False
    views: int = 0
    opens: int = 0
    clicks: int = 0
    actions: int = 0
    currency: str
    spent_budget: Decimal = Decimal("0")
