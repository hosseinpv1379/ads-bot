from decimal import Decimal

import pytest
from pydantic import TypeAdapter, ValidationError

from adsbot.domain.enums import AdStatus, Placement, TargetType, UserRole
from adsbot.domain.models import (
    Account,
    AccountReportItem,
    Ad,
    AdPage,
    AdSchedule,
    AdStatItem,
    DeclineReason,
    Media,
)
from adsbot.domain.money import adjust_cpm, parse_decimal_input, validate_money
from adsbot.domain.schedule import Schedule
from adsbot.domain.targets import AdTarget, BotsTarget, ChannelsTarget, SearchTarget, UsersTarget


def test_money_parses_persian_digits_and_checks_precision() -> None:
    assert parse_decimal_input("۱۲٬۳۴۵٫۶۷") == Decimal("12345.67")
    assert validate_money(Decimal("0.00001"), "EUR", "transfer") == Decimal("0.00001")
    with pytest.raises(ValueError):
        validate_money(Decimal("1.001"), "EUR", "cpm")
    with pytest.raises(ValueError):
        validate_money(Decimal("1.5"), "XTR", "budget")


def test_cpm_shortcuts_round_at_account_precision() -> None:
    assert adjust_cpm(Decimal("1.25"), "EUR", increase=True) == Decimal("1.38")
    assert adjust_cpm(Decimal("1.25"), "EUR", increase=False) == Decimal("1.13")
    assert adjust_cpm(Decimal("10"), "XTR", increase=True) == Decimal("11")
    with pytest.raises(ValueError, match="precision"):
        adjust_cpm(Decimal("1"), "XTR", increase=True)


def test_target_models_enforce_published_caps() -> None:
    target = TypeAdapter(AdTarget).validate_python(
        {"type": "channels", "language_codes": ["fa"], "topic_ids": [10]}
    )
    assert isinstance(target, ChannelsTarget)
    with pytest.raises(ValidationError):
        ChannelsTarget(language_codes=["en"] * 9)
    with pytest.raises(ValidationError):
        ChannelsTarget(topic_ids=[3])
    with pytest.raises(ValidationError):
        UsersTarget(country_codes=["US", "CA"], location_ids=[1])
    with pytest.raises(ValidationError):
        BotsTarget(bot_ids=list(range(101)))
    with pytest.raises(ValidationError):
        SearchTarget(search_queries=["term"] * 11)


def test_schedule_builds_monday_first_hour_masks() -> None:
    schedule = Schedule.weekly({"mon": range(9, 18), "fri": [0, 23]}, timezone=12600)
    assert len(schedule.week_hours_mask) == 7
    assert schedule.week_hours_mask[0] == sum(1 << hour for hour in range(9, 18))
    assert schedule.week_hours_mask[4] == (1 | (1 << 23))
    assert schedule.to_wire()["timezone"] == 12600
    with pytest.raises(ValueError):
        Schedule.every_day([24], timezone=0)
    with pytest.raises(ValidationError):
        Schedule(week_hours_mask=[0] * 6, timezone=0)


def test_ad_ctr_is_empty_when_views_are_zero() -> None:
    ad = Ad(ad_id=5, title="demo", status="future", views=0, clicks=3)
    assert ad.ctr is None
    ad.views = 10
    assert ad.ctr == Decimal("0.3")


def test_response_models_accept_optional_fields_and_unknown_statuses() -> None:
    account = Account.model_validate(
        {"currency": "EUR", "remaining_budget": "3.25", "spent_budget": "0", "ads_budget": "0"}
    )
    with pytest.raises(ValidationError):
        Account.model_validate({"currency": "EUR"})
    assert account.remaining_budget == Decimal("3.25")
    assert AdPage.model_validate({"ads": []}).ads == []
    assert AdSchedule.model_validate({"week_hours_mask": [0] * 7}).timezone is None
    assert DeclineReason.model_validate({"text": "reason"}).description_html is None
    assert Media.model_validate({"photo_id": "p1"}).photo_id == "p1"
    stats = AdStatItem.model_validate(
        {"from_time": 1, "to_time": 2, "currency": "EUR", "views": 10, "clicks": 2}
    )
    assert stats.ctr == Decimal("0.2")
    report = AccountReportItem.model_validate({"ad_id": 2, "ad_title": "x", "currency": "EUR"})
    assert report.views == 0
    assert UserRole.ADMIN.value == "admin"
    assert AdStatus.ACTIVE.value == "active"
    assert Placement.CHANNEL_POST.value == "channel_post"
    assert TargetType.SEARCH.value == "search"


@pytest.mark.parametrize(
    ("raw", "field", "expected"),
    [
        (
            {"type": "channels", "languages": [{"language_code": "fa", "name": "Persian"}]},
            "language_codes",
            ["fa"],
        ),
        (
            {
                "type": "users",
                "countries": [{"country_code": "IR", "name": "Iran"}],
                "locations": [{"location_id": 4, "name": "Tehran"}],
            },
            "location_ids",
            [4],
        ),
        ({"type": "bots", "bots": [{"bot_id": 42, "title": "Bot"}]}, "bot_ids", [42]),
        ({"type": "search", "search_queries": ["news"]}, "search_queries", ["news"]),
    ],
)
def test_target_copy_converts_documented_api_objects(raw: dict, field: str, expected: list) -> None:
    from adsbot.domain.targets import target_from_api

    assert target_from_api(raw)[field] == expected


def test_target_copy_never_silently_drops_audience_restrictions() -> None:
    from adsbot.domain.targets import target_from_api

    with pytest.raises(ValueError, match="Audience targeting"):
        target_from_api({"type": "users", "countries": [], "audiences": [{"audience_id": 1}]})
