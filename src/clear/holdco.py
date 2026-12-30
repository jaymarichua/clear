"""Multi-entity HoldCo treasury verifier.

Permanent-capital holding company with operating subsidiaries, intercompany
sweeps, dividend and management-fee caps, per-OpCo liquidity floors,
consolidated FX exposure limits, and circular-transfer / self-dealing checks.
Amounts are Decimal and ISO-4217 minor units. Double-entry conservation
covers parent and subsidiary wallets plus group FX clearing accounts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from clear.canonical import sha256_hex
from clear.money import (
    DEFAULT_AUD_PER_UNIT,
    MoneyError,
    aud_equivalent,
    convert_buy_to_sell,
    has_minor_unit_precision,
    is_finite_decimal,
    is_supported_currency,
    require_decimal,
    slippage_bps,
    to_minor_units,
)
from clear.schemas import (
    CheckStatus,
    FxQuote,
    IdempotencyRecord,
    LedgerDelta,
    Posting,
    RuleCheck,
    Verdict,
    VerificationReceipt,
    WalletLedger,
)

WINDOW = timedelta(hours=24)
ZERO = Decimal("0")


class EntityKind(StrEnum):
    HOLDCO = "HOLDCO"
    OPCO = "OPCO"


class SweepPurpose(StrEnum):
    CASH_SWEEP = "CASH_SWEEP"
    DIVIDEND = "DIVIDEND"
    MANAGEMENT_FEE = "MANAGEMENT_FEE"
    CAPITAL_INJECTION = "CAPITAL_INJECTION"
    FX_REBALANCE = "FX_REBALANCE"


@dataclass
class Entity:
    """HoldCo or OpCo with its own multi-currency wallet and cash floors."""

    entity_id: str
    kind: EntityKind
    name: str
    ledger: WalletLedger
    functional_currency: str
    cash_floor: dict[str, Decimal] = field(default_factory=dict)
    working_capital_floor_aud: Decimal = ZERO
    related_party_ids: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        floors = {
            ccy: require_decimal(amt, f"cash_floor[{ccy}]")
            for ccy, amt in self.cash_floor.items()
        }
        object.__setattr__(self, "cash_floor", floors)
        object.__setattr__(
            self,
            "working_capital_floor_aud",
            require_decimal(
                self.working_capital_floor_aud, "working_capital_floor_aud"
            ),
        )

    def available(self, currency: str) -> Decimal:
        return self.ledger.available(currency)

    def to_canonical(self) -> dict[str, Any]:
        return {
            "cash_floor": {k: self.cash_floor[k] for k in sorted(self.cash_floor)},
            "entity_id": self.entity_id,
            "functional_currency": self.functional_currency,
            "kind": self.kind.value,
            "ledger": self.ledger.to_canonical(),
            "name": self.name,
            "related_party_ids": sorted(self.related_party_ids),
            "working_capital_floor_aud": self.working_capital_floor_aud,
        }


@dataclass(frozen=True)
class IntercompanySweep:
    """Agent-produced intercompany treasury instruction.

    `amount` is denominated in `dest_currency`. Cross-currency sweeps require
    a locked quote whose sell currency is `source_currency` and buy currency
    is `dest_currency`.
    """

    request_id: str
    source_entity_id: str
    dest_entity_id: str
    source_currency: str
    dest_currency: str
    amount: Decimal
    purpose: SweepPurpose
    actor_id: str
    created_at: datetime
    quote_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", require_decimal(self.amount, "amount"))

    def payload_for_hash(self) -> dict[str, Any]:
        return {
            "actor_id": self.actor_id,
            "amount": self.amount,
            "created_at": self.created_at,
            "dest_currency": self.dest_currency,
            "dest_entity_id": self.dest_entity_id,
            "purpose": self.purpose.value,
            "quote_id": self.quote_id,
            "request_id": self.request_id,
            "source_currency": self.source_currency,
            "source_entity_id": self.source_entity_id,
        }

    def to_canonical(self) -> dict[str, Any]:
        return self.payload_for_hash()


@dataclass(frozen=True)
class SweepHistoryEntry:
    request_id: str
    source_entity_id: str
    dest_entity_id: str
    source_currency: str
    dest_currency: str
    amount: Decimal
    source_debit: Decimal
    aud_equivalent: Decimal
    purpose: SweepPurpose
    actor_id: str
    executed_at: datetime
    verdict: Verdict


@dataclass
class HoldcoGroup:
    """Parent plus OpCo subsidiaries, group idempotency, and sweep history."""

    holdco_id: str
    entities: dict[str, Entity]
    seen_idempotency: dict[str, IdempotencyRecord] = field(default_factory=dict)
    sweep_history: list[SweepHistoryEntry] = field(default_factory=list)

    def entity(self, entity_id: str) -> Entity | None:
        return self.entities.get(entity_id)

    def to_canonical(self) -> dict[str, Any]:
        return {
            "entities": {
                k: self.entities[k].to_canonical() for k in sorted(self.entities)
            },
            "holdco_id": self.holdco_id,
            "seen_idempotency": {
                k: {
                    "payload_hash": rec.payload_hash,
                    "receipt_hash": rec.receipt_hash,
                    "verdict": rec.verdict.value,
                }
                for k, rec in sorted(self.seen_idempotency.items())
            },
            "sweep_history": [
                {
                    "actor_id": e.actor_id,
                    "amount": e.amount,
                    "aud_equivalent": e.aud_equivalent,
                    "dest_currency": e.dest_currency,
                    "dest_entity_id": e.dest_entity_id,
                    "executed_at": e.executed_at,
                    "purpose": e.purpose.value,
                    "request_id": e.request_id,
                    "source_currency": e.source_currency,
                    "source_debit": e.source_debit,
                    "source_entity_id": e.source_entity_id,
                    "verdict": e.verdict.value,
                }
                for e in self.sweep_history
            ],
        }


@dataclass(frozen=True)
class HoldcoPolicy:
    max_single_sweep_aud: Decimal
    dual_control_threshold_aud: Decimal
    dividend_cap_aud: Decimal
    management_fee_cap_aud: Decimal
    group_fx_exposure_cap_aud: Decimal
    max_fx_slippage_bps: Decimal
    authorized_actors: frozenset[str]
    allowed_purposes: dict[tuple[EntityKind, EntityKind], frozenset[SweepPurpose]]
    blocked_related_pairs: frozenset[tuple[str, str]] = field(
        default_factory=frozenset
    )
    quote_ttl_guard: bool = True
    smurf_deny: bool = False
    aud_per_unit: dict[str, Decimal] = field(default_factory=dict)
    circular_window_hours: int = 24

    def __post_init__(self) -> None:
        for name in (
            "max_single_sweep_aud",
            "dual_control_threshold_aud",
            "dividend_cap_aud",
            "management_fee_cap_aud",
            "group_fx_exposure_cap_aud",
            "max_fx_slippage_bps",
        ):
            object.__setattr__(
                self, name, require_decimal(getattr(self, name), name)
            )
        rates = {
            ccy: require_decimal(rate, f"aud_per_unit[{ccy}]")
            for ccy, rate in self.aud_per_unit.items()
        }
        object.__setattr__(self, "aud_per_unit", rates)

    def to_canonical(self) -> dict[str, Any]:
        purposes = {
            f"{src.value}->{dst.value}": sorted(p.value for p in allowed)
            for (src, dst), allowed in sorted(
                self.allowed_purposes.items(),
                key=lambda item: (item[0][0].value, item[0][1].value),
            )
        }
        return {
            "allowed_purposes": purposes,
            "aud_per_unit": {
                k: self.aud_per_unit[k] for k in sorted(self.aud_per_unit)
            },
            "authorized_actors": sorted(self.authorized_actors),
            "blocked_related_pairs": sorted(
                f"{a}->{b}" for a, b in self.blocked_related_pairs
            ),
            "circular_window_hours": self.circular_window_hours,
            "dividend_cap_aud": self.dividend_cap_aud,
            "dual_control_threshold_aud": self.dual_control_threshold_aud,
            "group_fx_exposure_cap_aud": self.group_fx_exposure_cap_aud,
            "management_fee_cap_aud": self.management_fee_cap_aud,
            "max_fx_slippage_bps": self.max_fx_slippage_bps,
            "max_single_sweep_aud": self.max_single_sweep_aud,
            "quote_ttl_guard": self.quote_ttl_guard,
            "smurf_deny": self.smurf_deny,
        }


def sweep_payload_hash(sweep: IntercompanySweep) -> str:
    return sha256_hex(sweep.payload_for_hash())


def _aware_utc(value: datetime, field: str) -> datetime:
    if value.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value.astimezone(UTC)


def _check(rule_id: str, status: CheckStatus, detail: str) -> RuleCheck:
    return RuleCheck(rule_id=rule_id, status=status, detail=detail)


def _empty_delta(sweep: IntercompanySweep) -> LedgerDelta:
    return LedgerDelta(
        postings=(),
        source_currency=sweep.source_currency,
        transfer_currency=sweep.dest_currency,
        source_debit=ZERO,
        transfer_credit=ZERO,
        fee=ZERO,
        sell_amount=ZERO,
        conserved=True,
        rounding_remainder_minor=0,
    )


def _rate_table(policy: HoldcoPolicy) -> dict[str, Decimal]:
    if policy.aud_per_unit:
        merged = dict(DEFAULT_AUD_PER_UNIT)
        merged.update(policy.aud_per_unit)
        return merged
    return dict(DEFAULT_AUD_PER_UNIT)


def _history_in_window(
    group: HoldcoGroup, now: datetime, hours: int
) -> list[SweepHistoryEntry]:
    start = now - timedelta(hours=hours)
    return [
        entry
        for entry in group.sweep_history
        if entry.verdict is Verdict.ALLOW and start < entry.executed_at <= now
    ]


def cash_aud(entity: Entity, rates: Mapping[str, Decimal]) -> Decimal:
    total = ZERO
    for currency, amount in entity.ledger.balances.items():
        if not is_supported_currency(currency):
            continue
        total += aud_equivalent(amount, currency, dict(rates))
    return total


def group_fx_exposure_aud(
    group: HoldcoGroup, rates: Mapping[str, Decimal]
) -> Decimal:
    """AUD-equivalent of every non-AUD wallet balance in the group."""
    total = ZERO
    for entity in group.entities.values():
        for currency, amount in entity.ledger.balances.items():
            if currency == "AUD" or not is_supported_currency(currency):
                continue
            total += aud_equivalent(amount, currency, dict(rates))
    return total


def _projected_fx_exposure(
    group: HoldcoGroup,
    sweep: IntercompanySweep,
    sell_amount: Decimal,
    rates: Mapping[str, Decimal],
) -> Decimal:
    current = group_fx_exposure_aud(group, rates)
    if sweep.source_currency != "AUD":
        current -= aud_equivalent(sell_amount, sweep.source_currency, dict(rates))
    if sweep.dest_currency != "AUD":
        current += aud_equivalent(sweep.amount, sweep.dest_currency, dict(rates))
    return current


def _build_delta(
    sweep: IntercompanySweep, sell_amount: Decimal
) -> LedgerDelta:
    source = sweep.source_currency
    dest = sweep.dest_currency
    source_acct = f"{sweep.source_entity_id}:wallet:{source}"
    dest_acct = f"{sweep.dest_entity_id}:wallet:{dest}"
    postings: list[Posting]
    if source == dest:
        postings = [
            Posting(source_acct, source, sell_amount, ZERO),
            Posting(dest_acct, dest, ZERO, sweep.amount),
        ]
    else:
        postings = [
            Posting(source_acct, source, sell_amount, ZERO),
            Posting(f"group:fx:{source}", source, ZERO, sell_amount),
            Posting(f"group:fx:{dest}", dest, sweep.amount, ZERO),
            Posting(dest_acct, dest, ZERO, sweep.amount),
        ]

    by_ccy: dict[str, tuple[Decimal, Decimal]] = {}
    for posting in postings:
        debit, credit = by_ccy.get(posting.currency, (ZERO, ZERO))
        by_ccy[posting.currency] = (debit + posting.debit, credit + posting.credit)
    conserved = all(debit == credit for debit, credit in by_ccy.values())

    remainder = 0
    if source == dest:
        remainder = to_minor_units(sell_amount, source) - to_minor_units(
            sweep.amount, dest
        )
        conserved = conserved and remainder == 0
    else:
        source_remainder = to_minor_units(sell_amount, source) - to_minor_units(
            sell_amount, source
        )
        dest_remainder = to_minor_units(sweep.amount, dest) - to_minor_units(
            sweep.amount, dest
        )
        remainder = source_remainder + dest_remainder
        conserved = conserved and remainder == 0

    return LedgerDelta(
        postings=tuple(postings),
        source_currency=source,
        transfer_currency=dest,
        source_debit=sell_amount,
        transfer_credit=sweep.amount,
        fee=ZERO,
        sell_amount=sell_amount,
        conserved=conserved,
        rounding_remainder_minor=remainder,
    )


def _receipt(
    *,
    sweep: IntercompanySweep,
    verdict: Verdict,
    checks: list[RuleCheck],
    delta: LedgerDelta,
    payload: str,
    replay: bool,
    now: datetime,
) -> VerificationReceipt:
    body = {
        "checks": [c.to_canonical() for c in checks],
        "evaluated_at": now,
        "ledger_delta": delta.to_canonical(),
        "payload_hash": payload,
        "replay": replay,
        "request_id": sweep.request_id,
        "verdict": verdict.value,
    }
    digest = sha256_hex(body)
    return VerificationReceipt(
        verdict=verdict,
        checks=tuple(checks),
        receipt_hash=digest,
        ledger_delta=delta,
        payload_hash=payload,
        replay=replay,
        request_id=sweep.request_id,
        evaluated_at=now,
    )


def _purpose_allowed(
    policy: HoldcoPolicy, source: Entity, dest: Entity, purpose: SweepPurpose
) -> bool:
    allowed = policy.allowed_purposes.get((source.kind, dest.kind), frozenset())
    return purpose in allowed


def _has_cycle(edges: list[tuple[str, str]], start: str, goal: str) -> bool:
    graph: dict[str, list[str]] = {}
    for src, dst in edges:
        graph.setdefault(src, []).append(dst)
    stack = [start]
    seen: set[str] = set()
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, ()))
    return False


def verify_sweep(
    sweep: IntercompanySweep,
    group: HoldcoGroup,
    policy: HoldcoPolicy,
    quotes: Mapping[str, FxQuote],
    now: datetime,
) -> VerificationReceipt:
    now = _aware_utc(now, "now")
    checks: list[RuleCheck] = []
    payload = sweep_payload_hash(sweep)
    rates = _rate_table(policy)

    currencies_ok = True
    for field_name, code in (
        ("source_currency", sweep.source_currency),
        ("dest_currency", sweep.dest_currency),
    ):
        if not is_supported_currency(code):
            currencies_ok = False
            checks.append(
                _check(
                    "ISO_CURRENCY",
                    CheckStatus.FAIL,
                    f"{field_name} {code!r} is not a supported ISO-4217 code",
                )
            )
    if currencies_ok:
        checks.append(
            _check(
                "ISO_CURRENCY",
                CheckStatus.PASS,
                f"{sweep.source_currency}/{sweep.dest_currency}",
            )
        )

    amount = sweep.amount
    if not isinstance(amount, Decimal) or not is_finite_decimal(amount):
        checks.append(
            _check(
                "POSITIVE_FINITE_AMOUNT",
                CheckStatus.FAIL,
                "amount must be a finite Decimal",
            )
        )
        amount_ok = False
    elif amount <= 0:
        checks.append(
            _check(
                "POSITIVE_FINITE_AMOUNT",
                CheckStatus.FAIL,
                f"amount {amount} is not positive",
            )
        )
        amount_ok = False
    else:
        checks.append(
            _check(
                "POSITIVE_FINITE_AMOUNT",
                CheckStatus.PASS,
                f"amount {format(amount, 'f')}",
            )
        )
        amount_ok = True

    precision_ok = False
    if currencies_ok and amount_ok:
        dest_ok = has_minor_unit_precision(amount, sweep.dest_currency)
        if sweep.source_currency == sweep.dest_currency:
            dest_ok = dest_ok and has_minor_unit_precision(
                amount, sweep.source_currency
            )
        if dest_ok:
            checks.append(
                _check(
                    "MINOR_UNIT_PRECISION",
                    CheckStatus.PASS,
                    f"{sweep.dest_currency} minor units",
                )
            )
            precision_ok = True
        else:
            checks.append(
                _check(
                    "MINOR_UNIT_PRECISION",
                    CheckStatus.FAIL,
                    (
                        f"amount {format(amount, 'f')} is not an integer number of "
                        f"{sweep.dest_currency} minor units"
                    ),
                )
            )
    else:
        checks.append(
            _check(
                "MINOR_UNIT_PRECISION",
                CheckStatus.SKIP,
                "currency or amount check failed",
            )
        )

    key = sweep.request_id.strip() if sweep.request_id else ""
    replay = False
    if not key:
        checks.append(
            _check(
                "IDEMPOTENCY_KEY",
                CheckStatus.FAIL,
                "request_id / idempotency key is required",
            )
        )
    else:
        checks.append(_check("IDEMPOTENCY_KEY", CheckStatus.PASS, key))
        seen = group.seen_idempotency.get(key)
        if seen is None:
            checks.append(
                _check(
                    "IDEMPOTENCY_REPLAY",
                    CheckStatus.PASS,
                    "first observation of request_id",
                )
            )
        elif seen.payload_hash == payload:
            replay = True
            checks.append(
                _check(
                    "IDEMPOTENCY_REPLAY",
                    CheckStatus.PASS,
                    f"safe replay of {seen.verdict.value}",
                )
            )
        else:
            checks.append(
                _check(
                    "IDEMPOTENCY_COLLISION",
                    CheckStatus.FAIL,
                    "same request_id with a different payload hash",
                )
            )

    if replay:
        seen = group.seen_idempotency[key]
        checks.append(
            _check(
                "LEDGER_CONSERVATION",
                CheckStatus.PASS,
                "replay does not move balances",
            )
        )
        return _receipt(
            sweep=sweep,
            verdict=seen.verdict,
            checks=checks,
            delta=_empty_delta(sweep),
            payload=payload,
            replay=True,
            now=now,
        )

    source = group.entity(sweep.source_entity_id)
    dest = group.entity(sweep.dest_entity_id)
    if source is None:
        checks.append(
            _check(
                "SOURCE_ENTITY_EXISTS",
                CheckStatus.FAIL,
                f"unknown source_entity_id {sweep.source_entity_id!r}",
            )
        )
    else:
        checks.append(
            _check("SOURCE_ENTITY_EXISTS", CheckStatus.PASS, source.entity_id)
        )
    if dest is None:
        checks.append(
            _check(
                "DEST_ENTITY_EXISTS",
                CheckStatus.FAIL,
                f"unknown dest_entity_id {sweep.dest_entity_id!r}",
            )
        )
    else:
        checks.append(
            _check("DEST_ENTITY_EXISTS", CheckStatus.PASS, dest.entity_id)
        )

    if sweep.actor_id in policy.authorized_actors:
        checks.append(
            _check("AUTHORIZED_ACTOR", CheckStatus.PASS, sweep.actor_id)
        )
    else:
        checks.append(
            _check(
                "AUTHORIZED_ACTOR",
                CheckStatus.FAIL,
                (
                    f"actor_id {sweep.actor_id!r} is not authorised "
                    "for intercompany sweeps"
                ),
            )
        )

    if source is not None and dest is not None:
        if source.entity_id == dest.entity_id:
            checks.append(
                _check(
                    "DISTINCT_ENTITIES",
                    CheckStatus.FAIL,
                    "source and destination entity are the same",
                )
            )
        else:
            checks.append(
                _check(
                    "DISTINCT_ENTITIES",
                    CheckStatus.PASS,
                    f"{source.entity_id}->{dest.entity_id}",
                )
            )
        if _purpose_allowed(policy, source, dest, sweep.purpose):
            checks.append(
                _check(
                    "AUTHORIZED_SWEEP",
                    CheckStatus.PASS,
                    (
                        f"{source.kind.value}->{dest.kind.value} "
                        f"{sweep.purpose.value}"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "AUTHORIZED_SWEEP",
                    CheckStatus.FAIL,
                    (
                        f"purpose {sweep.purpose.value} is not allowed for "
                        f"{source.kind.value}->{dest.kind.value}"
                    ),
                )
            )
    else:
        checks.append(
            _check("DISTINCT_ENTITIES", CheckStatus.SKIP, "entity missing")
        )
        checks.append(
            _check("AUTHORIZED_SWEEP", CheckStatus.SKIP, "entity missing")
        )

    sell_amount: Decimal | None = None
    fx_needed = sweep.source_currency != sweep.dest_currency
    quote: FxQuote | None = None
    if fx_needed:
        if not sweep.quote_id:
            checks.append(
                _check(
                    "FX_QUOTE_REQUIRED",
                    CheckStatus.FAIL,
                    "cross-currency sweep requires quote_id",
                )
            )
        else:
            checks.append(
                _check("FX_QUOTE_REQUIRED", CheckStatus.PASS, sweep.quote_id)
            )
            quote = quotes.get(sweep.quote_id)
            if quote is None:
                checks.append(
                    _check(
                        "FX_QUOTE_EXISTS",
                        CheckStatus.FAIL,
                        f"unknown quote_id {sweep.quote_id!r}",
                    )
                )
            else:
                checks.append(
                    _check("FX_QUOTE_EXISTS", CheckStatus.PASS, quote.quote_id)
                )
                if (
                    quote.sell_currency != sweep.source_currency
                    or quote.buy_currency != sweep.dest_currency
                ):
                    checks.append(
                        _check(
                            "FX_PAIR_MATCH",
                            CheckStatus.FAIL,
                            (
                                f"quote {quote.sell_currency}->{quote.buy_currency} "
                                f"does not match sweep "
                                f"{sweep.source_currency}->{sweep.dest_currency}"
                            ),
                        )
                    )
                else:
                    checks.append(
                        _check(
                            "FX_PAIR_MATCH",
                            CheckStatus.PASS,
                            f"{quote.sell_currency}->{quote.buy_currency}",
                        )
                    )
                valid_until = _aware_utc(quote.valid_until, "valid_until")
                valid_from_ok = True
                if quote.valid_from is not None:
                    valid_from_ok = _aware_utc(quote.valid_from, "valid_from") <= now
                if policy.quote_ttl_guard and (now > valid_until or not valid_from_ok):
                    checks.append(
                        _check(
                            "FX_QUOTE_TTL",
                            CheckStatus.FAIL,
                            f"quote expired or not yet valid at {now.isoformat()}",
                        )
                    )
                else:
                    checks.append(
                        _check(
                            "FX_QUOTE_TTL",
                            CheckStatus.PASS,
                            f"valid_until {valid_until.isoformat()}",
                        )
                    )
                try:
                    slip = slippage_bps(quote.rate, quote.reference_mid_rate)
                    if slip > policy.max_fx_slippage_bps:
                        checks.append(
                            _check(
                                "FX_SLIPPAGE",
                                CheckStatus.FAIL,
                                (
                                    f"slippage {format(slip, 'f')} bps exceeds "
                                    f"{format(policy.max_fx_slippage_bps, 'f')} bps"
                                ),
                            )
                        )
                    else:
                        checks.append(
                            _check(
                                "FX_SLIPPAGE",
                                CheckStatus.PASS,
                                f"slippage {format(slip, 'f')} bps",
                            )
                        )
                except MoneyError as exc:
                    checks.append(_check("FX_SLIPPAGE", CheckStatus.FAIL, str(exc)))
                if (
                    precision_ok
                    and quote.sell_currency == sweep.source_currency
                    and quote.buy_currency == sweep.dest_currency
                ):
                    try:
                        sell_amount = convert_buy_to_sell(
                            sweep.amount, quote.rate, sweep.source_currency
                        )
                    except MoneyError as exc:
                        checks.append(
                            _check("FX_CONVERSION", CheckStatus.FAIL, str(exc))
                        )
    else:
        checks.append(
            _check("FX_QUOTE_REQUIRED", CheckStatus.SKIP, "same-currency sweep")
        )
        for rule_id in (
            "FX_QUOTE_EXISTS",
            "FX_PAIR_MATCH",
            "FX_QUOTE_TTL",
            "FX_SLIPPAGE",
        ):
            checks.append(_check(rule_id, CheckStatus.SKIP, "same-currency sweep"))
        if precision_ok:
            sell_amount = sweep.amount

    if fx_needed and sell_amount is None:
        for rule_id in (
            "FX_QUOTE_EXISTS",
            "FX_PAIR_MATCH",
            "FX_QUOTE_TTL",
            "FX_SLIPPAGE",
        ):
            if not any(c.rule_id == rule_id for c in checks):
                checks.append(_check(rule_id, CheckStatus.SKIP, "quote unavailable"))

    if source is not None and sell_amount is not None and currencies_ok:
        available = source.available(sweep.source_currency)
        if available < sell_amount:
            checks.append(
                _check(
                    "SOURCE_BALANCE",
                    CheckStatus.FAIL,
                    (
                        f"available {format(available, 'f')} "
                        f"{sweep.source_currency} < needed {format(sell_amount, 'f')}"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "SOURCE_BALANCE",
                    CheckStatus.PASS,
                    f"available {format(available, 'f')} {sweep.source_currency}",
                )
            )
    else:
        checks.append(
            _check("SOURCE_BALANCE", CheckStatus.SKIP, "sell amount unavailable")
        )

    if (
        source is not None
        and source.kind is EntityKind.OPCO
        and sell_amount is not None
        and currencies_ok
    ):
        remaining = source.available(sweep.source_currency) - sell_amount
        floor = source.cash_floor.get(sweep.source_currency, ZERO)
        if remaining < floor:
            checks.append(
                _check(
                    "OPCO_CASH_FLOOR",
                    CheckStatus.FAIL,
                    (
                        f"{source.entity_id} {sweep.source_currency} remaining "
                        f"{format(remaining, 'f')} < floor {format(floor, 'f')}"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "OPCO_CASH_FLOOR",
                    CheckStatus.PASS,
                    (
                        f"{source.entity_id} {sweep.source_currency} remaining "
                        f"{format(remaining, 'f')}"
                    ),
                )
            )
        try:
            projected_cash = cash_aud(source, rates) - aud_equivalent(
                sell_amount, sweep.source_currency, rates
            )
            if sweep.dest_entity_id == source.entity_id:
                projected_cash = cash_aud(source, rates)
            if projected_cash < source.working_capital_floor_aud:
                checks.append(
                    _check(
                        "OPCO_WORKING_CAPITAL_FLOOR",
                        CheckStatus.FAIL,
                        (
                            f"{source.entity_id} working capital "
                            f"{format(projected_cash, 'f')} AUD < floor "
                            f"{format(source.working_capital_floor_aud, 'f')} AUD"
                        ),
                    )
                )
            else:
                checks.append(
                    _check(
                        "OPCO_WORKING_CAPITAL_FLOOR",
                        CheckStatus.PASS,
                        (
                            f"{source.entity_id} working capital "
                            f"{format(projected_cash, 'f')} AUD"
                        ),
                    )
                )
        except MoneyError as exc:
            checks.append(
                _check("OPCO_WORKING_CAPITAL_FLOOR", CheckStatus.FAIL, str(exc))
            )
    else:
        skip_reason = (
            "source is not an OpCo"
            if source is not None and source.kind is not EntityKind.OPCO
            else "sell amount or source unavailable"
        )
        checks.append(_check("OPCO_CASH_FLOOR", CheckStatus.SKIP, skip_reason))
        checks.append(
            _check("OPCO_WORKING_CAPITAL_FLOOR", CheckStatus.SKIP, skip_reason)
        )

    window = _history_in_window(group, now, policy.circular_window_hours)
    aud_notional: Decimal | None = None
    if sell_amount is not None and currencies_ok:
        try:
            aud_notional = aud_equivalent(
                sell_amount, sweep.source_currency, rates
            )
        except MoneyError as exc:
            checks.append(_check("AUD_NOTIONAL", CheckStatus.FAIL, str(exc)))
        else:
            checks.append(
                _check(
                    "AUD_NOTIONAL",
                    CheckStatus.PASS,
                    f"{format(aud_notional, 'f')} AUD",
                )
            )
            if aud_notional > policy.max_single_sweep_aud:
                checks.append(
                    _check(
                        "MAX_SINGLE_SWEEP",
                        CheckStatus.FAIL,
                        (
                            f"{format(aud_notional, 'f')} AUD exceeds max "
                            f"{format(policy.max_single_sweep_aud, 'f')} AUD"
                        ),
                    )
                )
            else:
                checks.append(
                    _check(
                        "MAX_SINGLE_SWEEP",
                        CheckStatus.PASS,
                        f"{format(aud_notional, 'f')} AUD",
                    )
                )
    else:
        checks.append(
            _check("AUD_NOTIONAL", CheckStatus.SKIP, "sell amount unavailable")
        )
        checks.append(
            _check("MAX_SINGLE_SWEEP", CheckStatus.SKIP, "sell amount unavailable")
        )

    if (
        source is not None
        and sweep.purpose is SweepPurpose.DIVIDEND
        and aud_notional is not None
    ):
        prior = sum(
            (
                e.aud_equivalent
                for e in window
                if e.source_entity_id == source.entity_id
                and e.purpose is SweepPurpose.DIVIDEND
            ),
            ZERO,
        )
        projected = prior + aud_notional
        if projected > policy.dividend_cap_aud:
            checks.append(
                _check(
                    "DIVIDEND_CAP",
                    CheckStatus.FAIL,
                    (
                        f"dividends {format(projected, 'f')} AUD exceed cap "
                        f"{format(policy.dividend_cap_aud, 'f')} AUD"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "DIVIDEND_CAP",
                    CheckStatus.PASS,
                    f"dividends {format(projected, 'f')} AUD",
                )
            )
    else:
        checks.append(
            _check("DIVIDEND_CAP", CheckStatus.SKIP, "purpose is not DIVIDEND")
        )

    if (
        source is not None
        and sweep.purpose is SweepPurpose.MANAGEMENT_FEE
        and aud_notional is not None
    ):
        prior = sum(
            (
                e.aud_equivalent
                for e in window
                if e.source_entity_id == source.entity_id
                and e.purpose is SweepPurpose.MANAGEMENT_FEE
            ),
            ZERO,
        )
        projected = prior + aud_notional
        if projected > policy.management_fee_cap_aud:
            checks.append(
                _check(
                    "MANAGEMENT_FEE_CAP",
                    CheckStatus.FAIL,
                    (
                        f"management fees {format(projected, 'f')} AUD exceed cap "
                        f"{format(policy.management_fee_cap_aud, 'f')} AUD"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "MANAGEMENT_FEE_CAP",
                    CheckStatus.PASS,
                    f"management fees {format(projected, 'f')} AUD",
                )
            )
    else:
        checks.append(
            _check(
                "MANAGEMENT_FEE_CAP",
                CheckStatus.SKIP,
                "purpose is not MANAGEMENT_FEE",
            )
        )

    if sell_amount is not None and currencies_ok:
        try:
            projected_fx = _projected_fx_exposure(
                group, sweep, sell_amount, rates
            )
            if projected_fx > policy.group_fx_exposure_cap_aud:
                checks.append(
                    _check(
                        "GROUP_FX_EXPOSURE",
                        CheckStatus.FAIL,
                        (
                            f"group FX exposure {format(projected_fx, 'f')} AUD "
                            f"exceeds cap "
                            f"{format(policy.group_fx_exposure_cap_aud, 'f')} AUD"
                        ),
                    )
                )
            else:
                checks.append(
                    _check(
                        "GROUP_FX_EXPOSURE",
                        CheckStatus.PASS,
                        f"group FX exposure {format(projected_fx, 'f')} AUD",
                    )
                )
        except MoneyError as exc:
            checks.append(_check("GROUP_FX_EXPOSURE", CheckStatus.FAIL, str(exc)))
    else:
        checks.append(
            _check(
                "GROUP_FX_EXPOSURE",
                CheckStatus.SKIP,
                "sell amount unavailable",
            )
        )

    if source is not None and dest is not None:
        edges = [(e.source_entity_id, e.dest_entity_id) for e in window]
        edges.append((source.entity_id, dest.entity_id))
        if source.entity_id != dest.entity_id and _has_cycle(
            edges, dest.entity_id, source.entity_id
        ):
            checks.append(
                _check(
                    "CIRCULAR_TRANSFER",
                    CheckStatus.FAIL,
                    (
                        f"sweep {source.entity_id}->{dest.entity_id} completes a "
                        f"cycle in the {policy.circular_window_hours}h window"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "CIRCULAR_TRANSFER",
                    CheckStatus.PASS,
                    "no cycle in the sweep window",
                )
            )

        reverse = any(
            e.source_entity_id == dest.entity_id
            and e.dest_entity_id == source.entity_id
            for e in window
        )
        related = (
            dest.entity_id in source.related_party_ids
            or source.entity_id in dest.related_party_ids
            or (source.entity_id, dest.entity_id) in policy.blocked_related_pairs
            or (dest.entity_id, source.entity_id) in policy.blocked_related_pairs
        )
        if source.entity_id == dest.entity_id or reverse or related:
            reason = (
                "source equals destination"
                if source.entity_id == dest.entity_id
                else (
                    "reverse sweep already executed in the window"
                    if reverse
                    else "related-party pair is blocked"
                )
            )
            checks.append(_check("SELF_DEALING", CheckStatus.FAIL, reason))
        else:
            checks.append(
                _check("SELF_DEALING", CheckStatus.PASS, "no self-dealing pattern")
            )
    else:
        checks.append(
            _check("CIRCULAR_TRANSFER", CheckStatus.SKIP, "entity missing")
        )
        checks.append(_check("SELF_DEALING", CheckStatus.SKIP, "entity missing"))

    hold = False
    if aud_notional is not None:
        if aud_notional >= policy.dual_control_threshold_aud:
            hold = True
            checks.append(
                _check(
                    "DUAL_CONTROL",
                    CheckStatus.HOLD,
                    (
                        f"{format(aud_notional, 'f')} AUD >= dual-control "
                        f"{format(policy.dual_control_threshold_aud, 'f')} AUD"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "DUAL_CONTROL",
                    CheckStatus.PASS,
                    f"{format(aud_notional, 'f')} AUD",
                )
            )
        same_actor = sum(
            (e.aud_equivalent for e in window if e.actor_id == sweep.actor_id),
            ZERO,
        ) + aud_notional
        same_source = sum(
            (
                e.aud_equivalent
                for e in window
                if e.source_entity_id == sweep.source_entity_id
            ),
            ZERO,
        ) + aud_notional
        smurf_hit = aud_notional < policy.dual_control_threshold_aud and (
            same_actor >= policy.dual_control_threshold_aud
            or same_source >= policy.dual_control_threshold_aud
        )
        if smurf_hit:
            detail = (
                f"split sweeps: actor {format(same_actor, 'f')} AUD, "
                f"source {format(same_source, 'f')} AUD"
            )
            if policy.smurf_deny:
                checks.append(
                    _check("CROSS_ENTITY_SMURFING", CheckStatus.FAIL, detail)
                )
            else:
                hold = True
                checks.append(
                    _check("CROSS_ENTITY_SMURFING", CheckStatus.HOLD, detail)
                )
        else:
            checks.append(
                _check(
                    "CROSS_ENTITY_SMURFING",
                    CheckStatus.PASS,
                    (
                        f"actor {format(same_actor, 'f')} AUD, "
                        f"source {format(same_source, 'f')} AUD"
                    ),
                )
            )
    else:
        checks.append(
            _check("DUAL_CONTROL", CheckStatus.SKIP, "AUD notional unavailable")
        )
        checks.append(
            _check(
                "CROSS_ENTITY_SMURFING",
                CheckStatus.SKIP,
                "AUD notional unavailable",
            )
        )

    failed = any(c.status is CheckStatus.FAIL for c in checks)
    if failed:
        verdict = Verdict.DENY
        delta = _empty_delta(sweep)
        checks.append(
            _check(
                "LEDGER_CONSERVATION",
                CheckStatus.PASS,
                "deny does not move balances",
            )
        )
    elif hold:
        verdict = Verdict.HOLD_FOR_APPROVAL
        delta = _empty_delta(sweep)
        checks.append(
            _check(
                "LEDGER_CONSERVATION",
                CheckStatus.PASS,
                "hold does not move balances until approval",
            )
        )
    else:
        verdict = Verdict.ALLOW
        assert sell_amount is not None
        delta = _build_delta(sweep, sell_amount)
        if delta.conserved and delta.rounding_remainder_minor == 0:
            checks.append(
                _check(
                    "LEDGER_CONSERVATION",
                    CheckStatus.PASS,
                    (
                        f"debit {format(delta.source_debit, 'f')} "
                        f"{delta.source_currency} == credit "
                        f"{format(delta.transfer_credit, 'f')} "
                        f"{delta.transfer_currency}; "
                        f"rounding remainder {delta.rounding_remainder_minor}"
                    ),
                )
            )
        else:
            verdict = Verdict.DENY
            delta = _empty_delta(sweep)
            checks.append(
                _check(
                    "LEDGER_CONSERVATION",
                    CheckStatus.FAIL,
                    "double-entry conservation failed",
                )
            )

    return _receipt(
        sweep=sweep,
        verdict=verdict,
        checks=checks,
        delta=delta,
        payload=payload,
        replay=False,
        now=now,
    )


def apply_sweep(
    group: HoldcoGroup,
    sweep: IntercompanySweep,
    receipt: VerificationReceipt,
    policy: HoldcoPolicy,
    now: datetime,
) -> None:
    """Record idempotency and, on ALLOW, move cash from source to dest."""
    now = _aware_utc(now, "now")
    key = sweep.request_id.strip() if sweep.request_id else ""
    if not key:
        return
    if receipt.replay:
        return
    if key in group.seen_idempotency:
        return
    group.seen_idempotency[key] = IdempotencyRecord(
        payload_hash=receipt.payload_hash,
        verdict=receipt.verdict,
        receipt_hash=receipt.receipt_hash,
    )
    if receipt.verdict is not Verdict.ALLOW:
        return
    source = group.entity(sweep.source_entity_id)
    dest = group.entity(sweep.dest_entity_id)
    if source is None or dest is None:
        return
    debit = receipt.ledger_delta.source_debit
    credit = receipt.ledger_delta.transfer_credit
    source.ledger.balances[sweep.source_currency] = (
        source.available(sweep.source_currency) - debit
    )
    dest.ledger.balances[sweep.dest_currency] = (
        dest.available(sweep.dest_currency) + credit
    )
    rates = _rate_table(policy)
    aud = aud_equivalent(debit, sweep.source_currency, rates)
    group.sweep_history.append(
        SweepHistoryEntry(
            request_id=sweep.request_id,
            source_entity_id=sweep.source_entity_id,
            dest_entity_id=sweep.dest_entity_id,
            source_currency=sweep.source_currency,
            dest_currency=sweep.dest_currency,
            amount=sweep.amount,
            source_debit=debit,
            aud_equivalent=aud,
            purpose=sweep.purpose,
            actor_id=sweep.actor_id,
            executed_at=now,
            verdict=Verdict.ALLOW,
        )
    )


def group_cash_by_currency(group: HoldcoGroup) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for entity in group.entities.values():
        for currency, amount in entity.ledger.balances.items():
            totals[currency] = totals.get(currency, ZERO) + amount
    return totals
