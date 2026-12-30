from decimal import Decimal

from clear.fixtures import (
    T0,
    default_holdco_group,
    default_holdco_policy,
    default_quotes,
    sweep,
)
from clear.holdco import (
    SweepPurpose,
    apply_sweep,
    group_cash_by_currency,
    verify_sweep,
)
from clear.schemas import Verdict


def test_cash_sweep_conserves_group_aud() -> None:
    group = default_holdco_group()
    policy = default_holdco_policy()
    quotes = default_quotes()
    opening = group_cash_by_currency(group)
    item = sweep(
        "h_cash",
        amount="2500.00",
        source_entity_id="opco_au",
        dest_entity_id="holdco",
    )
    receipt = verify_sweep(item, group, policy, quotes, T0)
    assert receipt.verdict is Verdict.ALLOW
    assert receipt.ledger_delta.conserved
    assert receipt.ledger_delta.rounding_remainder_minor == 0
    apply_sweep(group, item, receipt, policy, T0)
    closing = group_cash_by_currency(group)
    assert closing["AUD"] == opening["AUD"]
    source = group.entity("opco_au")
    dest = group.entity("holdco")
    assert source is not None and dest is not None
    assert source.available("AUD") == Decimal("57500.00")
    assert dest.available("AUD") == Decimal("202500.00")


def test_fx_sweep_double_entry() -> None:
    group = default_holdco_group()
    item = sweep(
        "h_fx",
        amount="1000.00",
        source_entity_id="holdco",
        dest_entity_id="opco_us",
        source_currency="AUD",
        dest_currency="USD",
        purpose=SweepPurpose.FX_REBALANCE,
        actor_id="agent_fx",
        quote_id="qt_aud_usd",
    )
    receipt = verify_sweep(
        item, group, default_holdco_policy(), default_quotes(), T0
    )
    assert receipt.verdict is Verdict.ALLOW
    assert receipt.ledger_delta.sell_amount == Decimal("1520.00")
    by_ccy: dict[str, Decimal] = {}
    for posting in receipt.ledger_delta.postings:
        by_ccy[posting.currency] = (
            by_ccy.get(posting.currency, Decimal("0"))
            + posting.debit
            - posting.credit
        )
    assert all(v == 0 for v in by_ccy.values())


def test_opco_cash_floor_blocks_sweep() -> None:
    group = default_holdco_group()
    item = sweep(
        "h_floor",
        amount="46000.00",
        source_entity_id="opco_au",
        dest_entity_id="holdco",
    )
    receipt = verify_sweep(
        item, group, default_holdco_policy(), default_quotes(), T0
    )
    assert receipt.verdict is Verdict.DENY
    assert any(
        c.rule_id == "OPCO_CASH_FLOOR" and c.status.value == "FAIL"
        for c in receipt.checks
    )
    source = group.entity("opco_au")
    assert source is not None
    assert source.available("AUD") == Decimal("60000.00")


def test_circular_loop_denied() -> None:
    group = default_holdco_group()
    policy = default_holdco_policy()
    quotes = default_quotes()
    first = sweep(
        "h_loop_1",
        amount="1500.00",
        source_entity_id="opco_au",
        dest_entity_id="opco_us",
    )
    second = sweep(
        "h_loop_2",
        amount="1500.00",
        source_entity_id="opco_us",
        dest_entity_id="opco_sg",
    )
    third = sweep(
        "h_loop_3",
        amount="1500.00",
        source_entity_id="opco_sg",
        dest_entity_id="opco_au",
    )
    r1 = verify_sweep(first, group, policy, quotes, T0)
    apply_sweep(group, first, r1, policy, T0)
    r2 = verify_sweep(second, group, policy, quotes, T0)
    apply_sweep(group, second, r2, policy, T0)
    r3 = verify_sweep(third, group, policy, quotes, T0)
    assert r1.verdict is Verdict.ALLOW
    assert r2.verdict is Verdict.ALLOW
    assert r3.verdict is Verdict.DENY
    assert any(c.rule_id == "CIRCULAR_TRANSFER" for c in r3.checks)


def test_sweep_replay_does_not_double_move() -> None:
    group = default_holdco_group()
    policy = default_holdco_policy()
    quotes = default_quotes()
    item = sweep(
        "h_replay",
        amount="700.00",
        source_entity_id="opco_au",
        dest_entity_id="holdco",
    )
    first = verify_sweep(item, group, policy, quotes, T0)
    apply_sweep(group, item, first, policy, T0)
    second = verify_sweep(item, group, policy, quotes, T0)
    apply_sweep(group, item, second, policy, T0)
    assert second.replay
    source = group.entity("opco_au")
    assert source is not None
    assert source.available("AUD") == Decimal("59300.00")
