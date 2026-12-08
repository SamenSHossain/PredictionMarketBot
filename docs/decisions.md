# Architecture decisions

Append an entry when a material choice changes. Record its reason, cost, and
the condition for revisiting it. Update [architecture](architecture.md) and the
[README](../README.md) when actual behavior changes. Do not store credentials here.

## ADR-001 — Local Python and the standard library

Accepted 2026-12-08. Keep the first research loop local with no runtime dependencies,
cloud service, database, or paid data subscription. This fits the team's exploratory
budget and makes setup and testing reproducible. It costs concurrency, storage-query
convenience, and mature retry/connection management. Revisit when measured workload
or a specific strategy requires more than local files and bounded HTTP reads.

## ADR-002 — Exact decimal prices at the adapter boundary

Accepted 2026-12-08. Parse prices and sizes with `Decimal` and serialize them as
strings. Derive YES ask as one minus the best NO bid for the current standard binary
Kalshi format. Never replace an absent quote with zero. This prevents binary-float
rounding from creating false spreads. Consumers must parse decimal strings explicitly.
Revisit normalization for a new venue or contract with a different payout structure.

## ADR-003 — Raw observations and versioned JSONL events

Accepted 2026-12-08. Preserve metadata and raw books alongside derived quotes. Each
bounded recording has start, sample/error, and end events, with schema version 1.
Flush each event; do not silently omit failed attempts. Raw data allows corrected
normalization to be replayed. The costs are redundant metadata, disk usage, and the
lack of database indexes. Revisit compression/partitioning after measuring actual
data size. Existing recordings must not be silently reinterpreted after schema changes.

## ADR-004 — Explicit collection limits and no hidden retries

Accepted 2026-12-08. One ticker per run, a maximum attempt count, a minimum pause
between attempts, and explicit error events. This makes workload visible and prevents
an accidentally unlimited collector. A request failure uses up an attempt. Sampling
drifts with request latency and is unsuitable for live market making. Revisit with
streaming data and exchange-specific rate-limit handling when the strategy needs it.

## ADR-005 — Offline replay reports observations, not profit

Accepted 2026-12-08. Replay never reads `.env` or accesses the network, and recomputes
quotes from raw data. It validates identity, ordering, and completion and flags book
quality issues. No assumed fills or P&L. Quotes alone do not prove that a resting
order would have executed. Revisit when an explicit, documented execution simulation
can incorporate queue/fill assumptions, fees, inventory, and settlement.

## ADR-006 — Keep venue, research, strategy, and execution separate

Accepted 2026-12-08. Connectivity stays in `market_data.py`; recording/replay stays
in `research.py`; the CLI orchestrates. Strategy and execution are future modules.
The current record schema remains Kalshi-specific. Avoid a speculative universal
trading abstraction until a second venue supplies concrete requirements. A change
to screened equities or forecasting software will require adapter/schema work, but
can preserve the collection, validation, and offline evaluation approach.

## ADR-007 — Compliance decisions belong to the user

Accepted 2026-12-08. The user will handle local legal and religious review and has
authorized continued research development. Do not label this system Shariah compliant,
or treat no-interest funding, arbitrage, or a change of event topic as approval of
the underlying contracts. Record the user's eventual scope decision when supplied.
This is project context, not an additional software permission gate.

## ADR-008 — Verify offline behavior before relying on exchange access

Accepted 2026-12-08. Tests currently use synthetic observations and mocked HTTP
responses. They cover failure preservation, interrupts, partial/corrupt recordings,
decimal normalization, and replay without credentials. A public production listing
passed a live TLS-verified read test on 2026-12-08 using the existing system CA
bundle. This updates connectivity status only; real data quality remains unverified.
Never equate a read or unit-test success with a profitable or production-ready bot.

Update 2026-12-08: a bounded live two-sided-book recording also completed three
samples and replayed without warnings, with the required simulation metadata.
Another capture exposed one-sided books, which remained missing values rather than
invented quotes. Longer-duration data quality and real execution remain unmeasured.

## ADR-009 — Use configured trust roots for Python TLS

Accepted 2026-12-08. The installed Python could not locate default CA certificates,
while the existing system bundle verified the public endpoint successfully. Use the
standard `SSL_CERT_FILE` setting, supported by `.env`, rather than adding a platform
path to application code or disabling TLS verification. Certificate errors now name
the corrective setting. Revisit packaging if this becomes a common setup problem.

## ADR-010 — Explicit point-in-time forecasts and conservative fee assumptions

Accepted 2026-12-08. Forecasts have an explicit ticker, source, and timezone-aware
availability time. Select only the newest forecast available at an observation,
and reject stale inputs. Support externally estimated YES probabilities and a
continuous normal-threshold baseline with explicit mean, outcome standard deviation,
threshold, and direction. Do not infer contract semantics from its title.

The pure strategy compares buying YES and NO against a configurable minimum edge,
including slippage and an aggregate fee estimate. Research defaults use the general
0.07 taker rate, multiplier 1, and conservative cent rounding of total cost. The
[current published schedule](https://kalshi.com/docs/kalshi-fee-schedule.pdf) has
series-specific exceptions and centicent rounding text alongside cent-rounded tables;
these defaults are explicit research assumptions, not an exact billing implementation.
Normal probabilities use standard-library erfc; money and fees use Decimal.
Revisit the model for discrete/rounded settlement, and rates/rounding for each series.

## ADR-011 — One-entry next-observation simulation before maker fills

Accepted 2026-12-08. Add a cash-limited taker-entry baseline with at most one fill,
held to settlement. Signals cannot fill on the observation that generated them.
Use the immediately following attempt, a bounded gap, a limit price, forecast-age
checks, displayed whole-contract capacity, fees, and the minimum edge. Recheck
unit economics after sizing. Skip inactive/closed markets and unsupported notional.

The cost is deliberately limited strategy coverage: no maker queue, repeated entries,
exits, or actual settlement labels. Reports show expected value and both possible
settlement cases, with no claim of realized profit. This makes accounting assumptions
inspectable before introducing a more ambitious market-making simulator. Store input
hashes and full policy in each report. Revisit after independent timestamped forecasts
and resolution data are available. Existing replay behavior remains observation-only.
