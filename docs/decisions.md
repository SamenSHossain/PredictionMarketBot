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
decimal normalization, and replay without credentials. Live connectivity and real
market data quality remain unverified. Revisit this status after an explicit live
read test; never equate unit-test success with a profitable or production-ready bot.
