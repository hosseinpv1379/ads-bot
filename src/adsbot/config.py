"""بارگذاری و اعتبارسنجی تنظیمات محیطی."""

from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from adsbot.domain.enums import UserRole


class Settings(BaseSettings):
    """تنظیمات یک نصب شخصی ربات."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    bot_token: SecretStr
    admin_ids: str
    viewer_ids: str = ""
    telegram_ads_token: SecretStr | None = None
    read_only: bool = True
    max_cpm: Decimal = Decimal("5")
    max_ad_budget: Decimal = Decimal("50")
    max_daily_topup: Decimal = Decimal("100")
    low_budget_alert: Decimal = Decimal("5")
    default_lang: Literal["fa", "en"] = "fa"
    tz: str = "Asia/Tehran"
    proxy_url: str | None = None
    database_path: Path = Field(
        default=Path("data/adsbot.db"),
        validation_alias=AliasChoices("DB_PATH", "DATABASE_PATH"),
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @field_validator("bot_token")
    @classmethod
    def bot_token_must_not_be_empty(cls, token: SecretStr) -> SecretStr:
        normalized_token = token.get_secret_value().strip()
        if not normalized_token:
            raise ValueError("BOT_TOKEN نباید خالی باشد")
        return SecretStr(normalized_token)

    @field_validator("telegram_ads_token")
    @classmethod
    def normalize_ads_token(cls, token: SecretStr | None) -> SecretStr | None:
        if token is None:
            return None
        normalized_token = token.get_secret_value().strip()
        return SecretStr(normalized_token) if normalized_token else None

    @field_validator("proxy_url", mode="before")
    @classmethod
    def normalize_proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("tz")
    @classmethod
    def timezone_must_exist(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError("TZ باید نام یک منطقهٔ زمانی معتبر باشد") from error
        return value

    @field_validator("admin_ids")
    @classmethod
    def admin_ids_must_be_nonempty_numeric_ids(cls, raw_ids: str) -> str:
        values = [value.strip() for value in raw_ids.split(",") if value.strip()]
        if not values or any(not value.isdecimal() or int(value) <= 0 for value in values):
            raise ValueError("ADMIN_IDS باید دست‌کم یک شناسهٔ عددی معتبر داشته باشد")
        return ",".join(values)

    @field_validator("viewer_ids")
    @classmethod
    def viewer_ids_must_be_numeric_or_empty(cls, raw_ids: str) -> str:
        values = [value.strip() for value in raw_ids.split(",") if value.strip()]
        if any(not value.isdecimal() or int(value) <= 0 for value in values):
            raise ValueError("VIEWER_IDS باید شناسه‌های عددی معتبر داشته باشد")
        return ",".join(values)

    @field_validator("max_cpm", "max_ad_budget", "max_daily_topup")
    @classmethod
    def limits_must_be_positive(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value <= 0:
            raise ValueError("سقف‌های مالی باید عددی مثبت و متناهی باشند")
        return value

    @field_validator("low_budget_alert")
    @classmethod
    def alert_threshold_must_be_nonnegative(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value < 0:
            raise ValueError("آستانهٔ هشدار باید صفر یا عددی مثبت و متناهی باشد")
        return value

    @model_validator(mode="after")
    def role_lists_must_not_overlap(self) -> "Settings":
        overlap = self.admin_id_set & self.viewer_id_set
        if overlap:
            raise ValueError("شناسه نمی‌تواند هم‌زمان در ADMIN_IDS و VIEWER_IDS باشد")
        return self

    @property
    def admin_id_set(self) -> frozenset[int]:
        """شناسه‌های ادمین به شکل مجموعهٔ عددی."""

        return frozenset(int(value) for value in self.admin_ids.split(","))

    @property
    def viewer_id_set(self) -> frozenset[int]:
        return frozenset(int(value) for value in self.viewer_ids.split(",") if value)

    def role_for(self, user_id: int) -> UserRole | None:
        if user_id in self.admin_id_set:
            return UserRole.ADMIN
        if user_id in self.viewer_id_set:
            return UserRole.VIEWER
        return None
