"""Airwallex-aligned public schemas for beneficiaries, quotes, transfers, wallets.

Field names follow the public Airwallex API where a direct equivalent exists:
beneficiary bank_details, transfer request_id / transfer_currency / source_currency,
quote buy_currency / sell_currency / client_rate / mid_rate / valid_to_at,
and wallet available_amount. Amounts are Decimal, never float.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from clear.money import require_decimal


class PaymentMethod(StrEnum):
    LOCAL = "LOCAL"
    SWIFT = "SWIFT"


class SanctionsTag(StrEnum):
    CLEAR = "CLEAR"
    ALLOWLIST = "ALLOWLIST"
    SANCTIONED = "SANCTIONED"
    BLOCKED = "BLOCKED"


class Verdict(StrEnum):
    ALLOW = "ALLOW"
    HOLD_FOR_APPROVAL = "HOLD_FOR_APPROVAL"
    DENY = "DENY"


class CheckStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    HOLD = "HOLD"
    SKIP = "SKIP"


@dataclass(frozen=True)
class BankDetails:
    """Subset of Airwallex beneficiary.bank_details."""

    account_currency: str
    account_name: str
    bank_country_code: str
    account_number: str | None = None
    account_routing_type1: str | None = None
    account_routing_value1: str | None = None
    iban: str | None = None
    swift_code: str | None = None
    local_clearing_system: str | None = None

    @property
    def bsb(self) -> str | None:
        if self.account_routing_type1 == "bsb":
            return self.account_routing_value1
        return None

    def to_canonical(self) -> dict[str, Any]:
        return {
            "account_currency": self.account_currency,
            "account_name": self.account_name,
            "account_number": self.account_number,
            "account_routing_type1": self.account_routing_type1,
            "account_routing_value1": self.account_routing_value1,
            "bank_country_code": self.bank_country_code,
            "iban": self.iban,
            "local_clearing_system": self.local_clearing_system,
            "swift_code": self.swift_code,
        }


@dataclass(frozen=True)
class Beneficiary:
    """Stored beneficiary. Payment methods match Airwallex LOCAL / SWIFT."""

    beneficiary_id: str
    bank_details: BankDetails
    transfer_methods: tuple[PaymentMethod, ...]
    verified: bool
    sanctions_tag: SanctionsTag
    entity_type: str = "COMPANY"
    nickname: str | None = None

    @property
    def country(self) -> str:
        return self.bank_details.bank_country_code

    @property
    def currency(self) -> str:
        return self.bank_details.account_currency

    def to_canonical(self) -> dict[str, Any]:
        return {
            "bank_details": self.bank_details.to_canonical(),
            "beneficiary_id": self.beneficiary_id,
            "entity_type": self.entity_type,
            "nickname": self.nickname,
            "sanctions_tag": self.sanctions_tag.value,
            "transfer_methods": [m.value for m in self.transfer_methods],
            "verified": self.verified,
        }


@dataclass(frozen=True)
class FxQuote:
    """Locked FX quote. Rate is sell currency per one buy currency.

    Airwallex mapping: rate -> client_rate, reference_mid_rate -> mid_rate,
    valid_until -> valid_to_at.
    """

    quote_id: str
    buy_currency: str
    sell_currency: str
    rate: Decimal
    valid_until: datetime
    reference_mid_rate: Decimal
    valid_from: datetime | None = None
    buy_amount: Decimal | None = None
    sell_amount: Decimal | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "rate", require_decimal(self.rate, "rate"))
        object.__setattr__(
            self,
            "reference_mid_rate",
            require_decimal(self.reference_mid_rate, "reference_mid_rate"),
        )
        if self.buy_amount is not None:
            object.__setattr__(
                self, "buy_amount", require_decimal(self.buy_amount, "buy_amount")
            )
        if self.sell_amount is not None:
            object.__setattr__(
                self, "sell_amount", require_decimal(self.sell_amount, "sell_amount")
            )

    def to_canonical(self) -> dict[str, Any]:
        return {
            "buy_amount": self.buy_amount,
            "buy_currency": self.buy_currency,
            "quote_id": self.quote_id,
            "rate": self.rate,
            "reference_mid_rate": self.reference_mid_rate,
            "sell_amount": self.sell_amount,
            "sell_currency": self.sell_currency,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
        }


@dataclass(frozen=True)
class TransferProposal:
    """Agent-produced payout instruction.

    Airwallex mapping: request_id is the idempotency key, amount is
    transfer_amount, purpose is reason, transfer_method is LOCAL or SWIFT.
    Optional destination account fields detect IBAN / account substitution.
    """

    request_id: str
    source_currency: str
    transfer_currency: str
    amount: Decimal
    beneficiary_id: str
    purpose: str
    actor_id: str
    created_at: datetime
    transfer_method: PaymentMethod
    quote_id: str | None = None
    destination_iban: str | None = None
    destination_account_number: str | None = None
    destination_routing_value: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", require_decimal(self.amount, "amount"))

    @property
    def idempotency_key(self) -> str:
        return self.request_id

    def payload_for_hash(self) -> dict[str, Any]:
        return {
            "actor_id": self.actor_id,
            "amount": self.amount,
            "beneficiary_id": self.beneficiary_id,
            "created_at": self.created_at,
            "destination_account_number": self.destination_account_number,
            "destination_iban": self.destination_iban,
            "destination_routing_value": self.destination_routing_value,
            "purpose": self.purpose,
            "quote_id": self.quote_id,
            "request_id": self.request_id,
            "source_currency": self.source_currency,
            "transfer_currency": self.transfer_currency,
            "transfer_method": self.transfer_method.value,
        }

    def to_canonical(self) -> dict[str, Any]:
        return self.payload_for_hash()


@dataclass(frozen=True)
class IdempotencyRecord:
    payload_hash: str
    verdict: Verdict
    receipt_hash: str


@dataclass(frozen=True)
class TransferHistoryEntry:
    request_id: str
    beneficiary_id: str
    actor_id: str
    source_currency: str
    transfer_currency: str
    amount: Decimal
    source_debit: Decimal
    aud_equivalent: Decimal
    executed_at: datetime
    verdict: Verdict


@dataclass
class WalletLedger:
    """Multi-currency wallet plus idempotency and 24h history.

    balances map currency -> available_amount (Airwallex current balances).
    """

    balances: dict[str, Decimal]
    seen_idempotency: dict[str, IdempotencyRecord] = field(default_factory=dict)
    transfer_history: list[TransferHistoryEntry] = field(default_factory=list)
    pending_amount: dict[str, Decimal] = field(default_factory=dict)
    reserved_amount: dict[str, Decimal] = field(default_factory=dict)

    def available(self, currency: str) -> Decimal:
        return self.balances.get(currency, Decimal("0"))

    def to_canonical(self) -> dict[str, Any]:
        return {
            "balances": {k: self.balances[k] for k in sorted(self.balances)},
            "pending_amount": {
                k: self.pending_amount[k] for k in sorted(self.pending_amount)
            },
            "reserved_amount": {
                k: self.reserved_amount[k] for k in sorted(self.reserved_amount)
            },
            "seen_idempotency": {
                k: {
                    "payload_hash": rec.payload_hash,
                    "receipt_hash": rec.receipt_hash,
                    "verdict": rec.verdict.value,
                }
                for k, rec in sorted(self.seen_idempotency.items())
            },
            "transfer_history": [
                {
                    "actor_id": e.actor_id,
                    "amount": e.amount,
                    "aud_equivalent": e.aud_equivalent,
                    "beneficiary_id": e.beneficiary_id,
                    "executed_at": e.executed_at,
                    "request_id": e.request_id,
                    "source_currency": e.source_currency,
                    "source_debit": e.source_debit,
                    "transfer_currency": e.transfer_currency,
                    "verdict": e.verdict.value,
                }
                for e in self.transfer_history
            ],
        }


@dataclass(frozen=True)
class TreasuryPolicy:
    max_single_transfer_aud: Decimal
    dual_control_threshold_aud: Decimal
    rolling_24h_cap_aud: Decimal
    max_fx_slippage_bps: Decimal
    allowed_corridors: frozenset[tuple[str, str]]
    blocked_jurisdictions: frozenset[str]
    require_verified_beneficiary: bool
    quote_ttl_guard: bool
    transfer_fee: dict[str, Decimal] = field(default_factory=dict)
    aud_per_unit: dict[str, Decimal] = field(default_factory=dict)
    smurf_deny: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "max_single_transfer_aud",
            require_decimal(self.max_single_transfer_aud, "max_single_transfer_aud"),
        )
        object.__setattr__(
            self,
            "dual_control_threshold_aud",
            require_decimal(
                self.dual_control_threshold_aud, "dual_control_threshold_aud"
            ),
        )
        object.__setattr__(
            self,
            "rolling_24h_cap_aud",
            require_decimal(self.rolling_24h_cap_aud, "rolling_24h_cap_aud"),
        )
        object.__setattr__(
            self,
            "max_fx_slippage_bps",
            require_decimal(self.max_fx_slippage_bps, "max_fx_slippage_bps"),
        )
        fees = {
            ccy: require_decimal(amt, f"transfer_fee[{ccy}]")
            for ccy, amt in self.transfer_fee.items()
        }
        object.__setattr__(self, "transfer_fee", fees)
        rates = {
            ccy: require_decimal(rate, f"aud_per_unit[{ccy}]")
            for ccy, rate in self.aud_per_unit.items()
        }
        object.__setattr__(self, "aud_per_unit", rates)

    def fee_for(self, currency: str) -> Decimal:
        return self.transfer_fee.get(currency, Decimal("0"))

    def to_canonical(self) -> dict[str, Any]:
        return {
            "allowed_corridors": sorted(
                f"{src}->{dst}" for src, dst in self.allowed_corridors
            ),
            "aud_per_unit": {
                k: self.aud_per_unit[k] for k in sorted(self.aud_per_unit)
            },
            "blocked_jurisdictions": sorted(self.blocked_jurisdictions),
            "dual_control_threshold_aud": self.dual_control_threshold_aud,
            "max_fx_slippage_bps": self.max_fx_slippage_bps,
            "max_single_transfer_aud": self.max_single_transfer_aud,
            "quote_ttl_guard": self.quote_ttl_guard,
            "require_verified_beneficiary": self.require_verified_beneficiary,
            "rolling_24h_cap_aud": self.rolling_24h_cap_aud,
            "smurf_deny": self.smurf_deny,
            "transfer_fee": {
                k: self.transfer_fee[k] for k in sorted(self.transfer_fee)
            },
        }


@dataclass(frozen=True)
class RuleCheck:
    rule_id: str
    status: CheckStatus
    detail: str

    def to_canonical(self) -> dict[str, str]:
        return {
            "detail": self.detail,
            "rule_id": self.rule_id,
            "status": self.status.value,
        }


@dataclass(frozen=True)
class Posting:
    account: str
    currency: str
    debit: Decimal
    credit: Decimal

    def to_canonical(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "credit": self.credit,
            "currency": self.currency,
            "debit": self.debit,
        }


@dataclass(frozen=True)
class LedgerDelta:
    postings: tuple[Posting, ...]
    source_currency: str
    transfer_currency: str
    source_debit: Decimal
    transfer_credit: Decimal
    fee: Decimal
    sell_amount: Decimal
    conserved: bool
    rounding_remainder_minor: int

    def to_canonical(self) -> dict[str, Any]:
        return {
            "conserved": self.conserved,
            "fee": self.fee,
            "postings": [p.to_canonical() for p in self.postings],
            "rounding_remainder_minor": self.rounding_remainder_minor,
            "sell_amount": self.sell_amount,
            "source_currency": self.source_currency,
            "source_debit": self.source_debit,
            "transfer_credit": self.transfer_credit,
            "transfer_currency": self.transfer_currency,
        }


@dataclass(frozen=True)
class VerificationReceipt:
    verdict: Verdict
    checks: tuple[RuleCheck, ...]
    receipt_hash: str
    ledger_delta: LedgerDelta
    payload_hash: str
    replay: bool
    request_id: str
    evaluated_at: datetime

    def to_canonical(self) -> dict[str, Any]:
        return {
            "checks": [c.to_canonical() for c in self.checks],
            "evaluated_at": self.evaluated_at,
            "ledger_delta": self.ledger_delta.to_canonical(),
            "payload_hash": self.payload_hash,
            "replay": self.replay,
            "request_id": self.request_id,
            "verdict": self.verdict.value,
        }
