"""پول دقیق با Decimal و دقت وابسته به ارز حساب."""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

MoneyKind = Literal["cpm", "budget", "transfer", "amount"]


@dataclass(frozen=True, slots=True)
class CurrencyRules:
    cpm_places: int
    budget_places: int
    transfer_places: int

    def places_for(self, kind: MoneyKind) -> int:
        if kind == "cpm":
            return self.cpm_places
        if kind == "budget":
            return self.budget_places
        return self.transfer_places


CURRENCIES: dict[str, CurrencyRules] = {
    "EUR": CurrencyRules(cpm_places=2, budget_places=2, transfer_places=5),
    "TON": CurrencyRules(cpm_places=2, budget_places=2, transfer_places=5),
    "XTR": CurrencyRules(cpm_places=0, budget_places=0, transfer_places=3),
}

_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)
_NUMBER_PATTERN = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$")


def parse_decimal_input(value: str) -> Decimal:
    """ورودی فارسی، عربی یا لاتین را بدون گردکردن به Decimal تبدیل می‌کند."""

    normalized = value.strip().translate(_DIGIT_TRANSLATION)
    normalized = normalized.replace("٫", ".").replace("٬", "").replace(",", "")
    if not _NUMBER_PATTERN.fullmatch(normalized):
        raise ValueError("عدد واردشده معتبر نیست")
    try:
        amount = Decimal(normalized)
    except InvalidOperation as error:
        raise ValueError("عدد واردشده معتبر نیست") from error
    if not amount.is_finite():
        raise ValueError("عدد باید متناهی باشد")
    return amount


def validate_money(
    amount: Decimal,
    currency: str,
    kind: MoneyKind,
    *,
    allow_zero: bool = False,
) -> Decimal:
    rules = currency_rules(currency)
    if not amount.is_finite():
        raise ValueError("مبلغ باید متناهی باشد")
    if amount < 0 or (amount == 0 and not allow_zero):
        raise ValueError("مبلغ باید بزرگ‌تر از صفر باشد")
    places = rules.places_for(kind)
    exponent = amount.as_tuple().exponent
    fractional_places = max(0, -exponent) if isinstance(exponent, int) else 0
    if fractional_places > places:
        raise ValueError(f"دقت {currency} برای این مبلغ حداکثر {places} رقم اعشار است")
    return amount


def currency_rules(currency: str) -> CurrencyRules:
    try:
        return CURRENCIES[currency.upper()]
    except KeyError as error:
        raise ValueError(f"ارز پشتیبانی نمی‌شود: {currency}") from error


def format_money(amount: Decimal, currency: str, kind: MoneyKind = "amount") -> str:
    places = currency_rules(currency).places_for(kind)
    return f"{amount:.{places}f} {currency.upper()}"


def adjust_cpm(amount: Decimal, currency: str, *, increase: bool) -> Decimal:
    """Approximate a 10% adjustment at the currency's CPM precision."""
    validate_money(amount, currency, "cpm")
    quantum = Decimal(1).scaleb(-currency_rules(currency).cpm_places)
    adjusted = (amount * (Decimal("1.1") if increase else Decimal("0.9"))).quantize(
        quantum, rounding=ROUND_HALF_UP
    )
    validate_money(adjusted, currency, "cpm")
    if adjusted == amount:
        raise ValueError("Adjustment is smaller than the currency precision")
    return adjusted
