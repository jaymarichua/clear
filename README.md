# clear

Deterministic verifier for agent-produced payments, FX conversions, and
treasury transfers. Schemas follow the public Airwallex API shapes for
beneficiaries, transfers, FX quotes, wallet balances, and `request_id`
idempotency. Runtime checks use `Decimal` and ISO-4217 integer minor units.
There are no floating-point amounts and no model calls.

## Architecture

```mermaid
flowchart LR
  P[TransferProposal] --> V[verify_transfer]
  L[WalletLedger] --> V
  Y[TreasuryPolicy] --> V
  B[Beneficiary map] --> V
  Q[FxQuote map] --> V
  V --> R[VerificationReceipt]
  R --> A{Verdict}
  A -->|ALLOW| D[apply_receipt]
  A -->|HOLD_FOR_APPROVAL| H[no balance change]
  A -->|DENY| H
  D --> L
```

`verify_transfer` is pure. It returns a `Verdict` (`ALLOW`,
`HOLD_FOR_APPROVAL`, `DENY`), a list of `RuleCheck` records, a SHA-256
`receipt_hash` over canonical JSON, and a `LedgerDelta`. On `ALLOW` the
delta is double-entry: per currency, debits equal credits, and
`source_debit = sell_amount + fee` with zero minor-unit remainder.
`apply_receipt` records the idempotency key and, on `ALLOW`, debits the
source wallet.

### Schema mapping

| clear | Airwallex public API |
| --- | --- |
| `Beneficiary.bank_details` | `beneficiary.bank_details` (`account_currency`, `bank_country_code`, `account_number`, `iban`, BSB via `account_routing_type1=bsb`) |
| `Beneficiary.transfer_methods` | `LOCAL` / `SWIFT` |
| `FxQuote.rate` | `client_rate` (sell currency per one buy currency) |
| `FxQuote.reference_mid_rate` | `mid_rate` |
| `FxQuote.valid_until` | `valid_to_at` |
| `TransferProposal.request_id` | transfer `request_id` idempotency key |
| `TransferProposal.amount` | `transfer_amount` |
| `TransferProposal.source_currency` / `transfer_currency` | same names |
| `TransferProposal.quote_id` | lockfx `quote_id` |
| `TransferProposal.purpose` | `reason` |
| `WalletLedger.balances` | current balances `available_amount` by currency |

A cross-currency transfer requires `quote.sell_currency == source_currency`
and `quote.buy_currency == transfer_currency`. Sell amount is
`quantize(amount * rate)` to the source currency minor unit.

### Checks

Hard denials include unsupported currency, non-finite or non-positive
amount, minor-unit precision, missing or colliding `request_id`, unknown
or unverified beneficiary, account / IBAN / routing mismatch, sanctions
tag, blocked jurisdiction, corridor not on the allow list, missing or
mismatched quote, expired quote, slippage above `max_fx_slippage_bps`,
insufficient available balance, single-transfer AUD cap, and 24h rolling
cap.

`HOLD_FOR_APPROVAL` is used when the AUD notional is at or above the
dual-control threshold, or when rolling 24h transfers to the same
beneficiary or the same `actor_id` cross that threshold while each
individual transfer sits below it.

Same `request_id` and same payload hash is a safe replay: the original
verdict is returned and balances do not move. Same `request_id` and a
different payload hash is `DENY`.

AUD notionals for policy limits use a fixed reference table in
`clear.money.DEFAULT_AUD_PER_UNIT`. Those rates are not live market data.

## Quickstart

```bash
python -m pip install -e ".[dev]"
clear bench
clear demo --html out/clear-demo.html
```

Library call:

```python
from clear.fixtures import (
    T0, default_beneficiaries, default_ledger, default_policy, default_quotes, proposal,
)
from clear.verifier import apply_receipt, verify_transfer

ledger = default_ledger()
item = proposal("req_1", amount="1250.00", beneficiary_id="ben_au_ops")
receipt = verify_transfer(
    item, ledger, default_policy(), default_beneficiaries(), default_quotes(), T0
)
apply_receipt(ledger, item, receipt, default_policy(), T0)
print(receipt.verdict, receipt.receipt_hash)
```

## Benchmark

Measured with `clear bench` on this tree, CPython 3.12.3:

| Metric | Value |
| --- | --- |
| Cases | 34 |
| Steps | 42 |
| Exact verdict matches | 42/42 |
| Adversarial steps | 27 |
| Caught | 27 |
| False allows | 0 |
| Precision | 1.0000 |
| Recall | 1.0000 |
| Catch rate | 1.0000 |
| Median latency | 125.0 us |
| p99 latency | 333.0 us |

The case list includes valid AUD/USD/EUR/JPY/SGD payouts, dual-control
holds, IBAN substitution, unverified and unknown beneficiaries, stale
quotes, excess slippage, idempotent replay, mutated retries, missing
`request_id`, JPY fractional and 100x amounts, split-transfer smurfing,
sanctioned and blocked corridors, negative/zero/NaN/Inf amounts, quote
pair mismatch, wallet overdraft, and the 24h velocity cap.

## Tests

```bash
ruff check src tests
mypy --strict src/clear
pytest
```

Hypothesis properties check same-currency conservation and FX minor-unit
conversion across random amounts.

## Licence

Apache-2.0. See `LICENSE`.
