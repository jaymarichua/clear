# clear

Deterministic verifier for agent-produced payments, FX conversions,
single-entity payouts, and multi-entity HoldCo treasury. Schemas follow the
public Airwallex API shapes for beneficiaries, transfers, FX quotes, wallet
balances, and `request_id` idempotency. Runtime checks use `Decimal` and
ISO-4217 integer minor units. There are no floating-point amounts and no
model calls.

## Architecture

```mermaid
flowchart LR
  P[TransferProposal] --> V[verify_transfer]
  S[IntercompanySweep] --> H[verify_sweep]
  L[WalletLedger] --> V
  G[HoldcoGroup] --> H
  Y[TreasuryPolicy] --> V
  HP[HoldcoPolicy] --> H
  V --> R[VerificationReceipt]
  H --> R
  R --> A{Verdict}
  A -->|ALLOW| D[apply]
  A -->|HOLD_FOR_APPROVAL| X[no balance change]
  A -->|DENY| X
```

`verify_transfer` and `verify_sweep` are pure. Each returns a `Verdict`
(`ALLOW`, `HOLD_FOR_APPROVAL`, `DENY`), a list of `RuleCheck` records, a
SHA-256 `receipt_hash` over canonical JSON, and a `LedgerDelta`. On `ALLOW`
the delta is double-entry: per currency, debits equal credits, and
`source_debit = sell_amount + fee` with zero minor-unit remainder.
`apply_receipt` and `apply_sweep` record the idempotency key and, on
`ALLOW`, move balances.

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

### Single-entity checks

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

### HoldCo and intercompany checks

`clear.holdco` models a permanent-capital holding company with operating
subsidiaries. Each entity keeps its own multi-currency wallet. Intercompany
sweeps move cash between group members and are checked for:

- authorised actors and purpose by entity kind (`CASH_SWEEP`, `DIVIDEND`,
  `MANAGEMENT_FEE`, `CAPITAL_INJECTION`, `FX_REBALANCE`)
- per-OpCo cash floors and AUD working-capital floors
- dividend and management-fee caps
- consolidated non-AUD exposure against `group_fx_exposure_cap_aud`
- circular transfer loops and self-dealing (same entity, reverse sweep,
  related-party pair)
- cross-entity smurfing across split sweeps

Same-currency sweeps debit the source wallet and credit the destination
wallet. Cross-currency sweeps also post through `group:fx` clearing
accounts so each currency remains conserved across parent and subsidiaries.

## Quickstart

```bash
python -m pip install -e ".[dev]"
clear bench
clear demo --html out/clear-demo.html
clear serve --host 127.0.0.1 --port 8080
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

HoldCo sweep:

```python
from clear.fixtures import (
    T0, default_holdco_group, default_holdco_policy, default_quotes, sweep,
)
from clear.holdco import apply_sweep, verify_sweep

group = default_holdco_group()
item = sweep("sw_1", amount="2500.00", source_entity_id="opco_au", dest_entity_id="holdco")
receipt = verify_sweep(item, group, default_holdco_policy(), default_quotes(), T0)
apply_sweep(group, item, receipt, default_holdco_policy(), T0)
print(receipt.verdict, receipt.receipt_hash)
```

## HTTP and MCP

`clear serve` starts a stdlib HTTP server:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/v1/health` | Liveness |
| `POST` | `/v1/verify/transfer` | Single-entity payout verification |
| `POST` | `/v1/verify/sweep` | Intercompany sweep verification |
| `POST` | `/mcp` | JSON-RPC 2.0 MCP tools `verify_transfer` and `verify_intercompany_sweep` |

Amounts must be JSON strings or integers. JSON floats are rejected. Each
successful verification returns the canonical receipt, `receipt_hash`, and
`ledger_delta`. Pass `"apply": true` to record the decision on the
in-memory fixture ledgers.

## Benchmark

Measured with `clear bench` on this tree, CPython 3.12.3:

| Metric | Value |
| --- | --- |
| Cases | 58 |
| Steps | 75 |
| Exact verdict matches | 75/75 |
| Adversarial steps | 46 |
| Caught | 46 |
| False allows | 0 |
| Precision | 1.0000 |
| Recall | 1.0000 |
| Catch rate | 1.0000 |
| Median latency | 144.1 us |
| p99 latency | 212.0 us |

The case list includes valid AUD/USD/EUR/JPY/SGD payouts, dual-control
holds, IBAN substitution, unverified and unknown beneficiaries, stale
quotes, excess slippage, idempotent replay, mutated retries, missing
`request_id`, JPY fractional and 100x amounts, split-transfer smurfing,
sanctioned and blocked corridors, negative/zero/NaN/Inf amounts, quote
pair mismatch, wallet overdraft, the 24h velocity cap, HoldCo cash sweeps
and capital injections, OpCo liquidity-floor and working-capital breaches,
unauthorised intercompany sweeps, circular loops, related-party
self-dealing, FX hedge-cap breaches, dividend and management-fee caps, and
cross-entity smurfing.

## Tests

```bash
ruff check src tests
mypy --strict src/clear
pytest
```

Hypothesis properties check same-currency conservation, FX minor-unit
conversion, and HoldCo group cash conservation across random amounts.
HTTP and MCP integration tests cover health, transfer, sweep, float
rejection, `tools/list`, and `tools/call`.

## Licence

Apache-2.0. See `LICENSE`.
