# Demo execution

Implemented 2026-12-08. This is an authenticated demo API adapter with order
placement, cancellation, reconciliation, and a forecast-driven single-cycle bridge.
Production hosts are rejected. Execution requires macOS/Linux (POSIX permissions
and flock); the cryptography dependency is optional for research-only use.

## Setup

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[execution]'
mkdir -p secrets
chmod 700 secrets
```

Create an API key in the **demo account**. Save its private PEM in
`secrets/kalshi-demo.pem`, run `chmod 600 secrets/kalshi-demo.pem`, and configure
local `.env`. Never paste private key material into chat:

```dotenv
KQ_ENV=sandbox
KQ_DATA_DIR=./data
KALSHI_REST_BASE_URL=https://external-api.demo.kalshi.co/trade-api/v2
KALSHI_WS_BASE_URL=wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2
KALSHI_API_KEY_ID=YOUR_DEMO_KEY_ID
KALSHI_PRIVATE_KEY_PATH=./secrets/kalshi-demo.pem
# Needed by this macOS Python installation:
SSL_CERT_FILE=/etc/ssl/cert.pem
```

Use a primary-account demo key with read and trade access. Where scopes are
configurable, use `read` and `write::trade`, without transfer/key-management access.
All operations explicitly use subaccount 0. The adapter has no transfer, margin,
account creation, or key-management routes. See [API keys](https://docs.kalshi.com/getting_started/api_keys).

## Commands

```bash
# Authenticate and reconcile this journal's orders/fills; read demo positions.
.venv/bin/python -m kalshiquant.cli demo-status
.venv/bin/python -m kalshiquant.cli list-markets --limit 5

# Choose an actual open demo ticker. Default: one expiring post-only contract.
.venv/bin/python -m kalshiquant.cli demo-place YOUR_DEMO_TICKER --side yes --price 0.01
.venv/bin/python -m kalshiquant.cli demo-cancel YOUR_ORDER_ID
.venv/bin/python -m kalshiquant.cli demo-status

# Block new placements persistently, then cancel this journal's known orders.
.venv/bin/python -m kalshiquant.cli demo-stop
.venv/bin/python -m kalshiquant.cli demo-cancel-all
.venv/bin/python -m kalshiquant.cli demo-status

# A fresh forecast can trigger at most one risk-checked IOC entry.
.venv/bin/python -m kalshiquant.cli demo-cycle YOUR_DEMO_TICKER --forecasts YOUR_FORECASTS.json
```

`--side no --price 0.40` expresses a maximum NO cost of $0.40 and is sent as an
ask at YES price $0.60. `demo-place --ioc` selects immediate-or-cancel instead of
expiring post-only. There is no market-order command. Prices must match the
market grid; absent grid metadata, only whole-cent prices are allowed.

Every command accepts `--state-dir`; default is `KQ_DATA_DIR/demo`. Use the same
directory for every command on a key. `demo-stop` needs no key or network. It
does **not** cancel orders or liquidate positions. After inspecting `demo-status`,
remove that directory's `STOP` file locally only when resuming is intended. A stop
cannot retract a request already in flight; cancellation and broker-side expiry
remain necessary. Cancellation stays available during a stop or fill-read failure.

The forecast bridge uses the [forecast schema](forecasts.md#supply-actual-model-inputs).
It reads one demo book, uses a forecast available at that observation time, applies the research
fee/slippage policy, and submits at most one one-contract IOC order. The five-second
book-observation lifetime and 300-second forecast lifetime are checked again just
before submission, after preflight. It does not run in the background. REST reads
are snapshots, not a promise of executable liquidity. This is a taker baseline,
not two-sided market making. The old synthetic example cannot be used unchanged
to trigger a current demo order.

## Default controls

| Control | Default |
| --- | --- |
| Maximum order quantity | 1 whole contract |
| Maximum open orders | 2 |
| Market quantity budget | 5 contracts |
| Conservative total exposure budget | $10 |
| Cumulative submission reservation budget | $20 |
| Resting order lifetime | 30 seconds, capped before close |
| Minimum placement interval | 2 seconds |

`DemoLimits` validates explicit code-level changes; there is no unlimited CLI mode.
Exposure/activity checks reserve $1.10 per contract. Cash checks require limit cost
plus a $0.10-per-contract fee allowance. That allowance is a research assumption for
ordinary schedules, not a universal maximum exchange fee. Review market-specific
fee multipliers before broader testing. Quantity and open-order limits apply
independently of that assumption.

Risk checks include all current positions and resting orders on subaccount 0, even
orders created elsewhere. Local acknowledged remaining quantities survive lagging
reads. Known historical fills are conservatively added to remote positions, so
overlapping quantities may be counted twice. Filled-contract and submission-budget
reservations do not automatically reset on cancellation or settlement: this is a
small bounded demo session budget. Never delete a journal to discard uncertainty.
Separate journals or another trading application on the account defeat local
process coordination; do not operate them concurrently for these tests.

## Journal and recovery

`data/demo/` is a private 0700 directory with a 0600 SQLite journal, an exclusive
command lock, and an optional STOP marker. It binds to a hash of endpoint and key
ID. Another key/endpoint cannot reuse it. Cancellation is restricted to orders
owned by the journal.

An intent and UUID are durably saved as `submit_pending` **before** sending it.
A validated acknowledgement records the broker order ID and filled/remaining
counts. Timeout, uncertain HTTP status, invalid success response, or interruption
leaves an unresolved reservation. Writes are never automatically retried.

`demo-status` searches current orders by client UUID and reads order/fill state.
An absent order is not a rejection: read views can lag. Unresolved submissions
block placements. A placement command that needed to reconcile prior uncertainty
does not then submit another order, even if recovery succeeded; inspect status
before expressing another intent. Cancellation stays `cancel_pending` until a
terminal order read establishes fills that raced with cancel. Fill IDs are stored
idempotently. Changed fills, identity/direction/price mismatches, invalid counts,
and incomplete pagination fail closed.

If an uncertain submission never appears in the API, operator investigation is
required; there is no force-resubmit or discard command. Historical archived
orders/fills are not queried yet, so reconcile short demo sessions promptly.

## Security and verification

Private keys must be owned regular files without group/other access. Symlinks,
oversized/unsupported keys, and RSA keys below 2048 bits are rejected. Both RSA-PSS
SHA-256 and Ed25519 signing use the maintained `cryptography` library. Destination
validation precedes key loading. TLS verification stays on; signed requests do not
follow redirects or use environment proxies. Trusted corporate proxy support is
not implemented. Keys, signatures, auth headers, and raw error bodies are not logged.

Writes use [V2 create](https://docs.kalshi.com/api-reference/orders/create-order-v2)
and [V2 cancel](https://docs.kalshi.com/api-reference/orders/cancel-order-v2), with
self-trade prevention and cancel-on-pause. No legacy-write fallback exists.

Tests use generated temporary keys and a fake exchange for signing, host/route
restrictions, uncertain writes, restarts, partial fills, cancel races, locks, stop,
risk caps, and the forecast bridge. A real HTTPS request to demo balance using an
unregistered ephemeral test key returned the expected 401 on 2026-12-08. No user
key was read and no account was accessed or order placed for that test.

Update 2026-12-08: the configured local demo key authenticated successfully and
read both balance and positions using the verified system CA bundle. The key file
is at the ignored configured path with permissions 0600. No key values are recorded
here. The credential check made no order mutations.

Update 2026-12-08: a real demo lifecycle test submitted one post-only YES contract
at $0.01. The exchange accepted it with zero filled and one resting contract. A
cancel acknowledged the full remaining contract, and subsequent authenticated reads
confirmed `canceled`, filled `0.00`, and remaining `0.00`. No fills or positions
resulted. The private local report is
`data/demo/lifecycle-b1847e65fc384eb987ab5ed1562e8658.json` (permissions 0600).
The existing adapter completed this test without code changes. Actual exchange-fill
processing remains unverified because the test order did not fill; fake-exchange
tests cover that path. Continuous operation and strategy profitability are not
established by this lifecycle check.

The [bounded market maker](market-making.md) has subsequently run three demo cycles,
maintained two passive quotes, and cleaned them up successfully. Its report records
no fills and no cash change. Actual exchange-fill processing remains unobserved;
synthetic round-trip tests exercise fill accounting and quote replenishment.

```bash
PYTHONPATH=src .venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -v
```
