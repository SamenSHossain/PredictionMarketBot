# Architecture and operation

Last updated: 2026-12-13. Working implementation, not a production trading system.
See [decisions](decisions.md) for the reasons behind these choices.
Repository [working instructions](../AGENTS.md) require these records and the usage
examples to stay aligned with future code changes.
See [project status](status.md) for the current handoff.

## Module boundaries

| Module | Responsibility |
| --- | --- |
| `config.py` | Literal local environment loading and settings validation |
| `logging.py` | JSON process logs with explicit structured context |
| `market_data.py` | Kalshi public GET requests, metadata verification, exact decimal quote normalization, single-snapshot storage |
| `capture.py` | Keyless recording in market rounds, with independent files, timing, deduplication, activity and error budgets |
| `maker_backtest.py` | Offline maker simulation with aggressor direction, queues, latency, fees, cash and inventory; round trips, queue place at fill and the optional exit floor |
| `fill_queue.py` | Strict and price-level queue assumptions with forward-only volume accounting |
| `fees.py` | Timestamped public maker-fee metadata, event overrides and offline availability checks |
| `liquidation.py` | Hypothetical exits through displayed bid depth with explicit taker-fee assumptions |
| `evaluation_windows.py` | Disjoint later-period partitions and consistency summaries without selecting a winner |
| `research_quotes.py` | Research-only cash, fixed-midpoint and best-book controls; adaptive reuses the actual planner |
| `experiments.py` | Validated settings, activity discovery, saved plans, chronological evaluation and JSON/CSV reports |
| `research.py` | Bounded recording, versioned event files, offline replay and observation-quality summaries |
| `models.py` | Bounded forecast loading, exact hashes, point-in-time probabilities and threshold baseline |
| `strategy.py` | Validated research policy, configurable fee estimates, pure YES/NO entry decisions |
| `paper.py` | Offline next-observation entry simulation, cash/size checks, and settlement scenarios |
| `demo_api.py` | Key loading, signing, demo-host/route restrictions, authenticated transport |
| `execution.py` | Persistent journal, locking, risk checks, order placement/cancellation/reconciliation |
| `demo_cycle.py` | At most one freshness-limited forecast-driven demo IOC entry |
| `market_maker.py` | Pure two-sided quotes: external liquidity, smoothed reference, volatility, inventory, fees; the pure exit-floor rule |
| `maker_runner.py` | Finite demo quote sessions, replacement, exclusive writer lease, telemetry, and cleanup |
| `cli.py` | Arguments, settings, command dispatch, JSON output, exit status |
| `apps/research/` | Loopback API and browser dashboard for paired replays and optional read-only Redis job inspection |
| `apps/backend/` | Local Redis jobs, offline comparison worker, report integrity and portable queue checkpoints |

Online path: CLI -> configuration -> public market-data adapter -> normalization -> local storage.
Offline path: CLI -> replay -> recorded raw order books -> normalization -> JSON report.
Replay bypasses environment loading and never constructs a network client.
The maker research path is `collect-live` -> production public GETs -> capture JSONL
-> `backtest-maker` -> existing pure quote planner -> hypothetical fills/report.
`collect-live` reads literal `.env` only for local storage/trust configuration; it
does not construct Settings or a signer, and does not change the demo destination.
`backtest-maker` bypasses `.env`, credentials, account state, and network entirely.
`research-run` saves its plan before discovery and collection, then compares declared
profiles and stresses. `research-compare` reads local captures/settings only. Each
chronological partition starts flat; all input events are validated even outside
the selected period. Source/config/input hashes and separate reports support
reproducibility. See [experiments](experiments.md) and [development](development.md).
Capture hashes are computed from the bytes consumed during validation, rather than
a later second read. Comparisons reject a changed input hash between cases, and
source hashes include the model/fee helpers as well as the orchestration modules.
New experiments archive every package Python source file under `source/kalshiquant/`
and record per-file hashes plus Python/platform information in `source-manifest.json`.
The combined implementation hash covers the canonical file-hash manifest. Configuration
is copied before a run so caller mutations cannot rewrite its saved plan. Archive
contents exclude local environments, credentials and account data.
Experiments may explicitly select recorded fee metadata. Before collection, public
market/event/series reads resolve identities and event overrides into `fee-records.json`.
Offline replay validates the file hash, rejects unknown/flat schedules, future metadata
and stale records, then replaces pricing/accounting fee rates consistently. Default
experiments retain their explicit assumed fees; no online lookup occurs during replay.
Optional `evaluation_windows` splits the later period into up to ten disjoint windows.
Each starts flat and creates quotes from its own observations. Window consistency
counts traded wins/losses separately from no-fill or missing-value windows; it does
not pool datasets or claim statistical independence. JSON/CSV summaries accompany
the complete per-window reports.
Evaluation follows replay -> point-in-time forecasts -> entry rule -> next-observation
fill checks -> cash and settlement-scenario report. It is also entirely offline.

The research dashboard reads a small manifest and projects version 1 paired replay
summaries into a read-only API. Optional settlement scores must match the exact
summary hash, event and case totals. It preserves capture status and refreshes
from disk on each API request. The HTTP listener and its PM2 definition use a
separate process from collection and execution. See [dashboard setup](development.md#paired-replay-dashboard).

The [replay worker](development.md#redis-replay-worker) accepts a saved maker
capture from its local input directory. A Redis transaction creates both the
versioned job status and its stream entry. One worker per artifact directory
uses a stable consumer and reads pending deliveries before new work. Every
attempt gets a separate directory. The worker flushes the attempt files and
publishes and flushes the terminal result before updating Redis status and
acknowledging the delivery. A restart reuses a valid result after an
interruption between publication and acknowledgement. Redis holds job state
and delivery messages. Raw inputs, simulator reports and result records stay
on disk.
The continuous worker retains its local lock while retrying a temporary
Redis connection failure, including during startup. It recreates the queue
and checkpoint schedule on reconnect.

A job can name a validated experiment configuration and recorded fee file
under the runtime input directory. Its identity includes their hashes. The
worker checks the hashes reported by the simulator against the queued inputs
before publishing success. Existing jobs without file names use the original
default configuration. Job inspection reports the worker lock and delivery
counts separately from stored job records.

The optional dashboard Jobs view uses the same queue health and paging logic
as the CLI. Its response limits fields to status, timing and report paths.
The viewer requires an existing namespace and never binds one. Redis
unavailability affects the Jobs route independently of the replay artifacts.

Completed jobs write a versioned report manifest before publishing the
terminal result. The manifest records SHA-256 hashes of the report files.
The result stores the manifest hash both on disk and in Redis. Offline
verification uses the disk result and can check a separately saved hash.
Older jobs without a manifest remain identifiable as legacy.

A [queue checkpoint](development.md#back-up-and-restore-a-queue) acquires the
worker lock and snapshots Redis job records and stream entries in one read
transaction. It copies referenced inputs and known jobs' run directories,
then publishes a local manifest with per-file hashes. Restore verifies the
copied bytes before publishing a fresh artifact directory and creating a new
namespace. Outstanding deliveries re-enter the stream in order. Previously
published result markers remain available for acknowledgement recovery.
The manifest includes attempt directories so empty failed attempts survive
restore. Earlier manifests remain readable.
Checkpoint creation and restore flush copied files and directory entries,
including any newly created destination ancestors, before reporting a
successful publication. Restore publishes Redis state after the copied
artifact directory has been flushed. Redis rejects publication if another
process initializes the destination namespace during the copy.
Operators can require an implementation and default-configuration match for
unfinished work before restore publishes the queue. Already-published jobs
can be acknowledged independently of the current implementation.

An opt-in schedule creates checkpoints between jobs under the worker's
existing lock. It persists the latest attempt and the last successful
checkpoint in an atomic status file per namespace. A failed checkpoint
does not stop job processing. The Jobs page reads a summary of the
status without exposing the archive directory. The checkpoint status stays
visible in the Jobs view when Redis is unavailable.
The schedule reuses an unchanged checkpoint only after comparing the current
snapshot and verifying the archived bytes. It records verification time
separately from the time of the last full copy. An optional free-space
reserve applies to writes for new scheduled copies.

The [archive inventory](development.md#inspect-the-archive-and-plan-retention)
reads saved checkpoint metadata without Redis. Its optional retention plan
compares verified checkpoints within each namespace and requires a newer
retained copy of every listed path, file hash and job submission in a
candidate. The plan protects backups that contain unlisted files or have
no single newer copy. Inventory and planning leave the archive untouched.

Authenticated orders, balance reads, and private-key signing are implemented for
demo only. Transfers and authenticated production access are not implemented.
Strategies consume normalized
observations; exchange connectivity and order placement should remain separate.
The current research module uses the Kalshi snapshot format directly. A second
venue should motivate an explicit shared observation schema, rather than pretending
the current binary-contract schema already works for stocks or all other venues.

Demo path: CLI -> demo destination/credential checks -> private signer -> serialized
risk preflight and persistent intent -> signed V2 order -> acknowledgement -> later
order/fill reconciliation. The forecast bridge adds a fresh demo snapshot and model
before that same guarded path. See [demo-execution.md](demo-execution.md).

Market-making path: reconcile -> subtract own resting size -> reference/volatility
estimate -> inventory-adjusted quote plan -> retain or cancel/reconcile old quotes
-> sequential guarded post-only placement -> final owned-order cleanup and account
reconciliation. See [market-making.md](market-making.md) for the equations and worked
examples. The runner reuses the existing execution journal and risk controls.
It holds the writer lock across the whole bounded session; same-thread nested
executor calls reuse its connection. A terminal order with a complete fill ledger
is not repeatedly fetched from the exchange, avoiding redundant history requests.

## Commands

Run from the repository root with Python 3.11+:

```bash
PYTHONPATH=src python3 -m kalshiquant.cli check-config
PYTHONPATH=src python3 -m kalshiquant.cli list-markets --limit 5
PYTHONPATH=src python3 -m kalshiquant.cli snapshot REPLACE_WITH_TICKER
PYTHONPATH=src python3 -m kalshiquant.cli record REPLACE_WITH_TICKER --samples 10 --interval 5
PYTHONPATH=src python3 -m kalshiquant.cli replay data/recordings/REPLACE_WITH_RUN_ID.jsonl
PYTHONPATH=src python3 -m kalshiquant.cli evaluate examples/threshold-recording.jsonl --forecasts examples/threshold-forecasts.json
```

The first four commands use `.env` from the current working directory; existing
environment variables win. Defaults select demo. See the [development guide](development.md#public-market-listings)
for explicit real-market public-data endpoint overrides. Research commands do not
use API keys. Authenticated demo commands require separate demo credentials.
See [threshold paper entry](forecasts.md#threshold-paper-entry) for the forecast
schema, fee assumptions, simulation rules and a synthetic example.

Recorder limits: 1–10,000 attempts; a finite pause of 1–3,600 seconds between
attempts. Default: 10 attempts and a 5-second pause. The pause starts after each
attempt; request duration adds to elapsed time. Each sample performs up to two GET
requests: metadata, then order book. There are no hidden retries. Failed attempts
consume the configured sample count and produce error events. Ctrl-C returns a
summary and exit 130. A completed run with any failed samples returns exit 1;
an error-free run returns 0. Replay returns 0 when the file is readable and valid,
including a valid partial run: inspect its `complete` and `failed` fields.

## Storage contract

- `data/nba-<first>-<last>/`: standalone NBA research export with four Parquet
  tables keyed by NBA Stats game IDs and a coverage and provenance manifest.
  Filtered exports add `-regular-season` or `-playoffs` to the directory name.
  Its optional DuckDB dependency belongs to the [NBA exporter](nba-data.md).
- `data/snapshots/<uuid>.json`: one metadata response, raw book, and normalized quotes.
- `data/recordings/<uuid>.jsonl`: one JSON event per line, flushed after each event.
- `data/production/capture-<uuid>.jsonl`: private, flushed production public books/trades;
  separate version-1 `capture_start`, `market_frame`/`frame_error`, `capture_end` envelopes.
- All live below `KQ_DATA_DIR`; the default `data/` directory is ignored by Git.
- UUID filenames keep user-supplied tickers out of filesystem paths.
- Prices and quantities are decimal strings; timings and sampling intervals are floats.
- Flushing protects completed lines from a normal process interruption, but is not
  an `fsync` durability guarantee against power loss or storage failure.

Recording events all carry `schema_version: 1`, `type`, and a UTC `recorded_at`:

| Type | Additional fields |
| --- | --- |
| `run_start` | ticker, requested sample count, interval, REST endpoint |
| `snapshot` | consecutive attempt sequence, attempt start time, monotonic duration, full snapshot |
| `sample_error` | consecutive attempt sequence, attempt start time, duration, error description |
| `run_end` | successful/failed counts and whether Ctrl-C interrupted the run |

The snapshot includes its own schema version, source, ticker, endpoint, local
`observed_at`, market metadata, raw order-book response, and normalized quotes.
New snapshots also include additive `request_started_at` and `book_requested_at`
local UTC fields. Existing recordings remain readable. The live capture uses the
book request time as the trade-window end, leaving events during the HTTP read
for the following window; quotes activate only after response observation plus
simulated latency. This reduces overlap ambiguity without claiming atomic exchange data.
`observed_at` is after HTTP reads, not an exchange event timestamp. Metadata and
book reads are separate; the record is not an atomic exchange state.

Replay validates schema, sequence, ticker identity, timezone-aware observation
times, and footer counts. It recomputes quotes from raw books and flags differences
from stored normalized values. It reports missing quote sides, crossed books,
largest successful-observation gap, and mean observed spread. Empty sides stay null.
A missing footer produces `complete: false`; malformed/truncated JSON is rejected
with a line number. Recorder and replay share a 12 MB per-event limit; oversized
observations are recorded as failed attempts. Unsupported schemas fail explicitly.

## Interpretation limits

Production capture requires 1–10,000 attempts and 1–60 second pauses. It stops after
three consecutive errors per market, preserves failures, and writes a footer on Ctrl-C.
One coordinator polls up to four markets each round, then pauses. Every market owns
its file, watermark and duplicate ledger. Requests are sequential; they are not
simultaneous snapshots and a slow request delays the next market. Failed markets
stop independently; quiet markets remain in the data. New headers add a collection
ID, market count and sampling mode without changing the version-1 envelope. Footers
add accepted-trade counts, first/last trade times and the longest observed trade gap.
These gaps describe observed prints, not proof that the venue published every trade.
`collection.json` preserves group results. Reports list captures with too few frames
in `excluded-captures.json` and still compare valid inputs; all-excluded inputs fail
explicitly without a success summary. Trades
are fetched through complete bounded pagination (at most ten 1,000-row pages per
window), with two seconds of overlap, ID deduplication, direction validation, and
explicit exclusions for late prints. Startup overlap is ignored rather than called
late. `trade_coverage_complete` means pagination completed, not that the exchange
published every trade before the request. Missing footers are rejected for maker
simulation; valid interrupted runs remain usable with `capture_complete: false`.

Maker simulation uses displayed better/equal size ahead of each quote, no cancellation
credit, activation latency, quote expiry, correct trade aggressor/price, fractional
fills, and fully funded YES/NO holdings. Partial fills charge rounded fees separately.
Data gaps cancel simulated quotes and skip fills through recovery. Reports include
input SHA-256, both policies, fill exclusion counts, midpoint valuation, settlement
scenarios and delayed markouts. No-fill runs explicitly identify insufficient evidence.
Reports now identify simulation version `maker_rest_trade_queue_v2`. The default
strict queue retains its original fill rule; the optional price-level model also
consumes known better-price queue at the exact observed trade price, without filling
our order until its own limit is reached. Neither model credits cancellations.
Every fill records the contracts the book displayed at or better than its order's
price when the order was placed (`displayed_ahead_at_placement`; the modelled queue,
`queue_ahead_at_placement`, multiplies it by `queue_multiplier` and rounds it up,
level by level under the price-level model) and how long the order rested after it
became live; `queue_at_fill` summarises the displayed size for opening and closing
fills. Each fill closes open buys of the other outcome, and `round_trips` reports the
closed trips with their profit after both fees, completion and the buys still open.
The optional exit floor (`exit_floor`, `exit_release`; off by default, ADR-035) prices
the exit of an open buy at b + θ or beyond, rounded down to the cent, while fair value
is no more than the release distance below b, a test repeated every round: the exit
leg closes only the buys its price clears and no more than they hold. Any other fill
closes the oldest buys first, and a close by an order the floor never priced is
reported as `unchecked` and can lock less. With the floor off every earlier figure is
unchanged. Only the offline maker applies it: the demo runner does not pair its fills
into open buys and refuses a floor.
Ten-second markouts require a valid read within five further seconds and no intervening
recorded gap. Missed, gap-affected and still-pending checks stay null and are counted
separately, preventing stale observations from looking like timely measurements.
See [maker fill assumptions](experiments.md#how-the-maker-simulator-fills-orders)
for defaults and known biases.

REST polling misses changes between samples. Recorded quotes do not establish
queue priority, executable volume, fills, trade direction, or realized returns.
Negative spreads are flagged observations, not claims of arbitrage profits.
Repeated quotes may reflect an unchanged market; they do not prove stale data.
No fee, settlement, or P&L assumptions are silently added by replay.
Evaluation opts into additional replay context: displayed ask sizes and market
status, close time, and notional. These are derived from existing raw snapshots;
the persisted recording format remains version 1. Reports use a separate version-1
schema and identify input files by SHA-256. Only standard $1 notional contracts with
active status and a known future close time are eligible for simulated entries.

Tests use synthetic data and mocked HTTP responses. A public production listing was
also verified on 2026-12-08 with TLS verification enabled using the existing macOS
CA bundle (`SSL_CERT_FILE=/etc/ssl/cert.pem`). This confirms that endpoint and response
schema, not ongoing feed reliability. If Python cannot locate trust roots, configure
`SSL_CERT_FILE` in the environment or `.env` with a trusted CA bundle. Do not disable
certificate verification. Run all current checks with:

```bash
PYTHONPATH=src python3 -W error::ResourceWarning -m unittest discover -s tests -v
git diff --check
```

A subsequent bounded live check saved three observations of a two-sided book at
`data/recordings/997823e3bfef401490960daa9a6f4e9d.jsonl`, with no failed samples
or replay warnings and the metadata required for simulation present. An earlier
three-sample weather-market capture correctly reported missing quote sides. These
checks verify actual adapter/recorder/replay integration, not forecast accuracy or
execution quality. Live data files remain local and ignored by Git.

The configured demo key also passed authenticated read-only balance and position
requests on 2026-12-08. This confirms valid-key signing and account read access.
A subsequent authorized lifecycle check placed one post-only demo YES contract at
$0.01, observed it resting, canceled it, and reconciled the terminal canceled state
with zero filled and zero remaining. No positions resulted. Actual exchange fills
and continuous-operation reliability remain unverified. No credential values are
stored in these docs; the private report is referenced in [demo-execution.md](demo-execution.md).

## External strategy studies

`studies/lbtrading/` holds research that is deliberately not part of the package
(ADR-033). Nothing under `src/kalshiquant` imports it, it is not installed, and it
cannot place orders. Each file runs on the standard library alone. The capture and
comparison scripts of experiment 5 (ADR-035), the reference-forecast bridge,
evaluator, volatility study and paired game scripts also import the local package
for research formats.

| File | Purpose |
| --- | --- |
| `window_binary.py` | Fair YES for "price at the end of a window is at least the price at its start", with point or averaged fixings |
| `window_volatility.py` | Estimates fractional volatility from seven UTC days of public BTC settlement averages. Stores raw markets, request, estimate or failure, verifies offline and prepares later reference files (ADR-041) |
| `window_basis.py` | Pairs verified BTC windows by time for a settlement disagreement study only. Checks rule hashes, retains exclusions, isolates earlier wording (ADR-042) |
| `window_forecasts.py` | Converts index observations available at each recorded decision into forecast files for the offline maker, requiring exact due fixings and fresh reference prices |
| `window_evaluate.py` | Scores one forecast per labelled market at a fixed horizon, compares paired makers with matching lifetimes, retains failed windows, and archives study/package source |
| `market_match.py`, `match_reference.json` | Exact Kalshi/Polymarket game-winner matching that rejects ambiguous aliases, repeated market IDs, shared outcome tokens and failed structural or rule checks |
| `event_capture.py` | Validates one game against the matcher reference and records public event metadata, fee records and both books in one round-robin collection |
| `event_replay.py` | Replays the common time intervals with separate queues and joint funding and exposure limits. Saves seven policies under four stresses with source, orders, fills, markouts and both winner scenarios |
| `event_score.py` | Reconciles frozen ledgers against a separate finalized event response and calculates net return and break-even credit per filled contract |
| `complement_quotes.py` | Event-level YES offers compared with per-market quotes under YES-biased taker flow (synthetic arrivals) |
| `quote_routes.py` | Synthetic comparison of shared inventory, keeping bids and taker rerouting with a common edge floor and flat cost stresses (ADR-044) |
| `taker_flow.py` | Time-stratified sample of Kalshi's public tape: taker direction by book structure, pair margins, result to settlement |
| `window_tape.py` | On the same sample, how often averaged and point-fixed 15-minute contracts are still undecided late in the window, against the window model |
| `round_trips.py` | Micro round trips, a resting exit a set distance from each maker fill (ADR-034): fee and completion arithmetic, the exit as a rule, a replay on complete public tapes of 15-minute markets under queue assumptions with an optional maker fee, how far past each exit the market first traded, and a sample of resting size at the best prices |
| `all_markets.py` | The same replay, with each market's maker fee, on a frozen sample of every other Kalshi series that settled markets in a week (ADR-036, rule in `all_markets_rule.json`): lists the period's settled markets in chunks that can be retried, draws markets by volume from strata of series and category pools with anchored close hours as clusters, saves their complete tapes, the fee history and drawn events' fee overrides, reads book sessions that freeze each series' place in the queue, checks the reading on results with no edge, and reads each stratum's confirmatory cell on joint draws of anchored hours |
| `stats_gauge.py` | Recomputes daily metrics and separates lifetime rebates, bonuses and incentives per reported contract. Repeat `--venue` to select venues (ADR-040) |
| `window_capture.py` | Records consecutive windows of the 15-minute crypto series with the package's `collect_markets`, paced by the venue's rate headers, and reads each market's result (ADR-035) |
| `exit_compare.py` | Runs `backtest_maker` on those captures with and without the exit floor under both queue models, sets the results against settlement, and saves the same markets' complete tapes for `round_trips.py report` (ADR-035) |

The [paired game workflow](event-replay.md) uses the existing capture schema.
Its study-specific JSON files are local to a recording or replay directory.
Each book keeps its own trade window. Both must be usable to quote. An
incomplete collection requires explicit diagnostic mode and retains a failing
exit status through scoring. The outcome file is read only after simulation
by a separate command. See ADR-046 through ADR-048.

```bash
python3 studies/lbtrading/stats_gauge.py data/lbtrading/stats --fetch --monthly
python3 studies/lbtrading/quote_routes.py > data/quote-routes.json
PYTHONPATH=src python3 studies/lbtrading/window_volatility.py verify data/btc-volatility-20261212-observed
python3 studies/lbtrading/taker_flow.py fetch data/lbtrading/tape --hours 168
python3 studies/lbtrading/taker_flow.py report data/lbtrading/tape
python3 studies/lbtrading/window_tape.py fetch data/lbtrading/tape
python3 studies/lbtrading/window_tape.py report data/lbtrading/tape --resamples 2000
python3 studies/lbtrading/round_trips.py terms
python3 studies/lbtrading/round_trips.py fetch data/lbtrading/trips --plan KXBTC15M=10,KXETH15M=24,KXSOL15M=24
python3 studies/lbtrading/round_trips.py fetch data/lbtrading/trips_other --plan KXGOLD15M=12,KXEURUSD15M=20 --listed
python3 studies/lbtrading/round_trips.py report data/lbtrading/trips
python3 studies/lbtrading/round_trips.py depth data/lbtrading/trips --series KXBTC15M,KXETH15M,KXSOL15M
PYTHONPATH=src python3 studies/lbtrading/window_capture.py record data/exp5/rec --windows 7
PYTHONPATH=src python3 studies/lbtrading/window_capture.py outcomes data/exp5/rec
PYTHONPATH=src python3 studies/lbtrading/exit_compare.py compare data/exp5/rec data/exp5/compare
PYTHONPATH=src python3 studies/lbtrading/exit_compare.py tapes data/exp5/rec data/exp5/tapes
python3 studies/lbtrading/round_trips.py report data/exp5/tapes > data/exp5/blind_lot100.json
python3 studies/lbtrading/round_trips.py report data/exp5/tapes --lot 1 > data/exp5/blind_lot1.json
python3 studies/lbtrading/all_markets.py scan data/exp6/universe --first 1796323973 --last 1796928772
python3 studies/lbtrading/all_markets.py draw data/exp6/universe data/exp6/sample
python3 studies/lbtrading/all_markets.py fetch data/exp6/sample
python3 studies/lbtrading/all_markets.py books data/exp6/sample
python3 studies/lbtrading/all_markets.py places data/exp6/sample
python3 studies/lbtrading/all_markets.py null-check data/exp6/sample
python3 studies/lbtrading/all_markets.py report data/exp6/sample --workers 4 > data/exp6/report.json
python3 studies/lbtrading/all_markets.py scan data/exp6/confirm_universe --first 1795719173 --last 1796323972
python3 studies/lbtrading/all_markets.py draw data/exp6/confirm_universe data/exp6/confirm --only <leads>
python3 studies/lbtrading/all_markets.py confirm data/exp6/report.json data/exp6/confirm_report.json
```

The scripts use keyless GETs only and write under the Git-ignored `data/` folder.
See [window forecasts](forecasts.md#reference-index-window-forecasts) for volatility
collection, explicit gap handling, forecast generation and archived evaluation. The evaluator checks
the model backtest's forecast hash against the generated scoring input.
The [settlement comparison](results/cross-venue-windows.md) uses the verified Kalshi
week plus a separate plan, raw Gamma responses and receipts. The optional
[PM2 job](development.md#offline-btc-report-under-pm2) runs the offline report in a single Python process.
PM2 also supervises the separate dashboard and local Redis replay worker.
Live feed distribution and EC2 deployment are deferred (ADR-043, ADR-049,
ADR-050, ADR-051).
`window_capture.py record` writes ordinary captures under `<folder>/production`, one
per market and window, and one line per window to `windows.jsonl`. `--windows` counts
every window the run attempts: a window in which no series has a market to record gets
a line marked `skipped`, as does a window that went by while the previous window's
lookups or rounds ran, so a run ends at a time fixed by its start. Rounds are
scheduled a period apart from a window's first, the last starting no later than 20
seconds before the close, and a stop forced by slow rounds is an interrupted capture
marked as planned. The period, five seconds unless set, stretches for the next window
to 1.1 times the time a round took when that is longer, and is held to 24 seconds,
inside the 30-second gap past which `backtest_maker` counts a data gap. A run started
less than a minute before a close waits for the next window; `--min-left`, which sets
that minute, stays under 870 seconds, so that a lookup made just after a close can
find the new window's markets. Ctrl-C or SIGTERM ends the run with status 130; inside
a window, the open captures' footers and the window's line are written first, and a
round the stop cut short is not counted as done. Its client waits when the budget the
rate headers report is short and asks again after a refusal; a snapshot is asked again
whole so that its timestamps keep their meaning.
`exit_compare.py compare` runs every case and queue condition on one finished capture
per market, the one with the most frames if it spans at least 300 seconds, with
simulation limits that cannot bind, and writes `summary.json`, `rows.csv` and
`fills.csv`; it refuses an existing output folder and creates it only once every run
is done. `tapes` saves every print of each settled market that `compare` keeps, in
the files `round_trips.py report` reads, and lists in `fetch_meta.json` what it left
out.
`window_tape.py` reads the `trades.csv` that `taker_flow.py fetch` wrote.
`round_trips.py fetch` saves every print of each sampled settled market
(`trades.csv`, `windows.csv`, `fetch_meta.json`). It skips a market whose answers
`report` could not read, and replaces an earlier download only once the run is
complete and has saved at least one market. With `--listed` it lists each series'
settled markets of the period once and draws only windows in which the series had a
market, for the series that trade on weekdays; `fetch_meta.json` then also records
how many markets each series listed. `depth` adds `depth.csv`, which `report`
summarises by price band. `report --marks sides` values open contracts between the
last taker buy and the last taker sale instead of at the last print. The exit rule in
that file is a study function and is not wired into the maker.
`all_markets.py scan` writes the venue's list of series to `series.json` and each
chunk of close times to `chunks/<first>-<last>.jsonl` (one settled market per line,
with the fields `draw` reads) once all its pages are read; a chunk that keeps failing
is named in `scan_meta.json` and in the run's line of `scan_log.jsonl`, and the next
run lists only the chunks that are missing. `draw` refuses an incomplete scan and
writes `sample.json`: the SHA-256 of the rule file and of the listing, the draw's
settings, how many listed markets were left out and why, each stratum (kind, member
series, volume, anchored hours, expected distinct hours, the systematic start and step,
and the tickers of its hits), each kept series' stratum and fee type, and each drawn
market in fetch order with its anchored hour, hits and weight. `fetch` adds
`tapes/<ticker>.csv` (every print but block trades, oldest first, in the columns
`round_trips.py` saves), `fee_changes.jsonl` (the venue's fee history at the start and
end of each run), `events.json` (each audited event's fee override, or why it could not
be read), `fetch_log.jsonl` (one line per attempt: saved, failed with its reason, or
over the page cap with the listed volume) and `fetch_meta.json` (the run's counts, with
the markets left and those still to try). It skips what is saved or settled (a tape over
the page cap, or a market that failed in two runs), so a run that stops can be started
again; a line cut off by a stopped run is skipped and the next run starts on a new line.
`books` appends one session's rows to `depth.csv` (the columns of `round_trips.py depth`
and the session's start) and the session's choices, counts (with each chosen market's
status) and failures to `books_meta.json`. `places` writes `places.json`: each series'
place, the place one step back and the books behind it, from every row of the sessions
that `books_meta.json` records as finished, with the sessions that count deciding only
whether a series has books from two of them; it also records the sample's SHA-256, the
sessions read, finished and counted, and the rows that could not be read. Its SHA-256 is
committed before `report` runs. `null-check` writes `null_check.json`: for each shape,
how often the reading finds a lead or a count above its null, and the leads and smallest
p-value of each run. `report` needs `places.json` and a saved fee history. It replays
every tape on disk, counts a market lost when its tape is over the cap, it failed in two
runs or its fee is refused, and not finished while `fetch` would still try it, and
refuses frozen places it did not replay. With another sample's `places.json` (the
confirmation week) a series that file does not place is placed last and counted. It
prints the reading, the pooled row, the exploratory sensitivities (the block ones re-read
only the primary read set), the exploratory rows, the maker account, and whether it ran
at the frozen settings. `confirm` reads the period's leads in the confirmation week's
report: drawn as the same kind of stratum, read with a lower quantile above zero, at the
same `places.json`, and Holm over all of the period's leads at 0.025, a lead not read
there entering with p = 1.
Results, verification status and limits are in
[the 2026-12-10 research note](results/research-2026-12-10.md).

## Next implementation boundaries

1. Collect longer independent periods and evaluate maker fill rate and adverse movement.
2. Supply independent point-in-time forecasts for one market family, with resolution labels;
   evaluate calibration and fee-adjusted results on a separate time period.
3. Add capital-efficient netting/exits only with explicit accounting assumptions; the
   current maker simulator retains fully funded YES and NO positions up to a gross cap.
4. Use a streaming adapter if the hypothesis requires event-level order-book data.

The user owns local legal and religious review. Those decisions should be recorded
when supplied, without being inferred from successful tests or apparent returns.
