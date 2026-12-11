"""مدل‌های ورودی target و اعتبارسنجی سقف‌های مستندشده در plan.md."""

from collections.abc import Mapping
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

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


def target_from_api(target: Mapping[str, Any]) -> dict[str, Any]:
    """Convert returned AdTarget objects to InputAdTarget without dropping restrictions."""
    nested = {
        "languages": ("language_codes", "language_code"),
        "countries": ("country_codes", "country_code"),
        "locations": ("location_ids", "location_id"),
        "topics": ("topic_ids", "topic_id"),
        "exclude_topics": ("exclude_topic_ids", "topic_id"),
        "channels": ("channel_ids", "channel_id"),
        "exclude_channels": ("exclude_channel_ids", "channel_id"),
        "bots": ("bot_ids", "bot_id"),
    }
    allowed = {
        "type",
        "language_codes",
        "country_codes",
        "location_ids",
        "topic_ids",
        "exclude_topic_ids",
        "channel_ids",
        "exclude_channel_ids",
        "bot_ids",
        "search_queries",
        "intersect_topics",
        "device",
        "exclude_political_channels",
        "political_channels_only",
    }
    result: dict[str, Any] = {}
    for field, value in target.items():
        if field in {"audiences", "exclude_audiences", "audience_ids", "exclude_audience_ids"}:
            if value:
                raise ValueError("Audience targeting cannot be copied in v1")
            continue
        if field in nested:
            destination, identifier = nested[field]
            if not isinstance(value, list):
                raise ValueError(f"Invalid target field: {field}")
            converted = []
            for entry in value:
                if not isinstance(entry, Mapping) or entry.get(identifier) is None:
                    raise ValueError(f"Missing target identifier: {field}")
                converted.append(entry[identifier])
            if destination in result:
                raise ValueError(f"Duplicate target field: {destination}")
            result[destination] = converted
        elif field in allowed:
            if field in result:
                raise ValueError(f"Duplicate target field: {field}")
            result[field] = value
        elif value not in (None, [], False):
            raise ValueError(f"Unsupported target restriction: {field}")
    validated = cast(AdTarget, TypeAdapter(cast(Any, AdTarget)).validate_python(result))
    return validated.model_dump(mode="json")
