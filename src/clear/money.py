"""ISO-4217 amounts as Decimal and integer minor units. Floats are rejected."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Final

# ISO-4217 minor-unit exponents used by the verifier.
# Unknown codes fail closed.
ISO4217_EXPONENT: Final[dict[str, int]] = {
    "AUD": 2,
    "BHD": 3,
    "CAD": 2,
    "CHF": 2,
    "CNY": 2,
    "EUR": 2,
    "GBP": 2,
    "HKD": 2,
    "IDR": 2,
    "INR": 2,
    "JPY": 0,
    "KRW": 0,
    "KWD": 3,
    "MXN": 2,
    "MYR": 2,
    "NZD": 2,
    "OMR": 3,
    "PHP": 2,
    "SEK": 2,
    "SGD": 2,
    "THB": 2,
    "TND": 3,
    "USD": 2,
    "VND": 0,
    "ZAR": 2,
}

# Deterministic AUD reference mids used only for policy notional conversion.
# Units: AUD per 1 unit of the quoted currency.
DEFAULT_AUD_PER_UNIT: Final[dict[str, Decimal]] = {
    "AUD": Decimal("1"),
    "BHD": Decimal("4.030000"),
    "CAD": Decimal("1.120000"),
    "CHF": Decimal("1.780000"),
    "CNY": Decimal("0.210000"),
    "EUR": Decimal("1.650000"),
    "GBP": Decimal("1.920000"),
    "HKD": Decimal("0.195000"),
    "JPY": Decimal("0.010200"),
    "KWD": Decimal("4.950000"),
    "NZD": Decimal("0.920000"),
    "SGD": Decimal("1.140000"),
    "USD": Decimal("1.520000"),
}


class MoneyError(ValueError):
    """Amount or currency cannot be represented under ISO-4217 rules."""


def require_decimal(value: object, field: str) -> Decimal:
    if isinstance(value, float):
        raise MoneyError(f"{field} must be Decimal, not float")
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise MoneyError(f"{field} must be Decimal")
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise MoneyError(f"{field} is not a decimal amount") from exc
    return amount


def is_supported_currency(code: str) -> bool:
    return code in ISO4217_EXPONENT


def exponent(currency: str) -> int:
    try:
        return ISO4217_EXPONENT[currency]
    except KeyError as exc:
        raise MoneyError(f"unsupported ISO-4217 currency {currency!r}") from exc


def quantum(currency: str) -> Decimal:
    return Decimal("1").scaleb(-exponent(currency))


def is_finite_decimal(amount: Decimal) -> bool:
    return amount.is_finite()


def has_minor_unit_precision(amount: Decimal, currency: str) -> bool:
    if not amount.is_finite():
        return False
    scaled = amount * (Decimal(10) ** exponent(currency))
    return scaled == scaled.to_integral_value()


def to_minor_units(amount: Decimal, currency: str) -> int:
    if not has_minor_unit_precision(amount, currency):
        raise MoneyError(
            f"{amount} is not an integer number of {currency} minor units"
        )
    scaled = amount * (Decimal(10) ** exponent(currency))
    return int(scaled)


def from_minor_units(minor: int, currency: str) -> Decimal:
    return (Decimal(minor) * quantum(currency)).quantize(quantum(currency))


def quantize_amount(amount: Decimal, currency: str) -> Decimal:
    return amount.quantize(quantum(currency), rounding=ROUND_HALF_EVEN)


def format_amount(amount: Decimal, currency: str) -> str:
    return format(quantize_amount(amount, currency), "f")


def aud_equivalent(
    amount: Decimal,
    currency: str,
    aud_per_unit: dict[str, Decimal] | None = None,
) -> Decimal:
    table = DEFAULT_AUD_PER_UNIT if aud_per_unit is None else aud_per_unit
    try:
        rate = table[currency]
    except KeyError as exc:
        raise MoneyError(f"no AUD reference rate for {currency}") from exc
    return quantize_amount(amount * rate, "AUD")


def convert_buy_to_sell(
    buy_amount: Decimal,
    rate_sell_per_buy: Decimal,
    sell_currency: str,
) -> Decimal:
    """Sell amount = buy amount * rate, banker's rounding to sell minor units."""
    if rate_sell_per_buy <= 0 or not rate_sell_per_buy.is_finite():
        raise MoneyError("FX rate must be a positive finite Decimal")
    return quantize_amount(buy_amount * rate_sell_per_buy, sell_currency)


def slippage_bps(client_rate: Decimal, mid_rate: Decimal) -> Decimal:
    """Adverse slippage in bps. Rate is sell currency per one buy currency.

    A higher client rate means the payer sells more to buy the same amount.
    """
    if mid_rate <= 0 or not mid_rate.is_finite() or not client_rate.is_finite():
        raise MoneyError("FX rates must be positive and finite")
    return ((client_rate - mid_rate) / mid_rate) * Decimal(10000)
