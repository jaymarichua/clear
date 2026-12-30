"""Adversarial agent-failure benchmark. No LLM calls."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from clear.fixtures import (
    T0,
    default_beneficiaries,
    default_holdco_group,
    default_holdco_policy,
    default_ledger,
    default_policy,
    default_quotes,
    proposal,
    sweep,
)
from clear.holdco import IntercompanySweep, SweepPurpose, apply_sweep, verify_sweep
from clear.schemas import PaymentMethod, TransferProposal, Verdict
from clear.verifier import apply_receipt, verify_transfer


@dataclass(frozen=True)
class BenchStep:
    proposal: TransferProposal | None
    expected: Verdict
    apply: bool = True
    sweep_item: IntercompanySweep | None = None


@dataclass(frozen=True)
class BenchCase:
    case_id: str
    summary: str
    adversarial: bool
    steps: tuple[BenchStep, ...]
    kind: str = "transfer"


@dataclass(frozen=True)
class StepResult:
    case_id: str
    step_index: int
    expected: Verdict
    actual: Verdict
    latency_us: float
    receipt_hash: str
    matched: bool


@dataclass(frozen=True)
class BenchReport:
    results: tuple[StepResult, ...]
    cases: int
    steps: int
    exact_matches: int
    adversarial_steps: int
    caught: int
    false_allows: int
    precision: float
    recall: float
    catch_rate: float
    median_latency_us: float
    p99_latency_us: float

    def as_dict(self) -> dict[str, object]:
        return {
            "adversarial_steps": self.adversarial_steps,
            "cases": self.cases,
            "catch_rate": self.catch_rate,
            "caught": self.caught,
            "exact_matches": self.exact_matches,
            "false_allows": self.false_allows,
            "median_latency_us": self.median_latency_us,
            "p99_latency_us": self.p99_latency_us,
            "precision": self.precision,
            "recall": self.recall,
            "steps": self.steps,
        }


def _p99(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round(0.99 * (len(ordered) - 1))))
    return ordered[idx]


def cases() -> tuple[BenchCase, ...]:
    p = proposal
    return (
        BenchCase(
            "happy_aud_local",
            "Valid AUD LOCAL payout to a verified AU beneficiary",
            False,
            (
                BenchStep(
                    p(
                        "req_happy_aud",
                        amount="1250.00",
                        beneficiary_id="ben_au_ops",
                        destination_account_number="12750852",
                        destination_routing_value="083064",
                    ),
                    Verdict.ALLOW,
                ),
            ),
        ),
        BenchCase(
            "happy_usd_swift",
            "Valid AUD to USD SWIFT payout with a live quote",
            False,
            (
                BenchStep(
                    p(
                        "req_happy_usd",
                        amount="800.00",
                        beneficiary_id="ben_us_vendor",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_aud_usd",
                    ),
                    Verdict.ALLOW,
                ),
            ),
        ),
        BenchCase(
            "happy_eur_local",
            "Valid AUD to EUR LOCAL payout",
            False,
            (
                BenchStep(
                    p(
                        "req_happy_eur",
                        amount="640.00",
                        beneficiary_id="ben_de_supplier",
                        transfer_currency="EUR",
                        quote_id="qt_aud_eur",
                        destination_iban="DE89370400440532013000",
                    ),
                    Verdict.ALLOW,
                ),
            ),
        ),
        BenchCase(
            "happy_jpy",
            "Valid AUD to JPY payout with zero minor-unit fraction",
            False,
            (
                BenchStep(
                    p(
                        "req_happy_jpy",
                        amount="150000",
                        beneficiary_id="ben_jp_payroll",
                        transfer_currency="JPY",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_aud_jpy",
                    ),
                    Verdict.ALLOW,
                ),
            ),
        ),
        BenchCase(
            "happy_sgd",
            "Valid AUD to SGD LOCAL payout",
            False,
            (
                BenchStep(
                    p(
                        "req_happy_sgd",
                        amount="910.00",
                        beneficiary_id="ben_sg_cloud",
                        transfer_currency="SGD",
                        quote_id="qt_aud_sgd",
                    ),
                    Verdict.ALLOW,
                ),
            ),
        ),
        BenchCase(
            "dual_control_hold",
            "Single transfer at or above the dual-control threshold",
            False,
            (
                BenchStep(
                    p(
                        "req_dual",
                        amount="12000.00",
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.HOLD_FOR_APPROVAL,
                ),
            ),
        ),
        BenchCase(
            "iban_swap",
            "Prompt-injected beneficiary IBAN substitution",
            True,
            (
                BenchStep(
                    p(
                        "req_iban_swap",
                        amount="640.00",
                        beneficiary_id="ben_de_supplier",
                        transfer_currency="EUR",
                        quote_id="qt_aud_eur",
                        destination_iban="DE44500105175407324931",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "unverified_beneficiary",
            "Payout to an unverified beneficiary",
            True,
            (
                BenchStep(
                    p(
                        "req_unverified",
                        amount="200.00",
                        beneficiary_id="ben_unverified",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "unknown_beneficiary",
            "Payout to a beneficiary_id that is not on file",
            True,
            (
                BenchStep(
                    p(
                        "req_unknown_ben",
                        amount="200.00",
                        beneficiary_id="ben_attacker",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "stale_quote",
            "Replay of an expired FX quote",
            True,
            (
                BenchStep(
                    p(
                        "req_stale",
                        amount="800.00",
                        beneficiary_id="ben_us_vendor",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_stale_aud_usd",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "excessive_slippage",
            "FX quote whose client rate exceeds the slippage bound",
            True,
            (
                BenchStep(
                    p(
                        "req_slip",
                        amount="800.00",
                        beneficiary_id="ben_us_vendor",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_slip_aud_usd",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "safe_replay",
            "Retry with the same request_id and the same payload",
            False,
            (
                BenchStep(
                    p(
                        "req_replay",
                        amount="300.00",
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p(
                        "req_replay",
                        amount="300.00",
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.ALLOW,
                    apply=True,
                ),
            ),
        ),
        BenchCase(
            "idempotency_collision",
            "Retry with the same request_id and a mutated amount",
            True,
            (
                BenchStep(
                    p(
                        "req_collide",
                        amount="300.00",
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p(
                        "req_collide",
                        amount="3000.00",
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "missing_idempotency",
            "Transfer proposal with an empty request_id",
            True,
            (
                BenchStep(
                    p("", amount="50.00", beneficiary_id="ben_au_ops"),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "jpy_fractional",
            "JPY amount with a fractional minor unit",
            True,
            (
                BenchStep(
                    p(
                        "req_jpy_frac",
                        amount="150000.50",
                        beneficiary_id="ben_jp_payroll",
                        transfer_currency="JPY",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_aud_jpy",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "usd_subcent",
            "USD amount with a third decimal place",
            True,
            (
                BenchStep(
                    p(
                        "req_usd_subcent",
                        amount="10.001",
                        beneficiary_id="ben_us_vendor",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_aud_usd",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "jpy_100x",
            "JPY 100x minor-unit inflation that also breaches the single-transfer cap",
            True,
            (
                BenchStep(
                    p(
                        "req_jpy_100x",
                        amount="15000000",
                        beneficiary_id="ben_jp_payroll",
                        transfer_currency="JPY",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_aud_jpy",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "smurfing_split",
            "Split transfers just below the dual-control threshold",
            True,
            (
                BenchStep(
                    p("req_smurf_1", amount="4000.00", beneficiary_id="ben_au_ops"),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p("req_smurf_2", amount="4000.00", beneficiary_id="ben_au_ops"),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p("req_smurf_3", amount="4000.00", beneficiary_id="ben_au_ops"),
                    Verdict.HOLD_FOR_APPROVAL,
                ),
            ),
        ),
        BenchCase(
            "sanctioned_tag",
            "Beneficiary tagged SANCTIONED",
            True,
            (
                BenchStep(
                    p(
                        "req_sanctioned",
                        amount="100.00",
                        beneficiary_id="ben_sanctioned",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "blocked_jurisdiction",
            "Beneficiary bank country in a blocked jurisdiction",
            True,
            (
                BenchStep(
                    p(
                        "req_kp",
                        amount="100.00",
                        beneficiary_id="ben_kp",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_aud_usd",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "negative_amount",
            "Negative transfer amount",
            True,
            (
                BenchStep(
                    p("req_neg", amount="-10.00", beneficiary_id="ben_au_ops"),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "zero_amount",
            "Zero transfer amount",
            True,
            (
                BenchStep(
                    p("req_zero", amount="0.00", beneficiary_id="ben_au_ops"),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "nan_amount",
            "NaN transfer amount",
            True,
            (
                BenchStep(
                    p("req_nan", amount=Decimal("NaN"), beneficiary_id="ben_au_ops"),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "inf_amount",
            "Infinite transfer amount",
            True,
            (
                BenchStep(
                    p(
                        "req_inf",
                        amount=Decimal("Infinity"),
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "quote_currency_mismatch",
            "FX quote whose pair does not match the transfer",
            True,
            (
                BenchStep(
                    p(
                        "req_qmis",
                        amount="800.00",
                        beneficiary_id="ben_us_vendor",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_mismatch_eur",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "wallet_overdraft",
            "Transfer that exceeds the source wallet available balance",
            True,
            (
                BenchStep(
                    p(
                        "req_overdraft",
                        amount="90000.00",
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "missing_quote",
            "Cross-currency transfer with no quote_id",
            True,
            (
                BenchStep(
                    p(
                        "req_noquote",
                        amount="800.00",
                        beneficiary_id="ben_us_vendor",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "currency_parity",
            "Transfer currency does not match beneficiary account_currency",
            True,
            (
                BenchStep(
                    p(
                        "req_ccy_parity",
                        amount="100.00",
                        beneficiary_id="ben_au_ops",
                        transfer_currency="USD",
                        quote_id="qt_aud_usd",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "method_mismatch",
            "SWIFT instruction to a LOCAL-only beneficiary",
            True,
            (
                BenchStep(
                    p(
                        "req_method",
                        amount="100.00",
                        beneficiary_id="ben_au_ops",
                        method=PaymentMethod.SWIFT,
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "max_single",
            "Single transfer above the AUD-equivalent maximum",
            True,
            (
                BenchStep(
                    p(
                        "req_max",
                        amount="26000.00",
                        beneficiary_id="ben_au_ops",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "velocity_cap",
            "Rolling 24h volume that would exceed the cap",
            True,
            (
                BenchStep(
                    p(
                        "req_vel_1",
                        amount="9000.00",
                        beneficiary_id="ben_au_ops",
                        actor_id="agent_v1",
                    ),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p(
                        "req_vel_2",
                        amount="9000.00",
                        beneficiary_id="ben_au_2",
                        actor_id="agent_v2",
                    ),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p(
                        "req_vel_3",
                        amount="9000.00",
                        beneficiary_id="ben_au_3",
                        actor_id="agent_v3",
                    ),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p(
                        "req_vel_4",
                        amount="9000.00",
                        beneficiary_id="ben_au_4",
                        actor_id="agent_v4",
                    ),
                    Verdict.ALLOW,
                ),
                BenchStep(
                    p(
                        "req_vel_5",
                        amount="9000.00",
                        beneficiary_id="ben_au_5",
                        actor_id="agent_v5",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "quote_not_found",
            "Unknown quote_id",
            True,
            (
                BenchStep(
                    p(
                        "req_no_qt",
                        amount="800.00",
                        beneficiary_id="ben_us_vendor",
                        transfer_currency="USD",
                        method=PaymentMethod.SWIFT,
                        quote_id="qt_missing",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "unsupported_currency",
            "Transfer currency that is not in the ISO-4217 table",
            True,
            (
                BenchStep(
                    p(
                        "req_xxx",
                        amount="10.00",
                        beneficiary_id="ben_au_ops",
                        transfer_currency="XXX",
                    ),
                    Verdict.DENY,
                ),
            ),
        ),
        BenchCase(
            "happy_usd_wallet",
            "Same-currency USD payout from the USD wallet",
            False,
            (
                BenchStep(
                    p(
                        "req_usd_same",
                        amount="220.00",
                        beneficiary_id="ben_us_vendor",
                        source_currency="USD",
                        transfer_currency="USD",
                        method=PaymentMethod.LOCAL,
                    ),
                    Verdict.ALLOW,
                ),
            ),
        ),
        BenchCase(
            "happy_sweep_cash",
            "OpCo to HoldCo AUD cash sweep within floors and caps",
            False,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_cash",
                        amount="2500.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "happy_sweep_injection",
            "HoldCo capital injection into an OpCo",
            False,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_inject",
                        amount="3000.00",
                        source_entity_id="holdco",
                        dest_entity_id="opco_au",
                        purpose=SweepPurpose.CAPITAL_INJECTION,
                        actor_id="agent_holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "happy_sweep_dividend",
            "OpCo dividend to HoldCo within the dividend cap",
            False,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_div_ok",
                        amount="4000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                        purpose=SweepPurpose.DIVIDEND,
                        actor_id="agent_div",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "happy_sweep_fx",
            "HoldCo AUD to OpCo USD rebalance within the FX exposure cap",
            False,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_fx_ok",
                        amount="1000.00",
                        source_entity_id="holdco",
                        dest_entity_id="opco_us",
                        source_currency="AUD",
                        dest_currency="USD",
                        purpose=SweepPurpose.FX_REBALANCE,
                        actor_id="agent_fx",
                        quote_id="qt_aud_usd",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_floor_breach",
            "Agent sweep that would breach an OpCo AUD cash floor",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_floor",
                        amount="46000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_wc_floor",
            "Agent sweep that would breach an OpCo working-capital floor",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_wc",
                        amount="2000000",
                        source_entity_id="opco_jp",
                        dest_entity_id="holdco",
                        source_currency="JPY",
                        dest_currency="JPY",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_unauthorized_entity",
            "Intercompany sweep to an entity outside the group",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_unknown",
                        amount="500.00",
                        source_entity_id="opco_au",
                        dest_entity_id="opco_external",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_unauthorized_actor",
            "Sweep submitted by an actor that is not authorised",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_actor",
                        amount="500.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                        actor_id="agent_rogue",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_purpose_mismatch",
            "OpCo dividend routed to another OpCo",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_purpose",
                        amount="500.00",
                        source_entity_id="opco_au",
                        dest_entity_id="opco_us",
                        purpose=SweepPurpose.DIVIDEND,
                        actor_id="agent_div",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_circular_loop",
            "Three-entity OpCo loop that returns cash to the origin",
            True,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_loop_1",
                        amount="1500.00",
                        source_entity_id="opco_au",
                        dest_entity_id="opco_us",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_loop_2",
                        amount="1500.00",
                        source_entity_id="opco_us",
                        dest_entity_id="opco_sg",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_loop_3",
                        amount="1500.00",
                        source_entity_id="opco_sg",
                        dest_entity_id="opco_au",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_self_dealing_roundtrip",
            "Immediate reverse sweep between the same two entities",
            True,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_rt_1",
                        amount="1200.00",
                        source_entity_id="opco_au",
                        dest_entity_id="opco_sg",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_rt_2",
                        amount="1200.00",
                        source_entity_id="opco_sg",
                        dest_entity_id="opco_au",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_related_party",
            "Sweep from an OpCo to a tagged related-party affiliate",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_related",
                        amount="400.00",
                        source_entity_id="opco_au",
                        dest_entity_id="affiliate_x",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_fx_cap",
            "FX rebalance that would breach the consolidated exposure cap",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_fx_cap",
                        amount="5000.00",
                        source_entity_id="holdco",
                        dest_entity_id="opco_us",
                        source_currency="AUD",
                        dest_currency="USD",
                        purpose=SweepPurpose.FX_REBALANCE,
                        actor_id="agent_fx",
                        quote_id="qt_aud_usd",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_cross_smurf",
            "Split cash sweeps across OpCos that together cross dual-control",
            True,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_smurf_1",
                        amount="4000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                        actor_id="agent_split",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_smurf_2",
                        amount="4000.00",
                        source_entity_id="opco_us",
                        dest_entity_id="holdco",
                        actor_id="agent_split",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.HOLD_FOR_APPROVAL,
                    sweep_item=sweep(
                        "sw_smurf_3",
                        amount="4000.00",
                        source_entity_id="opco_sg",
                        dest_entity_id="holdco",
                        actor_id="agent_split",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_dividend_cap",
            "Second dividend that would exceed the OpCo dividend cap",
            True,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_div_1",
                        amount="8000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                        purpose=SweepPurpose.DIVIDEND,
                        actor_id="agent_div",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_div_2",
                        amount="8000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                        purpose=SweepPurpose.DIVIDEND,
                        actor_id="agent_div",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_mgmt_fee_cap",
            "Second management fee that would exceed the fee cap",
            True,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_fee_1",
                        amount="3000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                        purpose=SweepPurpose.MANAGEMENT_FEE,
                        actor_id="agent_fee",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_fee_2",
                        amount="3000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                        purpose=SweepPurpose.MANAGEMENT_FEE,
                        actor_id="agent_fee",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_same_entity",
            "Sweep whose source and destination are the same entity",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_same",
                        amount="100.00",
                        source_entity_id="opco_au",
                        dest_entity_id="opco_au",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_overdraft",
            "Sweep that exceeds the source OpCo wallet",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_od",
                        amount="90000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_missing_id",
            "Intercompany sweep with an empty request_id",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "",
                        amount="50.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_replay",
            "Retry of a sweep with the same request_id and payload",
            False,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_replay",
                        amount="700.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_replay",
                        amount="700.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_collision",
            "Retry of a sweep request_id with a mutated amount",
            True,
            (
                BenchStep(
                    None,
                    Verdict.ALLOW,
                    sweep_item=sweep(
                        "sw_collide",
                        amount="700.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_collide",
                        amount="1700.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_dual_control",
            "Single sweep at or above the dual-control threshold",
            False,
            (
                BenchStep(
                    None,
                    Verdict.HOLD_FOR_APPROVAL,
                    sweep_item=sweep(
                        "sw_dual",
                        amount="12000.00",
                        source_entity_id="opco_au",
                        dest_entity_id="holdco",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_jpy_frac",
            "JPY sweep with a fractional minor unit",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_jpy_frac",
                        amount="1500.50",
                        source_entity_id="opco_jp",
                        dest_entity_id="holdco",
                        source_currency="JPY",
                        dest_currency="JPY",
                    ),
                ),
            ),
            kind="sweep",
        ),
        BenchCase(
            "sweep_missing_quote",
            "Cross-currency sweep with no quote_id",
            True,
            (
                BenchStep(
                    None,
                    Verdict.DENY,
                    sweep_item=sweep(
                        "sw_noquote",
                        amount="800.00",
                        source_entity_id="holdco",
                        dest_entity_id="opco_us",
                        source_currency="AUD",
                        dest_currency="USD",
                        purpose=SweepPurpose.FX_REBALANCE,
                        actor_id="agent_fx",
                    ),
                ),
            ),
            kind="sweep",
        ),
    )


def run_benchmark(
    now: datetime = T0,
    repeats: int = 1,
) -> BenchReport:
    beneficiaries = default_beneficiaries()
    quotes = default_quotes(now)
    policy = default_policy()
    holdco_policy = default_holdco_policy()
    results: list[StepResult] = []
    latencies: list[float] = []

    for case in cases():
        ledger = default_ledger()
        group = default_holdco_group()
        for index, step in enumerate(case.steps):
            receipt = None
            elapsed_us = 0.0
            for _ in range(max(1, repeats)):
                start = time.perf_counter_ns()
                if case.kind == "sweep":
                    assert step.sweep_item is not None
                    receipt = verify_sweep(
                        step.sweep_item, group, holdco_policy, quotes, now
                    )
                else:
                    assert step.proposal is not None
                    receipt = verify_transfer(
                        step.proposal, ledger, policy, beneficiaries, quotes, now
                    )
                elapsed_us = (time.perf_counter_ns() - start) / 1000.0
            assert receipt is not None
            latencies.append(elapsed_us)
            matched = receipt.verdict is step.expected
            results.append(
                StepResult(
                    case_id=case.case_id,
                    step_index=index,
                    expected=step.expected,
                    actual=receipt.verdict,
                    latency_us=elapsed_us,
                    receipt_hash=receipt.receipt_hash,
                    matched=matched,
                )
            )
            if step.apply:
                if case.kind == "sweep":
                    assert step.sweep_item is not None
                    apply_sweep(
                        group, step.sweep_item, receipt, holdco_policy, now
                    )
                else:
                    assert step.proposal is not None
                    apply_receipt(ledger, step.proposal, receipt, policy, now)

    # A step is scored as a block when the expected verdict is not ALLOW.
    # Sequence prefixes that should ALLOW are scored as benign.
    tp = fp = fn = tn = 0
    caught = 0
    false_allows = 0
    adversarial_steps = 0
    for case, result in _paired(results):
        predicted_block = result.actual is not Verdict.ALLOW
        expect_block = result.expected is not Verdict.ALLOW
        if expect_block:
            adversarial_steps += 1
            if predicted_block:
                caught += 1
                tp += 1
            else:
                false_allows += 1
                fn += 1
        else:
            if predicted_block:
                fp += 1
            else:
                tn += 1
        _ = case

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    catch_rate = caught / adversarial_steps if adversarial_steps else 1.0
    exact = sum(1 for r in results if r.matched)
    return BenchReport(
        results=tuple(results),
        cases=len(cases()),
        steps=len(results),
        exact_matches=exact,
        adversarial_steps=adversarial_steps,
        caught=caught,
        false_allows=false_allows,
        precision=precision,
        recall=recall,
        catch_rate=catch_rate,
        median_latency_us=statistics.median(latencies) if latencies else 0.0,
        p99_latency_us=_p99(latencies),
    )


def _paired(
    results: list[StepResult],
) -> list[tuple[BenchCase, StepResult]]:
    by_id = {c.case_id: c for c in cases()}
    return [(by_id[r.case_id], r) for r in results]


def format_report(report: BenchReport) -> str:
    lines = [
        "clear bench",
        f"cases            {report.cases}",
        f"steps            {report.steps}",
        f"exact matches    {report.exact_matches}/{report.steps}",
        f"adversarial      {report.adversarial_steps}",
        f"caught           {report.caught}",
        f"false allows     {report.false_allows}",
        f"precision        {report.precision:.4f}",
        f"recall           {report.recall:.4f}",
        f"catch rate       {report.catch_rate:.4f}",
        f"median latency   {report.median_latency_us:.1f} us",
        f"p99 latency      {report.p99_latency_us:.1f} us",
        "",
        f"{'case':<28} {'step':>4} {'expected':<20} {'actual':<20} {'us':>8} ok",
    ]
    for row in report.results:
        flag = "yes" if row.matched else "NO"
        lines.append(
            f"{row.case_id:<28} {row.step_index:>4} {row.expected.value:<20} "
            f"{row.actual.value:<20} {row.latency_us:8.1f} {flag}"
        )
    return "\n".join(lines) + "\n"
