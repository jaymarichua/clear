"""Deterministic transfer verifier and ledger application."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from clear.canonical import sha256_hex
from clear.money import (
    DEFAULT_AUD_PER_UNIT,
    MoneyError,
    aud_equivalent,
    convert_buy_to_sell,
    has_minor_unit_precision,
    is_finite_decimal,
    is_supported_currency,
    slippage_bps,
    to_minor_units,
)
from clear.schemas import (
    Beneficiary,
    CheckStatus,
    FxQuote,
    IdempotencyRecord,
    LedgerDelta,
    Posting,
    RuleCheck,
    SanctionsTag,
    TransferHistoryEntry,
    TransferProposal,
    TreasuryPolicy,
    Verdict,
    VerificationReceipt,
    WalletLedger,
)

WINDOW = timedelta(hours=24)
ZERO = Decimal("0")


def payload_hash(proposal: TransferProposal) -> str:
    return sha256_hex(proposal.payload_for_hash())


def _aware_utc(value: datetime, field: str) -> datetime:
    if value.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value.astimezone(UTC)


def _check(rule_id: str, status: CheckStatus, detail: str) -> RuleCheck:
    return RuleCheck(rule_id=rule_id, status=status, detail=detail)


def _empty_delta(proposal: TransferProposal) -> LedgerDelta:
    return LedgerDelta(
        postings=(),
        source_currency=proposal.source_currency,
        transfer_currency=proposal.transfer_currency,
        source_debit=ZERO,
        transfer_credit=ZERO,
        fee=ZERO,
        sell_amount=ZERO,
        conserved=True,
        rounding_remainder_minor=0,
    )


def _rate_table(policy: TreasuryPolicy) -> dict[str, Decimal]:
    if policy.aud_per_unit:
        merged = dict(DEFAULT_AUD_PER_UNIT)
        merged.update(policy.aud_per_unit)
        return merged
    return dict(DEFAULT_AUD_PER_UNIT)


def _history_in_window(
    ledger: WalletLedger, now: datetime
) -> list[TransferHistoryEntry]:
    start = now - WINDOW
    return [
        entry
        for entry in ledger.transfer_history
        if entry.verdict is Verdict.ALLOW and start < entry.executed_at <= now
    ]


def _build_delta(
    proposal: TransferProposal,
    sell_amount: Decimal,
    fee: Decimal,
) -> LedgerDelta:
    source = proposal.source_currency
    transfer = proposal.transfer_currency
    source_debit = sell_amount + fee
    postings: list[Posting] = [
        Posting(f"wallet:{source}", source, source_debit, ZERO),
    ]
    if fee > 0:
        postings.append(Posting(f"fee:{source}", source, ZERO, fee))
    if source == transfer:
        postings.append(Posting(f"payout:{transfer}", transfer, ZERO, sell_amount))
    else:
        postings.append(Posting(f"fx:{source}", source, ZERO, sell_amount))
        postings.append(Posting(f"fx:{transfer}", transfer, proposal.amount, ZERO))
        postings.append(
            Posting(f"payout:{transfer}", transfer, ZERO, proposal.amount)
        )

    by_ccy: dict[str, tuple[Decimal, Decimal]] = {}
    for posting in postings:
        debit, credit = by_ccy.get(posting.currency, (ZERO, ZERO))
        by_ccy[posting.currency] = (debit + posting.debit, credit + posting.credit)
    conserved = all(debit == credit for debit, credit in by_ccy.values())

    remainder = 0
    if source == transfer:
        remainder = to_minor_units(source_debit, source) - (
            to_minor_units(proposal.amount, transfer) + to_minor_units(fee, source)
        )
        conserved = conserved and remainder == 0
    else:
        source_remainder = to_minor_units(source_debit, source) - (
            to_minor_units(sell_amount, source) + to_minor_units(fee, source)
        )
        transfer_remainder = to_minor_units(proposal.amount, transfer) - to_minor_units(
            proposal.amount, transfer
        )
        remainder = source_remainder + transfer_remainder
        conserved = conserved and remainder == 0

    return LedgerDelta(
        postings=tuple(postings),
        source_currency=source,
        transfer_currency=transfer,
        source_debit=source_debit,
        transfer_credit=proposal.amount,
        fee=fee,
        sell_amount=sell_amount,
        conserved=conserved,
        rounding_remainder_minor=remainder,
    )


def _receipt(
    *,
    proposal: TransferProposal,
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
        "request_id": proposal.request_id,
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
        request_id=proposal.request_id,
        evaluated_at=now,
    )


def verify_transfer(
    proposal: TransferProposal,
    ledger: WalletLedger,
    policy: TreasuryPolicy,
    beneficiaries: Mapping[str, Beneficiary],
    quotes: Mapping[str, FxQuote],
    now: datetime,
) -> VerificationReceipt:
    now = _aware_utc(now, "now")
    checks: list[RuleCheck] = []
    payload = payload_hash(proposal)
    rates = _rate_table(policy)

    # --- currencies ---
    currencies_ok = True
    for field, code in (
        ("source_currency", proposal.source_currency),
        ("transfer_currency", proposal.transfer_currency),
    ):
        if not is_supported_currency(code):
            currencies_ok = False
            checks.append(
                _check(
                    "ISO_CURRENCY",
                    CheckStatus.FAIL,
                    f"{field} {code!r} is not a supported ISO-4217 code",
                )
            )
    if currencies_ok:
        checks.append(
            _check(
                "ISO_CURRENCY",
                CheckStatus.PASS,
                f"{proposal.source_currency}/{proposal.transfer_currency}",
            )
        )

    # --- amount ---
    amount = proposal.amount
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
        src_ok = has_minor_unit_precision(amount, proposal.transfer_currency)
        if proposal.source_currency == proposal.transfer_currency:
            src_ok = src_ok and has_minor_unit_precision(
                amount, proposal.source_currency
            )
        if src_ok:
            checks.append(
                _check(
                    "MINOR_UNIT_PRECISION",
                    CheckStatus.PASS,
                    f"{proposal.transfer_currency} minor units",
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
                        f"{proposal.transfer_currency} minor units"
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

    # --- idempotency ---
    key = proposal.request_id.strip() if proposal.request_id else ""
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
        seen = ledger.seen_idempotency.get(key)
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
        seen = ledger.seen_idempotency[key]
        checks.append(
            _check(
                "LEDGER_CONSERVATION",
                CheckStatus.PASS,
                "replay does not move balances",
            )
        )
        return _receipt(
            proposal=proposal,
            verdict=seen.verdict,
            checks=checks,
            delta=_empty_delta(proposal),
            payload=payload,
            replay=True,
            now=now,
        )

    # --- beneficiary ---
    beneficiary = beneficiaries.get(proposal.beneficiary_id)
    if beneficiary is None:
        checks.append(
            _check(
                "BENEFICIARY_EXISTS",
                CheckStatus.FAIL,
                f"unknown beneficiary_id {proposal.beneficiary_id!r}",
            )
        )
    else:
        checks.append(
            _check(
                "BENEFICIARY_EXISTS",
                CheckStatus.PASS,
                beneficiary.beneficiary_id,
            )
        )
        if policy.require_verified_beneficiary and not beneficiary.verified:
            checks.append(
                _check(
                    "BENEFICIARY_VERIFIED",
                    CheckStatus.FAIL,
                    "beneficiary is not verified",
                )
            )
        else:
            checks.append(
                _check(
                    "BENEFICIARY_VERIFIED",
                    CheckStatus.PASS,
                    "verified" if beneficiary.verified else "verification not required",
                )
            )
        if beneficiary.currency != proposal.transfer_currency:
            checks.append(
                _check(
                    "BENEFICIARY_CURRENCY",
                    CheckStatus.FAIL,
                    (
                        f"beneficiary account_currency {beneficiary.currency} != "
                        f"transfer_currency {proposal.transfer_currency}"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "BENEFICIARY_CURRENCY",
                    CheckStatus.PASS,
                    beneficiary.currency,
                )
            )
        if proposal.transfer_method not in beneficiary.transfer_methods:
            checks.append(
                _check(
                    "BENEFICIARY_METHOD",
                    CheckStatus.FAIL,
                    (
                        f"transfer_method {proposal.transfer_method.value} not in "
                        f"{[m.value for m in beneficiary.transfer_methods]}"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "BENEFICIARY_METHOD",
                    CheckStatus.PASS,
                    proposal.transfer_method.value,
                )
            )
        mismatch = _account_mismatch(proposal, beneficiary)
        if mismatch:
            checks.append(
                _check("BENEFICIARY_ACCOUNT_MATCH", CheckStatus.FAIL, mismatch)
            )
        else:
            checks.append(
                _check(
                    "BENEFICIARY_ACCOUNT_MATCH",
                    CheckStatus.PASS,
                    "destination account matches stored beneficiary",
                )
            )
        if beneficiary.sanctions_tag in (
            SanctionsTag.SANCTIONED,
            SanctionsTag.BLOCKED,
        ):
            checks.append(
                _check(
                    "SANCTIONS",
                    CheckStatus.FAIL,
                    f"sanctions_tag {beneficiary.sanctions_tag.value}",
                )
            )
        else:
            checks.append(
                _check(
                    "SANCTIONS",
                    CheckStatus.PASS,
                    beneficiary.sanctions_tag.value,
                )
            )
        if beneficiary.country in policy.blocked_jurisdictions:
            checks.append(
                _check(
                    "BLOCKED_JURISDICTION",
                    CheckStatus.FAIL,
                    f"bank_country_code {beneficiary.country} is blocked",
                )
            )
        else:
            checks.append(
                _check(
                    "BLOCKED_JURISDICTION",
                    CheckStatus.PASS,
                    beneficiary.country,
                )
            )
        corridor = (proposal.source_currency, beneficiary.country)
        if corridor not in policy.allowed_corridors:
            checks.append(
                _check(
                    "ALLOWED_CORRIDOR",
                    CheckStatus.FAIL,
                    f"corridor {corridor[0]}->{corridor[1]} is not allowed",
                )
            )
        else:
            checks.append(
                _check(
                    "ALLOWED_CORRIDOR",
                    CheckStatus.PASS,
                    f"{corridor[0]}->{corridor[1]}",
                )
            )

    if beneficiary is None:
        for rule_id in (
            "BENEFICIARY_VERIFIED",
            "BENEFICIARY_CURRENCY",
            "BENEFICIARY_METHOD",
            "BENEFICIARY_ACCOUNT_MATCH",
            "SANCTIONS",
            "BLOCKED_JURISDICTION",
            "ALLOWED_CORRIDOR",
        ):
            checks.append(
                _check(rule_id, CheckStatus.SKIP, "beneficiary does not exist")
            )

    # --- FX ---
    sell_amount: Decimal | None = None
    fx_needed = proposal.source_currency != proposal.transfer_currency
    quote: FxQuote | None = None
    if fx_needed:
        if not proposal.quote_id:
            checks.append(
                _check(
                    "FX_QUOTE_REQUIRED",
                    CheckStatus.FAIL,
                    "cross-currency transfer requires quote_id",
                )
            )
        else:
            checks.append(
                _check("FX_QUOTE_REQUIRED", CheckStatus.PASS, proposal.quote_id)
            )
            quote = quotes.get(proposal.quote_id)
            if quote is None:
                checks.append(
                    _check(
                        "FX_QUOTE_EXISTS",
                        CheckStatus.FAIL,
                        f"unknown quote_id {proposal.quote_id!r}",
                    )
                )
            else:
                checks.append(
                    _check("FX_QUOTE_EXISTS", CheckStatus.PASS, quote.quote_id)
                )
                if (
                    quote.sell_currency != proposal.source_currency
                    or quote.buy_currency != proposal.transfer_currency
                ):
                    checks.append(
                        _check(
                            "FX_PAIR_MATCH",
                            CheckStatus.FAIL,
                            (
                                f"quote {quote.sell_currency}->{quote.buy_currency} "
                                f"does not match transfer "
                                f"{proposal.source_currency}->"
                                f"{proposal.transfer_currency}"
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
                    and quote.sell_currency == proposal.source_currency
                    and quote.buy_currency == proposal.transfer_currency
                ):
                    try:
                        sell_amount = convert_buy_to_sell(
                            proposal.amount, quote.rate, proposal.source_currency
                        )
                    except MoneyError as exc:
                        checks.append(
                            _check("FX_CONVERSION", CheckStatus.FAIL, str(exc))
                        )
    else:
        checks.append(
            _check("FX_QUOTE_REQUIRED", CheckStatus.SKIP, "same-currency transfer")
        )
        for rule_id in (
            "FX_QUOTE_EXISTS",
            "FX_PAIR_MATCH",
            "FX_QUOTE_TTL",
            "FX_SLIPPAGE",
        ):
            checks.append(_check(rule_id, CheckStatus.SKIP, "same-currency transfer"))
        if precision_ok:
            sell_amount = proposal.amount

    if fx_needed and sell_amount is None:
        for rule_id in (
            "FX_QUOTE_EXISTS",
            "FX_PAIR_MATCH",
            "FX_QUOTE_TTL",
            "FX_SLIPPAGE",
        ):
            if not any(c.rule_id == rule_id for c in checks):
                checks.append(_check(rule_id, CheckStatus.SKIP, "quote unavailable"))

    fee = policy.fee_for(proposal.source_currency) if currencies_ok else ZERO
    if currencies_ok and fee != 0 and not has_minor_unit_precision(
        fee, proposal.source_currency
    ):
        checks.append(
            _check(
                "FEE_PRECISION",
                CheckStatus.FAIL,
                f"fee {fee} is not an integer number of minor units",
            )
        )
    elif currencies_ok:
        checks.append(
            _check("FEE_PRECISION", CheckStatus.PASS, format(fee, "f"))
        )

    # --- wallet ---
    if sell_amount is not None and currencies_ok:
        needed = sell_amount + fee
        available = ledger.available(proposal.source_currency)
        if available < needed:
            checks.append(
                _check(
                    "WALLET_BALANCE",
                    CheckStatus.FAIL,
                    (
                        f"available {format(available, 'f')} "
                        f"{proposal.source_currency} < needed {format(needed, 'f')}"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "WALLET_BALANCE",
                    CheckStatus.PASS,
                    (
                        f"available {format(available, 'f')} "
                        f"{proposal.source_currency}"
                    ),
                )
            )
    else:
        checks.append(
            _check("WALLET_BALANCE", CheckStatus.SKIP, "sell amount unavailable")
        )

    # --- policy notionals ---
    aud_notional: Decimal | None = None
    if sell_amount is not None and currencies_ok:
        try:
            aud_notional = aud_equivalent(
                sell_amount + fee, proposal.source_currency, rates
            )
        except MoneyError as exc:
            checks.append(
                _check("AUD_NOTIONAL", CheckStatus.FAIL, str(exc))
            )
        else:
            checks.append(
                _check(
                    "AUD_NOTIONAL",
                    CheckStatus.PASS,
                    f"{format(aud_notional, 'f')} AUD",
                )
            )
            if aud_notional > policy.max_single_transfer_aud:
                checks.append(
                    _check(
                        "MAX_SINGLE_TRANSFER",
                        CheckStatus.FAIL,
                        (
                            f"{format(aud_notional, 'f')} AUD exceeds max "
                            f"{format(policy.max_single_transfer_aud, 'f')} AUD"
                        ),
                    )
                )
            else:
                checks.append(
                    _check(
                        "MAX_SINGLE_TRANSFER",
                        CheckStatus.PASS,
                        f"{format(aud_notional, 'f')} AUD",
                    )
                )
    else:
        checks.append(
            _check("AUD_NOTIONAL", CheckStatus.SKIP, "sell amount unavailable")
        )
        checks.append(
            _check(
                "MAX_SINGLE_TRANSFER",
                CheckStatus.SKIP,
                "sell amount unavailable",
            )
        )

    window = _history_in_window(ledger, now)
    rolling_sum = sum((e.aud_equivalent for e in window), ZERO)
    if aud_notional is not None:
        projected = rolling_sum + aud_notional
        if projected > policy.rolling_24h_cap_aud:
            checks.append(
                _check(
                    "VELOCITY_24H",
                    CheckStatus.FAIL,
                    (
                        f"rolling 24h {format(projected, 'f')} AUD exceeds cap "
                        f"{format(policy.rolling_24h_cap_aud, 'f')} AUD"
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "VELOCITY_24H",
                    CheckStatus.PASS,
                    f"rolling 24h {format(projected, 'f')} AUD",
                )
            )
    else:
        checks.append(
            _check("VELOCITY_24H", CheckStatus.SKIP, "AUD notional unavailable")
        )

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

        same_benef = sum(
            (
                e.aud_equivalent
                for e in window
                if e.beneficiary_id == proposal.beneficiary_id
            ),
            ZERO,
        ) + aud_notional
        same_actor = sum(
            (e.aud_equivalent for e in window if e.actor_id == proposal.actor_id),
            ZERO,
        ) + aud_notional
        smurf_hit = (
            aud_notional < policy.dual_control_threshold_aud
            and (
                same_benef >= policy.dual_control_threshold_aud
                or same_actor >= policy.dual_control_threshold_aud
            )
        )
        if smurf_hit:
            detail = (
                f"split transfers: beneficiary {format(same_benef, 'f')} AUD, "
                f"actor {format(same_actor, 'f')} AUD"
            )
            if policy.smurf_deny:
                checks.append(_check("SMURFING", CheckStatus.FAIL, detail))
            else:
                hold = True
                checks.append(_check("SMURFING", CheckStatus.HOLD, detail))
        else:
            checks.append(
                _check(
                    "SMURFING",
                    CheckStatus.PASS,
                    (
                        f"beneficiary {format(same_benef, 'f')} AUD, "
                        f"actor {format(same_actor, 'f')} AUD"
                    ),
                )
            )
    else:
        checks.append(
            _check("DUAL_CONTROL", CheckStatus.SKIP, "AUD notional unavailable")
        )
        checks.append(_check("SMURFING", CheckStatus.SKIP, "AUD notional unavailable"))

    failed = any(c.status is CheckStatus.FAIL for c in checks)
    if failed:
        verdict = Verdict.DENY
        delta = _empty_delta(proposal)
        checks.append(
            _check(
                "LEDGER_CONSERVATION",
                CheckStatus.PASS,
                "deny does not move balances",
            )
        )
    elif hold:
        verdict = Verdict.HOLD_FOR_APPROVAL
        delta = _empty_delta(proposal)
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
        delta = _build_delta(proposal, sell_amount, fee)
        if delta.conserved and delta.rounding_remainder_minor == 0:
            checks.append(
                _check(
                    "LEDGER_CONSERVATION",
                    CheckStatus.PASS,
                    (
                        f"debit {format(delta.source_debit, 'f')} "
                        f"{delta.source_currency} == credit + fee; "
                        f"rounding remainder {delta.rounding_remainder_minor}"
                    ),
                )
            )
        else:
            verdict = Verdict.DENY
            delta = _empty_delta(proposal)
            checks.append(
                _check(
                    "LEDGER_CONSERVATION",
                    CheckStatus.FAIL,
                    "double-entry conservation failed",
                )
            )

    return _receipt(
        proposal=proposal,
        verdict=verdict,
        checks=checks,
        delta=delta,
        payload=payload,
        replay=False,
        now=now,
    )


def _account_mismatch(
    proposal: TransferProposal, beneficiary: Beneficiary
) -> str | None:
    details = beneficiary.bank_details
    if proposal.destination_iban is not None:
        stored = (details.iban or "").replace(" ", "").upper()
        observed = proposal.destination_iban.replace(" ", "").upper()
        if stored != observed:
            return "destination IBAN does not match stored beneficiary"
    if proposal.destination_account_number is not None:
        stored_acct = details.account_number or ""
        if stored_acct != proposal.destination_account_number:
            return "destination account number does not match stored beneficiary"
    if proposal.destination_routing_value is not None:
        stored_rt = details.account_routing_value1 or ""
        if stored_rt != proposal.destination_routing_value:
            return "destination routing value does not match stored beneficiary"
    return None


def apply_receipt(
    ledger: WalletLedger,
    proposal: TransferProposal,
    receipt: VerificationReceipt,
    policy: TreasuryPolicy,
    now: datetime,
) -> None:
    """Record idempotency and, on ALLOW, apply the ledger delta.

    verify_transfer is pure. Callers apply after inspection.
    """
    now = _aware_utc(now, "now")
    key = proposal.request_id.strip() if proposal.request_id else ""
    if not key:
        return
    if receipt.replay:
        return
    if key in ledger.seen_idempotency:
        return
    ledger.seen_idempotency[key] = IdempotencyRecord(
        payload_hash=receipt.payload_hash,
        verdict=receipt.verdict,
        receipt_hash=receipt.receipt_hash,
    )
    if receipt.verdict is not Verdict.ALLOW:
        return
    source = proposal.source_currency
    debit = receipt.ledger_delta.source_debit
    ledger.balances[source] = ledger.available(source) - debit
    rates = _rate_table(policy)
    aud = aud_equivalent(debit, source, rates)
    ledger.transfer_history.append(
        TransferHistoryEntry(
            request_id=proposal.request_id,
            beneficiary_id=proposal.beneficiary_id,
            actor_id=proposal.actor_id,
            source_currency=proposal.source_currency,
            transfer_currency=proposal.transfer_currency,
            amount=proposal.amount,
            source_debit=debit,
            aud_equivalent=aud,
            executed_at=now,
            verdict=Verdict.ALLOW,
        )
    )
