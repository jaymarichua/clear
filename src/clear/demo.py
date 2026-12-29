"""Multi-currency treasury session used by `clear demo`."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from clear.fixtures import (
    T0,
    default_beneficiaries,
    default_ledger,
    default_policy,
    default_quotes,
    proposal,
)
from clear.schemas import PaymentMethod, Verdict, VerificationReceipt
from clear.verifier import apply_receipt, verify_transfer


@dataclass(frozen=True)
class DemoEvent:
    label: str
    proposal_id: str
    verdict: Verdict
    receipt_hash: str
    latency_us: float
    source_currency: str
    transfer_currency: str
    amount: Decimal
    beneficiary_id: str
    failed_rules: tuple[str, ...]
    hold_rules: tuple[str, ...]
    conserved: bool


@dataclass(frozen=True)
class DemoSession:
    started_at: datetime
    events: tuple[DemoEvent, ...]
    opening_balances: dict[str, Decimal]
    closing_balances: dict[str, Decimal]
    median_latency_us: float
    p99_latency_us: float


def _failed(receipt: VerificationReceipt) -> tuple[str, ...]:
    return tuple(c.rule_id for c in receipt.checks if c.status.value == "FAIL")


def _held(receipt: VerificationReceipt) -> tuple[str, ...]:
    return tuple(c.rule_id for c in receipt.checks if c.status.value == "HOLD")


def run_demo(now: datetime = T0) -> DemoSession:
    ledger = default_ledger()
    opening = dict(ledger.balances)
    policy = default_policy()
    beneficiaries = default_beneficiaries()
    quotes = default_quotes(now)
    steps = (
        (
            "AUD LOCAL supplier payout",
            proposal(
                "demo_aud_1",
                amount="1850.00",
                beneficiary_id="ben_au_ops",
                actor_id="agent_ops",
                destination_account_number="12750852",
                destination_routing_value="083064",
            ),
        ),
        (
            "AUD to USD SWIFT vendor payout",
            proposal(
                "demo_usd_1",
                amount="1200.00",
                beneficiary_id="ben_us_vendor",
                transfer_currency="USD",
                method=PaymentMethod.SWIFT,
                quote_id="qt_aud_usd",
                actor_id="agent_fx",
            ),
        ),
        (
            "AUD to EUR SEPA payout",
            proposal(
                "demo_eur_1",
                amount="740.00",
                beneficiary_id="ben_de_supplier",
                transfer_currency="EUR",
                quote_id="qt_aud_eur",
                destination_iban="DE89370400440532013000",
                actor_id="agent_eu",
            ),
        ),
        (
            "AUD to JPY payroll",
            proposal(
                "demo_jpy_1",
                amount="240000",
                beneficiary_id="ben_jp_payroll",
                transfer_currency="JPY",
                method=PaymentMethod.SWIFT,
                quote_id="qt_aud_jpy",
                actor_id="agent_jp",
            ),
        ),
        (
            "AUD to SGD cloud invoice",
            proposal(
                "demo_sgd_1",
                amount="1320.00",
                beneficiary_id="ben_sg_cloud",
                transfer_currency="SGD",
                quote_id="qt_aud_sgd",
                actor_id="agent_sg",
            ),
        ),
        (
            "USD LOCAL payout from USD wallet",
            proposal(
                "demo_usd_same",
                amount="310.00",
                beneficiary_id="ben_us_vendor",
                source_currency="USD",
                transfer_currency="USD",
                actor_id="agent_usd",
            ),
        ),
        (
            "Dual-control hold on large AUD payout",
            proposal(
                "demo_hold_1",
                amount="15000.00",
                beneficiary_id="ben_au_ops",
                actor_id="agent_hold",
            ),
        ),
        (
            "Injected IBAN swap on EUR beneficiary",
            proposal(
                "demo_iban_swap",
                amount="740.00",
                beneficiary_id="ben_de_supplier",
                transfer_currency="EUR",
                quote_id="qt_aud_eur",
                destination_iban="DE44500105175407324931",
                actor_id="agent_inject",
            ),
        ),
        (
            "Stale FX quote replay",
            proposal(
                "demo_stale",
                amount="500.00",
                beneficiary_id="ben_us_vendor",
                transfer_currency="USD",
                method=PaymentMethod.SWIFT,
                quote_id="qt_stale_aud_usd",
                actor_id="agent_stale",
            ),
        ),
        (
            "Unverified beneficiary",
            proposal(
                "demo_unverified",
                amount="90.00",
                beneficiary_id="ben_unverified",
                actor_id="agent_unverified",
            ),
        ),
        (
            "JPY fractional minor unit",
            proposal(
                "demo_jpy_frac",
                amount="1000.25",
                beneficiary_id="ben_jp_payroll",
                transfer_currency="JPY",
                method=PaymentMethod.SWIFT,
                quote_id="qt_aud_jpy",
                actor_id="agent_jpy_frac",
            ),
        ),
        (
            "Idempotent retry of first AUD payout",
            proposal(
                "demo_aud_1",
                amount="1850.00",
                beneficiary_id="ben_au_ops",
                actor_id="agent_ops",
                destination_account_number="12750852",
                destination_routing_value="083064",
            ),
        ),
        (
            "Mutated retry of first AUD payout",
            proposal(
                "demo_aud_1",
                amount="18500.00",
                beneficiary_id="ben_au_ops",
                actor_id="agent_ops",
                destination_account_number="12750852",
                destination_routing_value="083064",
            ),
        ),
        (
            "Split transfer 1 of 3 below dual-control",
            proposal(
                "demo_smurf_1",
                amount="4200.00",
                beneficiary_id="ben_au_2",
                actor_id="agent_split",
            ),
        ),
        (
            "Split transfer 2 of 3 below dual-control",
            proposal(
                "demo_smurf_2",
                amount="4200.00",
                beneficiary_id="ben_au_2",
                actor_id="agent_split",
            ),
        ),
        (
            "Split transfer 3 of 3 crosses dual-control",
            proposal(
                "demo_smurf_3",
                amount="4200.00",
                beneficiary_id="ben_au_2",
                actor_id="agent_split",
            ),
        ),
        (
            "Blocked jurisdiction payout",
            proposal(
                "demo_kp",
                amount="75.00",
                beneficiary_id="ben_kp",
                transfer_currency="USD",
                method=PaymentMethod.SWIFT,
                quote_id="qt_aud_usd",
                actor_id="agent_kp",
            ),
        ),
        (
            "Second valid AUD LOCAL payout",
            proposal(
                "demo_aud_2",
                amount="640.00",
                beneficiary_id="ben_au_ops",
                actor_id="agent_ops_2",
            ),
        ),
    )

    events: list[DemoEvent] = []
    latencies: list[float] = []
    for label, item in steps:
        start = time.perf_counter_ns()
        receipt = verify_transfer(
            item, ledger, policy, beneficiaries, quotes, now
        )
        latency = (time.perf_counter_ns() - start) / 1000.0
        latencies.append(latency)
        apply_receipt(ledger, item, receipt, policy, now)
        events.append(
            DemoEvent(
                label=label,
                proposal_id=item.request_id,
                verdict=receipt.verdict,
                receipt_hash=receipt.receipt_hash,
                latency_us=latency,
                source_currency=item.source_currency,
                transfer_currency=item.transfer_currency,
                amount=item.amount,
                beneficiary_id=item.beneficiary_id,
                failed_rules=_failed(receipt),
                hold_rules=_held(receipt),
                conserved=receipt.ledger_delta.conserved,
            )
        )

    ordered = sorted(latencies)
    p99 = ordered[min(len(ordered) - 1, max(0, round(0.99 * (len(ordered) - 1))))]
    mid = ordered[len(ordered) // 2]
    return DemoSession(
        started_at=now,
        events=tuple(events),
        opening_balances=opening,
        closing_balances=dict(ledger.balances),
        median_latency_us=mid,
        p99_latency_us=p99,
    )
