"""کلاینت و خطاهای مستقل از Telegram Bot API."""

from adsbot.ads_api.client import AdsApiClient
from adsbot.ads_api.errors import AdsApiError, AdsApiUnavailable, TargetResolutionError

__all__ = ["AdsApiClient", "AdsApiError", "AdsApiUnavailable", "TargetResolutionError"]
