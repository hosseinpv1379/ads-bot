"""ساخت week_hours_mask از روزها و ساعت‌های انتخاب‌شده."""

from collections.abc import Iterable, Mapping
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_DAY_NAMES = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}
_OFFSET_HOURS = (
    -12,
    -11,
    -10,
    -9.5,
    -9,
    -8,
    -7,
    -6,
    -5,
    -4,
    -3.5,
    -3,
    -2.5,
    -2,
    -1,
    0,
    1,
    2,
    3,
    3.5,
    4,
    4.5,
    5,
    5.5,
    5.75,
    6,
    6.5,
    7,
    8,
    8.75,
    9,
    9.5,
    10,
    10.5,
    11,
    12,
    12.75,
    13,
    13.75,
    14,
)
SCHEDULE_TIMEZONES = frozenset(int(Decimal(str(hours)) * 3600) for hours in _OFFSET_HOURS)


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    week_hours_mask: list[int] = Field(min_length=7, max_length=7)
    timezone: int | None = None
    use_viewer_timezone: bool = False

    @model_validator(mode="after")
    def validate_schedule(self) -> "Schedule":
        if any(mask < 0 or mask > 16_777_215 for mask in self.week_hours_mask):
            raise ValueError("هر ماسک زمان‌بندی باید عددی ۲۴ بیتی باشد")
        if self.use_viewer_timezone:
            if self.timezone is not None:
                raise ValueError("در حالت منطقهٔ زمانی بیننده، timezone نباید ارسال شود")
        elif self.timezone not in SCHEDULE_TIMEZONES:
            raise ValueError("منطقهٔ زمانی در فهرست مجاز API نیست")
        return self

    @classmethod
    def every_day(
        cls,
        hours: Iterable[int],
        *,
        timezone: int | None = None,
        use_viewer_timezone: bool = False,
    ) -> "Schedule":
        mask = _hours_mask(hours)
        return cls(
            week_hours_mask=[mask] * 7,
            timezone=timezone,
            use_viewer_timezone=use_viewer_timezone,
        )

    @classmethod
    def weekly(
        cls,
        days: Mapping[int | str, Iterable[int]],
        *,
        timezone: int,
    ) -> "Schedule":
        masks = [0] * 7
        for day, hours in days.items():
            index = _day_index(day)
            masks[index] = _hours_mask(hours)
        return cls(week_hours_mask=masks, timezone=timezone)

    def to_wire(self) -> dict[str, object]:
        result: dict[str, object] = {"week_hours_mask": self.week_hours_mask}
        if self.timezone is not None:
            result["timezone"] = self.timezone
        if self.use_viewer_timezone:
            result["use_viewer_timezone"] = True
        return result


def _hours_mask(hours: Iterable[int]) -> int:
    result = 0
    for hour in hours:
        if not 0 <= hour <= 23:
            raise ValueError("ساعت باید بین ۰ تا ۲۳ باشد")
        result |= 1 << hour
    return result


def _day_index(day: int | str) -> int:
    if isinstance(day, int):
        if 0 <= day <= 6:
            return day
        raise ValueError("روز هفته باید بین ۰ تا ۶ باشد")
    try:
        return _DAY_NAMES[day.strip().lower()]
    except KeyError as error:
        raise ValueError(f"نام روز معتبر نیست: {day}") from error
