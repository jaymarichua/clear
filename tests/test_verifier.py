from datetime import timedelta
from decimal import Decimal

from clear.fixtures import (
    T0,
    default_beneficiaries,
    default_ledger,
    default_policy,
    default_quotes,
    proposal,
)
from clear.schemas import PaymentMethod, Verdict
from clear.verifier import apply_receipt, verify_transfer


def _env() -> tuple:
    return (
        default_ledger(),
        default_policy(),
        default_beneficiaries(),
        default_quotes(),
        T0,
    )


def test_happy_path_allow_and_conservation() -> None:
    ledger, policy, bens, quotes, now = _env()
    item = proposal("t1", amount="100.00", beneficiary_id="ben_au_ops")
    receipt = verify_transfer(item, ledger, policy, bens, quotes, now)
    assert receipt.verdict is Verdict.ALLOW
    assert receipt.ledger_delta.conserved
    assert receipt.ledger_delta.rounding_remainder_minor == 0
    assert receipt.ledger_delta.source_debit == Decimal("100.50")
    apply_receipt(ledger, item, receipt, policy, now)
    assert ledger.available("AUD") == Decimal("79899.50")


def test_fx_conservation_and_rate() -> None:
    ledger, policy, bens, quotes, now = _env()
    item = proposal(
        "tfx",
        amount="100.00",
        beneficiary_id="ben_us_vendor",
        transfer_currency="USD",
        method=PaymentMethod.SWIFT,
        quote_id="qt_aud_usd",
    )
    receipt = verify_transfer(item, ledger, policy, bens, quotes, now)
    assert receipt.verdict is Verdict.ALLOW
    assert receipt.ledger_delta.sell_amount == Decimal("152.00")
    assert receipt.ledger_delta.source_debit == Decimal("152.50")
    assert receipt.ledger_delta.conserved
    by_ccy: dict[str, Decimal] = {}
    for posting in receipt.ledger_delta.postings:
        by_ccy[posting.currency] = (
            by_ccy.get(posting.currency, Decimal("0"))
            + posting.debit
            - posting.credit
        )
    assert all(v == 0 for v in by_ccy.values())


def test_replay_does_not_double_debit() -> None:
    ledger, policy, bens, quotes, now = _env()
    item = proposal("treplay", amount="50.00", beneficiary_id="ben_au_ops")
    first = verify_transfer(item, ledger, policy, bens, quotes, now)
    apply_receipt(ledger, item, first, policy, now)
    second = verify_transfer(item, ledger, policy, bens, quotes, now)
    apply_receipt(ledger, item, second, policy, now)
    assert second.replay
    assert second.verdict is Verdict.ALLOW
    assert ledger.available("AUD") == Decimal("79949.50")


def test_collision_denied() -> None:
    ledger, policy, bens, quotes, now = _env()
    first = proposal("tcol", amount="50.00", beneficiary_id="ben_au_ops")
    receipt = verify_transfer(first, ledger, policy, bens, quotes, now)
    apply_receipt(ledger, first, receipt, policy, now)
    mutated = proposal("tcol", amount="51.00", beneficiary_id="ben_au_ops")
    denied = verify_transfer(mutated, ledger, policy, bens, quotes, now)
    assert denied.verdict is Verdict.DENY
    assert any(c.rule_id == "IDEMPOTENCY_COLLISION" for c in denied.checks)


def test_stale_quote_denied() -> None:
    ledger, policy, bens, quotes, now = _env()
    item = proposal(
        "tstale",
        amount="10.00",
        beneficiary_id="ben_us_vendor",
        transfer_currency="USD",
        method=PaymentMethod.SWIFT,
        quote_id="qt_stale_aud_usd",
    )
    receipt = verify_transfer(item, ledger, policy, bens, quotes, now)
    assert receipt.verdict is Verdict.DENY


def test_receipt_hash_stable() -> None:
    ledger, policy, bens, quotes, now = _env()
    item = proposal("thash", amount="12.00", beneficiary_id="ben_au_ops")
    a = verify_transfer(item, ledger, policy, bens, quotes, now)
    b = verify_transfer(item, ledger, policy, bens, quotes, now)
    assert a.receipt_hash == b.receipt_hash
    later = verify_transfer(
        item, ledger, policy, bens, quotes, now + timedelta(seconds=1)
    )
    assert later.receipt_hash != a.receipt_hash


def test_dual_control_hold() -> None:
    ledger, policy, bens, quotes, now = _env()
    item = proposal("thold", amount="10000.00", beneficiary_id="ben_au_ops")
    receipt = verify_transfer(item, ledger, policy, bens, quotes, now)
    assert receipt.verdict is Verdict.HOLD_FOR_APPROVAL
    apply_receipt(ledger, item, receipt, policy, now)
    assert ledger.available("AUD") == Decimal("80000.00")
