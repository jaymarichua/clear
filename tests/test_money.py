from decimal import Decimal

import pytest

from clear.money import (
    MoneyError,
    convert_buy_to_sell,
    has_minor_unit_precision,
    require_decimal,
    slippage_bps,
    to_minor_units,
)


def test_jpy_rejects_fractional_minor_unit() -> None:
    assert has_minor_unit_precision(Decimal("1500"), "JPY")
    assert not has_minor_unit_precision(Decimal("1500.5"), "JPY")


def test_usd_cents_and_bhd_fils() -> None:
    assert to_minor_units(Decimal("10.01"), "USD") == 1001
    assert to_minor_units(Decimal("1.001"), "BHD") == 1001
    assert not has_minor_unit_precision(Decimal("10.001"), "USD")


def test_float_rejected() -> None:
    with pytest.raises(MoneyError):
        require_decimal(1.23, "amount")


def test_conversion_uses_bankers_rounding() -> None:
    sell = convert_buy_to_sell(Decimal("100.00"), Decimal("1.525"), "AUD")
    assert sell == Decimal("152.50")


def test_slippage_bps_sign() -> None:
    worse = slippage_bps(Decimal("1.530000"), Decimal("1.520000"))
    better = slippage_bps(Decimal("1.510000"), Decimal("1.520000"))
    assert worse > 0
    assert better < 0
