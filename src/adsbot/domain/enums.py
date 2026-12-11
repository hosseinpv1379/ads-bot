"""مقادیر دامنه‌ای مشترک بین لایه‌ها."""

from enum import StrEnum

BUTTON_TYPES = frozenset(
    {
        "subscribe",
        "view",
        "read",
        "learn_more",
        "download",
        "open",
        "sign_up",
        "buy",
        "order",
        "play",
        "try",
        "leave_request",
    }
)


class UserRole(StrEnum):
    ADMIN = "admin"
    VIEWER = "viewer"


class AdStatus(StrEnum):
    ACTIVE = "active"
    IN_REVIEW = "in_review"
    READY_FOR_REVIEW = "ready_for_review"
    DECLINED = "declined"
    ON_HOLD = "on_hold"
    STOPPED = "stopped"


class Placement(StrEnum):
    CHANNEL_POST = "channel_post"
    NEWS_FEED = "news_feed"
    BOT_BANNER = "bot_banner"
    SEARCH_RESULT = "search_result"
    VIDEO_BANNER = "video_banner"


class TargetType(StrEnum):
    CHANNELS = "channels"
    USERS = "users"
    BOTS = "bots"
    SEARCH = "search"
