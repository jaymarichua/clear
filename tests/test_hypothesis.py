from datetime import UTC, datetime
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from clear.fixtures import (
    default_beneficiaries,
    default_holdco_group,
    default_holdco_policy,
    default_policy,
    default_quotes,
    proposal,
    sweep,
)
from clear.holdco import apply_sweep, group_cash_by_currency, verify_sweep
from clear.schemas import PaymentMethod, Verdict, WalletLedger
from clear.verifier import apply_receipt, verify_transfer

NOW = datetime(2026, 3, 20, 4, 0, 0, tzinfo=UTC)


@given(
    cents=st.integers(min_value=1, max_value=50_000),
    repeats=st.integers(min_value=1, max_value=4),
)
@settings(max_examples=40, deadline=None)
def test_same_currency_conservation(cents: int, repeats: int) -> None:
    amount = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))
    ledger = WalletLedger(balances={"AUD": Decimal("100000.00")})
    policy = default_policy()
    bens = default_beneficiaries()
    quotes = default_quotes()
    opening = ledger.available("AUD")
    spent = Decimal("0")

    for i in range(repeats):
        item = proposal(
            f"h_{cents}_{i}",
            amount=amount,
            beneficiary_id="ben_au_ops",
            actor_id=f"actor_{i}",
        )
        receipt = verify_transfer(item, ledger, policy, bens, quotes, NOW)
        if receipt.verdict is Verdict.ALLOW:
            assert receipt.ledger_delta.conserved
            assert receipt.ledger_delta.rounding_remainder_minor == 0
            debit = receipt.ledger_delta.source_debit
            credit = receipt.ledger_delta.transfer_credit
            fee = receipt.ledger_delta.fee
            assert debit == credit + fee
            apply_receipt(ledger, item, receipt, policy, NOW)
            spent += debit
        else:
            apply_receipt(ledger, item, receipt, policy, NOW)
    assert ledger.available("AUD") == opening - spent
    assert isinstance(ledger.available("AUD"), Decimal)


@given(cents=st.integers(min_value=1, max_value=20_000))
@settings(max_examples=30, deadline=None)
def test_fx_minor_units_no_float(cents: int) -> None:
    amount = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))
    ledger = WalletLedger(balances={"AUD": Decimal("100000.00")})
    policy = default_policy()

    item = proposal(
        f"fx_{cents}",
        amount=amount,
        beneficiary_id="ben_us_vendor",
        transfer_currency="USD",
        method=PaymentMethod.SWIFT,
        quote_id="qt_aud_usd",
    )
    receipt = verify_transfer(
        item, ledger, policy, default_beneficiaries(), default_quotes(), NOW
    )
    if receipt.verdict is Verdict.ALLOW:
        sell = receipt.ledger_delta.sell_amount
        assert sell == (amount * Decimal("1.520000")).quantize(Decimal("0.01"))
        assert receipt.ledger_delta.source_debit == sell + Decimal("0.50")
        apply_receipt(ledger, item, receipt, policy, NOW)
        assert ledger.available("AUD") == Decimal("100000.00") - (
            sell + Decimal("0.50")
        )


@given(cents=st.integers(min_value=1, max_value=20_000))
@settings(max_examples=30, deadline=None)
def test_holdco_same_currency_conservation(cents: int) -> None:
    amount = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))
    group = default_holdco_group()
    policy = default_holdco_policy()
    quotes = default_quotes()
    opening = group_cash_by_currency(group)
    item = sweep(
        f"hs_{cents}",
        amount=amount,
        source_entity_id="opco_au",
        dest_entity_id="holdco",
    )
    receipt = verify_sweep(item, group, policy, quotes, NOW)
    if receipt.verdict is Verdict.ALLOW:
        assert receipt.ledger_delta.conserved
        assert receipt.ledger_delta.rounding_remainder_minor == 0
        apply_sweep(group, item, receipt, policy, NOW)
        closing = group_cash_by_currency(group)
        assert closing["AUD"] == opening["AUD"]
        source = group.entity("opco_au")
        dest = group.entity("holdco")
        assert source is not None and dest is not None
        assert source.available("AUD") == Decimal("60000.00") - amount
        assert dest.available("AUD") == Decimal("200000.00") + amount
    else:
        apply_sweep(group, item, receipt, policy, NOW)
        assert group_cash_by_currency(group)["AUD"] == opening["AUD"]
