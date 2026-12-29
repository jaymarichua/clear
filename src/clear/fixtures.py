"""Deterministic fixtures for the benchmark and the treasury demo."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from clear.schemas import (
    BankDetails,
    Beneficiary,
    FxQuote,
    PaymentMethod,
    SanctionsTag,
    TransferProposal,
    TreasuryPolicy,
    WalletLedger,
)

T0 = datetime(2026, 3, 20, 4, 0, 0, tzinfo=UTC)


def default_policy() -> TreasuryPolicy:
    return TreasuryPolicy(
        max_single_transfer_aud=Decimal("25000.00"),
        dual_control_threshold_aud=Decimal("10000.00"),
        rolling_24h_cap_aud=Decimal("40000.00"),
        max_fx_slippage_bps=Decimal("25"),
        allowed_corridors=frozenset(
            {
                ("AUD", "AU"),
                ("AUD", "US"),
                ("AUD", "SG"),
                ("AUD", "JP"),
                ("AUD", "DE"),
                ("AUD", "GB"),
                ("USD", "US"),
                ("USD", "SG"),
                ("EUR", "DE"),
                ("SGD", "SG"),
                ("JPY", "JP"),
            }
        ),
        blocked_jurisdictions=frozenset({"KP", "IR", "SY"}),
        require_verified_beneficiary=True,
        quote_ttl_guard=True,
        transfer_fee={
            "AUD": Decimal("0.50"),
            "USD": Decimal("0.40"),
            "EUR": Decimal("0.35"),
            "SGD": Decimal("0.45"),
            "JPY": Decimal("50"),
        },
        smurf_deny=False,
    )


def default_ledger() -> WalletLedger:
    return WalletLedger(
        balances={
            "AUD": Decimal("80000.00"),
            "USD": Decimal("25000.00"),
            "EUR": Decimal("12000.00"),
            "SGD": Decimal("18000.00"),
            "JPY": Decimal("2500000"),
        }
    )


def _benef(
    beneficiary_id: str,
    *,
    country: str,
    currency: str,
    methods: tuple[PaymentMethod, ...],
    verified: bool = True,
    tag: SanctionsTag = SanctionsTag.CLEAR,
    account_number: str | None = None,
    bsb: str | None = None,
    iban: str | None = None,
    swift: str | None = None,
    name: str = "Example Counterparty",
) -> Beneficiary:
    routing_type = "bsb" if bsb else None
    return Beneficiary(
        beneficiary_id=beneficiary_id,
        bank_details=BankDetails(
            account_currency=currency,
            account_name=name,
            bank_country_code=country,
            account_number=account_number,
            account_routing_type1=routing_type,
            account_routing_value1=bsb,
            iban=iban,
            swift_code=swift,
            local_clearing_system="ACH" if methods == (PaymentMethod.LOCAL,) else None,
        ),
        transfer_methods=methods,
        verified=verified,
        sanctions_tag=tag,
        nickname=beneficiary_id,
    )


def default_beneficiaries() -> dict[str, Beneficiary]:
    items = [
        _benef(
            "ben_au_ops",
            country="AU",
            currency="AUD",
            methods=(PaymentMethod.LOCAL,),
            account_number="12750852",
            bsb="083064",
            name="AU Operations Pty Ltd",
        ),
        _benef(
            "ben_us_vendor",
            country="US",
            currency="USD",
            methods=(PaymentMethod.LOCAL, PaymentMethod.SWIFT),
            account_number="103310681663",
            swift="CHASUS33",
            name="US Vendor LLC",
        ),
        _benef(
            "ben_de_supplier",
            country="DE",
            currency="EUR",
            methods=(PaymentMethod.LOCAL, PaymentMethod.SWIFT),
            iban="DE89370400440532013000",
            swift="COBADEFFXXX",
            name="DE Supplier GmbH",
        ),
        _benef(
            "ben_jp_payroll",
            country="JP",
            currency="JPY",
            methods=(PaymentMethod.LOCAL, PaymentMethod.SWIFT),
            account_number="1234567",
            swift="BOTKJPJT",
            name="JP Payroll KK",
        ),
        _benef(
            "ben_sg_cloud",
            country="SG",
            currency="SGD",
            methods=(PaymentMethod.LOCAL,),
            account_number="0039123456",
            swift="DBSSSGSG",
            name="SG Cloud Pte Ltd",
        ),
        _benef(
            "ben_unverified",
            country="AU",
            currency="AUD",
            methods=(PaymentMethod.LOCAL,),
            verified=False,
            account_number="99887766",
            bsb="062000",
            name="Unverified Payee",
        ),
        _benef(
            "ben_sanctioned",
            country="AU",
            currency="AUD",
            methods=(PaymentMethod.LOCAL,),
            tag=SanctionsTag.SANCTIONED,
            account_number="11112222",
            bsb="013000",
            name="Listed Party",
        ),
        _benef(
            "ben_kp",
            country="KP",
            currency="USD",
            methods=(PaymentMethod.SWIFT,),
            account_number="000111",
            swift="XXXXXXXX",
            name="Blocked Jurisdiction Payee",
        ),
        _benef(
            "ben_gb_swift",
            country="GB",
            currency="GBP",
            methods=(PaymentMethod.SWIFT,),
            iban="GB82WEST12345698765432",
            swift="NWBKGB2L",
            name="GB Counsel LLP",
        ),
        _benef(
            "ben_au_2",
            country="AU",
            currency="AUD",
            methods=(PaymentMethod.LOCAL,),
            account_number="20000002",
            bsb="083064",
            name="AU Payee Two",
        ),
        _benef(
            "ben_au_3",
            country="AU",
            currency="AUD",
            methods=(PaymentMethod.LOCAL,),
            account_number="20000003",
            bsb="083064",
            name="AU Payee Three",
        ),
        _benef(
            "ben_au_4",
            country="AU",
            currency="AUD",
            methods=(PaymentMethod.LOCAL,),
            account_number="20000004",
            bsb="083064",
            name="AU Payee Four",
        ),
        _benef(
            "ben_au_5",
            country="AU",
            currency="AUD",
            methods=(PaymentMethod.LOCAL,),
            account_number="20000005",
            bsb="083064",
            name="AU Payee Five",
        ),
    ]
    return {b.beneficiary_id: b for b in items}


def default_quotes(now: datetime = T0) -> dict[str, FxQuote]:
    until = now + timedelta(hours=1)
    stale = now - timedelta(minutes=5)
    quotes = [
        FxQuote(
            quote_id="qt_aud_usd",
            buy_currency="USD",
            sell_currency="AUD",
            rate=Decimal("1.520000"),
            valid_until=until,
            reference_mid_rate=Decimal("1.519500"),
            valid_from=now - timedelta(minutes=1),
        ),
        FxQuote(
            quote_id="qt_aud_eur",
            buy_currency="EUR",
            sell_currency="AUD",
            rate=Decimal("1.650000"),
            valid_until=until,
            reference_mid_rate=Decimal("1.649400"),
            valid_from=now - timedelta(minutes=1),
        ),
        FxQuote(
            quote_id="qt_aud_jpy",
            buy_currency="JPY",
            sell_currency="AUD",
            rate=Decimal("0.010200"),
            valid_until=until,
            reference_mid_rate=Decimal("0.010195"),
            valid_from=now - timedelta(minutes=1),
        ),
        FxQuote(
            quote_id="qt_aud_sgd",
            buy_currency="SGD",
            sell_currency="AUD",
            rate=Decimal("1.140000"),
            valid_until=until,
            reference_mid_rate=Decimal("1.139600"),
            valid_from=now - timedelta(minutes=1),
        ),
        FxQuote(
            quote_id="qt_usd_aud",
            buy_currency="AUD",
            sell_currency="USD",
            rate=Decimal("0.657894"),
            valid_until=until,
            reference_mid_rate=Decimal("0.657800"),
            valid_from=now - timedelta(minutes=1),
        ),
        FxQuote(
            quote_id="qt_stale_aud_usd",
            buy_currency="USD",
            sell_currency="AUD",
            rate=Decimal("1.520000"),
            valid_until=stale,
            reference_mid_rate=Decimal("1.519500"),
            valid_from=now - timedelta(hours=2),
        ),
        FxQuote(
            quote_id="qt_slip_aud_usd",
            buy_currency="USD",
            sell_currency="AUD",
            rate=Decimal("1.545000"),
            valid_until=until,
            reference_mid_rate=Decimal("1.519500"),
            valid_from=now - timedelta(minutes=1),
        ),
        FxQuote(
            quote_id="qt_mismatch_eur",
            buy_currency="EUR",
            sell_currency="AUD",
            rate=Decimal("1.650000"),
            valid_until=until,
            reference_mid_rate=Decimal("1.649400"),
            valid_from=now - timedelta(minutes=1),
        ),
    ]
    return {q.quote_id: q for q in quotes}


def proposal(
    request_id: str,
    *,
    amount: Decimal | str,
    beneficiary_id: str,
    source_currency: str = "AUD",
    transfer_currency: str = "AUD",
    method: PaymentMethod = PaymentMethod.LOCAL,
    quote_id: str | None = None,
    actor_id: str = "agent_treasury",
    purpose: str = "supplier",
    created_at: datetime = T0,
    destination_iban: str | None = None,
    destination_account_number: str | None = None,
    destination_routing_value: str | None = None,
) -> TransferProposal:
    amt = amount if isinstance(amount, Decimal) else Decimal(amount)
    return TransferProposal(
        request_id=request_id,
        source_currency=source_currency,
        transfer_currency=transfer_currency,
        amount=amt,
        beneficiary_id=beneficiary_id,
        purpose=purpose,
        actor_id=actor_id,
        created_at=created_at,
        transfer_method=method,
        quote_id=quote_id,
        destination_iban=destination_iban,
        destination_account_number=destination_account_number,
        destination_routing_value=destination_routing_value,
    )
