"""مدل‌های ورودی target و اعتبارسنجی سقف‌های مستندشده در plan.md."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PeerRef = int | str


class TargetModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChannelsTarget(TargetModel):
    type: Literal["channels"] = "channels"
    language_codes: list[str] = Field(default_factory=list)
    topic_ids: list[int] = Field(default_factory=list)
    exclude_topic_ids: list[int] = Field(default_factory=list)
    channel_ids: list[PeerRef] = Field(default_factory=list)
    exclude_channel_ids: list[PeerRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_channel_target(self) -> "ChannelsTarget":
        if len(self.language_codes) > 8:
            raise ValueError("حداکثر ۸ زبان برای target کانال مجاز است")
        if len(self.topic_ids) + len(self.exclude_topic_ids) > 20:
            raise ValueError("مجموع موضوع‌های وارد و مستثنا حداکثر ۲۰ است")
        if len(self.channel_ids) + len(self.exclude_channel_ids) > 100:
            raise ValueError("مجموع کانال‌های وارد و مستثنا حداکثر ۱۰۰ است")
        if self.channel_ids and (self.language_codes or self.topic_ids or self.exclude_topic_ids):
            raise ValueError("انتخاب کانال مشخص با زبان یا موضوع ترکیب نمی‌شود")
        if (self.topic_ids or self.exclude_topic_ids) and len(self.language_codes) != 1:
            raise ValueError("برای انتخاب موضوع دقیقاً یک زبان لازم است")
        return self


class UsersTarget(TargetModel):
    type: Literal["users"] = "users"
    country_codes: list[str] = Field(default_factory=list)
    location_ids: list[int] = Field(default_factory=list)
    language_codes: list[str] = Field(default_factory=list)
    topic_ids: list[int] = Field(default_factory=list)
    intersect_topics: bool = False
    exclude_topic_ids: list[int] = Field(default_factory=list)
    channel_ids: list[PeerRef] = Field(default_factory=list)
    exclude_channel_ids: list[PeerRef] = Field(default_factory=list)
    device: Literal["ios", "android", "mobile", "desktop"] | None = None
    exclude_political_channels: bool = False
    political_channels_only: bool = False

    @model_validator(mode="after")
    def validate_users_target(self) -> "UsersTarget":
        if len(self.country_codes) > 8:
            raise ValueError("حداکثر ۸ کشور برای target کاربران مجاز است")
        if len(self.location_ids) > 20:
            raise ValueError("حداکثر ۲۰ موقعیت مجاز است")
        if self.location_ids and len(self.country_codes) != 1:
            raise ValueError("برای موقعیت‌ها دقیقاً یک کشور لازم است")
        if len(self.language_codes) > 8:
            raise ValueError("حداکثر ۸ زبان مجاز است")
        if len(self.topic_ids) + len(self.exclude_topic_ids) > 20:
            raise ValueError("مجموع موضوع‌های وارد و مستثنا حداکثر ۲۰ است")
        if len(self.channel_ids) + len(self.exclude_channel_ids) > 100:
            raise ValueError("مجموع کانال‌های وارد و مستثنا حداکثر ۱۰۰ است")
        if self.exclude_political_channels and self.political_channels_only:
            raise ValueError("دو گزینهٔ کانال‌های سیاسی با هم قابل انتخاب نیستند")
        return self


class BotsTarget(TargetModel):
    type: Literal["bots"] = "bots"
    bot_ids: list[PeerRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_bot_target(self) -> "BotsTarget":
        if len(self.bot_ids) > 100:
            raise ValueError("حداکثر ۱۰۰ ربات مجاز است")
        return self


class SearchTarget(TargetModel):
    type: Literal["search"] = "search"
    search_queries: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_search_target(self) -> "SearchTarget":
        if len(self.search_queries) > 10:
            raise ValueError("حداکثر ۱۰ عبارت جست‌وجو مجاز است")
        return self


AdTarget = Annotated[
    ChannelsTarget | UsersTarget | BotsTarget | SearchTarget,
    Field(discriminator="type"),
]
