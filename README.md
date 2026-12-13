# PredictionMarketBot

Local-first research and sandbox trading system for prediction markets.

The working name is **KalshiQuant**. The early goal is not to trade real money or
quote every market. The early goal is to build a clean loop:

```text
market data -> normalized orderbook -> fair value -> trade/no-trade decision -> logs/tests
```

## Current Phase

Teammates can start without an account or shared credentials:

```bash
make setup
make check
make example
make research SAMPLES=120 MARKETS=2
```

The example is synthetic. The short research run discovers active real markets,
records public books/trades and compares five strategies under three stress settings.
`make research` requests a longer run of 1,800 samples per market, at least one hour
plus network time. Every round visits each market before pausing. Both modes use
public reads and need no production key or money.
Settings are saved before collection. Reports separate earlier/later periods and
show fills, fees, drawdown, inventory and adverse markouts.
See [developer setup](docs/development.md) and [experiments](docs/experiments.md).

Research now includes alternate queue assumptions, controlled position reduction,
loss stops, partial exits, recorded market fees, separate evaluation windows, and
depth-limited exit values. Runs save their source code and settings for replay.
The extended public-data test recorded 1,200 observations and 5,602 trades; results
remain mixed after estimated exits. See the [research findings](docs/research-2026-12-09.md#extended-simulator-and-algorithm-tests).

The [paired game study](docs/event-replay.md) tests seven ways to quote
complementary outcomes with a shared exposure limit. On two recordings of
one NHL game, every simulated policy lost money after fees at settlement.
One recording stopped early. The demo maker is unchanged.

Run `make dashboard` to inspect saved paired replays in a browser. The
console shows capture quality, exposure, simulated P&L and break-even credit
under each stress. It uses an explicit local run list and can run under PM2.
See [dashboard setup](docs/research-runtime.md#paired-replay-dashboard).

```bash
make research CONFIG=experiments/recorded-fees.json SAMPLES=120 MARKETS=2
.venv/bin/python -m kalshiquant.cli backtest-maker examples/maker-capture.jsonl \
  --forecasts examples/maker-forecasts.json
```

The local foundation, **read-only market data**, **recording/replay**, and an
**offline forecast-to-paper-entry loop**, and **authenticated demo execution**
are implemented.

The first **two-sided demo market maker** is also implemented: inventory-aware quotes,
fee/movement-aware spreads, a bounded runner, quote replacement, and automatic cleanup.
Learn the algorithm and run the example in [market-making.md](docs/market-making.md).

**Real-data paper testing is now available without another key or deposit.**
`collect-live` reads public production books and trades; `backtest-maker` runs the
same quoting algorithm offline with queue, latency, fees, and cash assumptions.
Demo remains the place to test actual order placement.

The [window forecast study](docs/window-forecasts.md) can estimate Bitcoin
volatility from public settlements, then compare forecasts with book prices on
later recordings. The [rebate comparison](docs/research-2026-12-12.md#do-lb-tradings-reported-rebates-cover-its-trading-losses)
separates LB Trading's reported Polymarket and Polymarket US income.
The [BTC settlement comparison](docs/cross-venue-windows.md) found four
opposite outcomes across 664 paired windows. See [research runtime and venues](docs/research-runtime.md)
for optional local PM2 replay and the team's venue list.

```bash
.venv/bin/python -m kalshiquant.cli collect-live YOUR_ACTIVE_REAL_MARKET_TICKER --samples 300 --interval 2
.venv/bin/python -m kalshiquant.cli backtest-maker data/production/capture-YOUR_RUN_ID.jsonl
.venv/bin/python -m kalshiquant.cli backtest-maker examples/maker-capture.jsonl
```

The last command uses deliberately synthetic fills to explain the accounting.
See [real-data paper testing](docs/maker-research.md) for the workflow, assumptions,
actual verification results, and interpretation. The first live active-market replay
captured 256 trades and simulated no fills; profitability remains unmeasured.

```bash
.venv/bin/python -m kalshiquant.cli quote-plan examples/market-making-snapshot.json
.venv/bin/python -m kalshiquant.cli demo-make YOUR_DEMO_TICKER --cycles 3 --interval 5
```

Phase 0 deliberately avoids AWS, Redis, Docker, and live execution. Those pieces matter later,
but they add cost and complexity before we have proven the research loop.

Phase 0 gives us:

- a modular Python package under `src/kalshiquant`
- local configuration validation
- structured JSON logging
- Git hygiene for secrets, logs, and data
- basic tests
- docs for the next steps

The research CLI can also list one page of open markets and save a market's
metadata, raw order book, and normalized YES quotes to local JSON.

## Research Scope

The team is researching feasibility while seeking scholarly advice. This repository
does not yet establish a profitable strategy or religious permissibility. There is
no production order placement, deposit requirement, or paid infrastructure.
Demo order placement and account reads are available with local demo credentials.

Darul Iftaa Chicago's [prediction-market arbitrage ruling](https://daruliftaa.us/fatwa/1546/)
considers the contracts impermissible even when positions offset the financial risk.
The user is handling legal and religious review locally while research development
continues. Research tools can be adapted if the direction changes.

Architecture and behavior are documented in [architecture.md](docs/architecture.md).
Material choices and tradeoffs are tracked in [decisions.md](docs/decisions.md).

## Demo Orders

Install execution support in the local virtual environment:

```bash
.venv/bin/python -m pip install -e '.[execution]'
```

Configure a demo API key ID and private-key path in `.env`, with the PEM kept in
ignored `secrets/` and file permissions 0600. Then:

```bash
.venv/bin/python -m kalshiquant.cli demo-status
.venv/bin/python -m kalshiquant.cli demo-place YOUR_DEMO_TICKER --side yes --price 0.01
.venv/bin/python -m kalshiquant.cli demo-cancel YOUR_ORDER_ID
.venv/bin/python -m kalshiquant.cli demo-cycle YOUR_DEMO_TICKER --forecasts YOUR_FORECASTS.json
.venv/bin/python -m kalshiquant.cli demo-stop
.venv/bin/python -m kalshiquant.cli demo-cancel-all
```

Default orders are one-contract, post-only, and expire after at most 30 seconds.
The adapter rejects production hosts, journals before sending, preserves uncertain
outcomes, and checks account exposure. `demo-stop` blocks new placements; cancellation
is a separate command. Read [demo-execution.md](docs/demo-execution.md) for setup,
limits, state-directory coordination, cancellation recovery, and validation status.
Never paste private key material into chat.

Validation: an actual one-contract $0.01 post-only demo order was accepted, observed
resting, canceled, and reconciled on 2026-12-08. It produced no fills or positions.
See [demo execution validation](docs/demo-execution.md) for the private report path
and the remaining unverified execution paths.

## Run the Research Loop

```bash
PYTHONPATH=src python3 -m kalshiquant.cli evaluate \
  examples/threshold-recording.jsonl \
  --forecasts examples/threshold-forecasts.json
```

This runnable synthetic example prices a threshold event, selects a fee-adjusted
entry, simulates execution on the next observation with cash and displayed-size
limits, and reports both settlement outcomes. It needs no network or credentials.
See [research-workflow.md](docs/research-workflow.md) for real-data input schemas,
policy options, simulation limits, and expected example results.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
cp .env.example .env
python -m kalshiquant.cli check-config
PYTHONPATH=src python -m unittest discover -s tests
```

The CLI loads `.env` from the current directory. Existing process environment
variables take precedence. Use literal `KEY=value` assignments; quote values with
spaces. Comments are supported; variable expansion, command execution, and `export`
assignments are not supported. Configuration errors do not print the file's values.

For development without installing the package, prefix commands with `PYTHONPATH=src`.

## Read-only Market Research

```bash
python -m kalshiquant.cli list-markets --limit 5
python -m kalshiquant.cli list-markets --series KXHIGHNY --limit 5
python -m kalshiquant.cli snapshot REPLACE_WITH_A_RETURNED_TICKER
python -m kalshiquant.cli record REPLACE_WITH_A_RETURNED_TICKER --samples 10 --interval 5
python -m kalshiquant.cli replay data/recordings/REPLACE_WITH_RUN_ID.jsonl
```

Listings return a single page and a `cursor`. Pass it to `list-markets --cursor '...'
to request the next page. The default environment is sandbox. To read real-market
data, use a separate shell and set these overrides (no API key or funds needed):

```bash
export KQ_ENV=production
export KALSHI_REST_BASE_URL=https://external-api.kalshi.com/trade-api/v2
export KALSHI_WS_BASE_URL=wss://external-api-ws.kalshi.com/trade-api/ws/v2
python -m kalshiquant.cli list-markets --limit 5
```

Snapshots are saved under `KQ_DATA_DIR/snapshots/` (default `data/snapshots/`, ignored
by Git). Prices and quantities remain decimal strings. A missing side is `null`,
not zero. `observed_at` is the local response observation time; metadata and the book
are separate requests, not an atomic exchange snapshot. A spread is an observation,
not an estimate of executable profit. HTTP errors fail clearly without automatic retries.

The implementation follows Kalshi's [public market-data guide](https://docs.kalshi.com/getting_started/quick_start_market_data)
and [fixed-point order-book format](https://docs.kalshi.com/getting_started/orderbook_responses).
REST is for initial research; it is not a live quoting feed. Demo mechanics and prices
[may differ from real markets](https://docs.kalshi.com/getting_started/demo_env).
Tests use synthetic responses. A public production listing passed a live read test
on 2026-12-08. This Python installation requires `SSL_CERT_FILE=/etc/ssl/cert.pem`
to use the existing trusted macOS CA bundle; set it in your environment or `.env`
if you encounter certificate verification errors.

`record` writes flushed, versioned JSONL events to `data/recordings/` and reports the
file path when done. Failed attempts remain in the recording. Ctrl-C preserves the
completed samples. `replay` works offline, even with no valid API configuration; it
recomputes quotes and reports data-quality warnings and collection completeness.
The interval is a pause after each attempt, so HTTP duration adds to the sampling
period. See [architecture](docs/architecture.md) for limits, exit codes, and file format.

Before planning an AI/ML workflow or redistributing collected data, review Kalshi's
[data terms](https://kalshi-public-docs.s3.amazonaws.com/kalshi-data-terms-of-service.pdf),
which include restrictions on AI/ML use. Public access does not imply unrestricted reuse.

## Project Layout

```text
src/kalshiquant/
  config.py       # environment settings and validation
  logging.py      # JSON logging baseline
  cli.py          # local commands
  market_data.py  # public GET requests, exact quote normalization, JSON snapshots
  capture.py      # keyless production books/trades capture and schema validation
  maker_backtest.py # offline maker queue, latency, fee and inventory simulation
  research.py     # bounded recordings and offline replay/quality reports
  models.py       # timestamped probabilities and normal-threshold baseline
  strategy.py     # fee estimates and entry decisions
  paper.py        # next-observation simulation and settlement scenarios
  demo_api.py     # restricted authenticated demo transport and signing
  execution.py    # journal, risk limits, order lifecycle, emergency stop
  demo_cycle.py   # one forecast-driven demo entry
  market_maker.py # pure two-sided inventory-aware quoting
  maker_runner.py # bounded quote sessions and cleanup
docs/
  phase-0.md
  git-guidelines.md
  architecture.md
  decisions.md
  research-workflow.md
  demo-execution.md
  market-making.md
  maker-research.md
  event-replay.md
tests/
  test_config.py
studies/lbtrading/      # external strategy study; not imported by the package
  window_capture.py     # records 15-minute crypto windows with the package's capture code (ADR-035)
  exit_compare.py       # exit floor against the inventory-skew exit on those captures (ADR-035)
  window_binary.py      # fair YES for start-versus-end window contracts
  window_volatility.py  # prior-week BTC volatility from public settlement averages
  window_basis.py       # compare settlement outcomes across BTC indices
  window_forecasts.py   # timestamped reference inputs to offline forecast files
  window_evaluate.py    # paired calibration and maker comparisons
  market_match.py       # exact Kalshi/Polymarket games, rejects ambiguous IDs and tokens
  event_capture.py      # record both public Kalshi books and event fees
  event_replay.py       # compare paired quotes with joint exposure limits
  event_score.py        # reconcile simulated fills against a finalized event
  complement_quotes.py  # event-level YES offers under YES-biased taker flow
  quote_routes.py       # separate shared inventory, taker rerouting and assumed costs
  taker_flow.py         # public-tape sample of taker direction
  window_tape.py        # late-window prices of averaged and point-fixed contracts
  round_trips.py        # resting exits a set distance from maker fills: arithmetic and tape replay
  stats_gauge.py        # LB Trading metrics and rebate coverage by venue (repeat --venue to select)
```

## Next Milestones

1. Choose one market family and document its settlement rules and data source.
2. Use the recorder and replay to inspect a bounded dataset and its collection quality.
3. Have the quant teammate define a baseline, a hypothesis, and evaluation criteria
   before looking at evaluation results.
4. Evaluate on a separate time period, including fees, conservative fills, queue
   position, partial fills, and adverse price movement. Candles alone cannot establish
   market-making profitability.
5. Record the user's trading-scope decision and design execution if requested.
   Positive research results do not settle religious or account/jurisdiction questions.

For a three-person winter-break research sprint, assign one owner to collection and
reliability, one to quantitative research, and one to replay, evaluation, and reporting.
Review one concrete deliverable per person each week. Start locally with free public
reads and keep trading capital uncommitted. Budget for external data only after a
specific hypothesis demonstrates why that data is necessary.

Current code slices and suggested commit messages:

- Foundation fixes: `Fix local environment loading and structured log context`
- Public data client and CLI: `Add read-only market listings and orderbook snapshots`
- Setup and research plan: `Document read-only research workflow and evaluation milestones`
- Recorder and replay: `Add bounded market recording and offline replay`
- Architecture records: `Document architecture decisions and research run format`
- Verified public connectivity: `Diagnose TLS trust failures and verify public API connectivity`
- Forecasts and decisions: `Add point-in-time forecasts and fee-adjusted trade decisions`
- Evaluation loop: `Add cash-limited paper evaluation with delayed fills and reproducible reports`
- Demo execution: `Add secure demo execution with risk limits and persistent order recovery`
- Quoting algorithm: `Add inventory-aware two-sided market-making quotes`
- Bounded runner: `Run demo market making with quote replacement and automatic cleanup`
- Window model study: `Add window binary fair-value study`
- Matcher study: `Add exact Kalshi-Polymarket game matcher study`
- Event quote study: `Add event-level quote study for YES-biased flow`
- Tape study: `Add public tape taker-flow study`
- Fixing check: `Add tape check of averaged and point-fixed window contracts`
- Stats gauge: `Add LB Trading stats gauge`
- Study records: `Document LB Trading study and study boundary`
- Round-trip study: `Add round-trip exit study with tape replay`
- Round-trip records: `Document micro round trips and study decision`
- Reader retries: `Retry dropped connections in the public reader`
- Exit crossings: `Measure how round-trip exits are first reached`
- Review records: `Record jump and marking checks in the round-trip note`
- Bitcoin sample: `Report ten Bitcoin windows in the round-trip note`
- Reader refusals: `Do not retry a request that cannot be sent`
- Fetch checks: `Refuse answers the report could not read in the round-trip fetch`
- Test gaps: `Close test gaps found by mutation testing`
- Bitcoin review: `Correct the Bitcoin reading in the round-trip note`
- Queue place: `Report the Bitcoin replay by queue place, entry size and delay`
- Gain scope: `Qualify where the Bitcoin replay shows a gain`
- Listed draw: `Draw only listed windows in the round-trip fetch`
- Other series: `Report the round-trip replay on the other 15-minute series`
- Other-series review: `Correct the other-series reading in the round-trip note`
- Exit floor: `Add an optional per-fill exit floor to the offline maker`
- Window recorder: `Record consecutive 15-minute crypto windows for experiment 5`
- Exit comparison: `Compare the exit floor with the inventory-skew exit on captures`
- Floor pairing: `Close only the buys a floor exit's price clears`
- Recorder fixes: `Journal skipped windows and stop the recorder cleanly`
- Comparison limits: `Run the exit comparison with limits that cannot bind`
- Floor wording: `Qualify what the exit floor guarantees`
- Passed windows: `Account for passed windows and cut rounds in the recorder`
- Comparison errors: `Name failing comparison runs and twin the paired difference`
- Recorder provenance: `Say which recorder code wrote each window and name the spill sample`
- Experiment 5 results: `Report the exit floor comparison on recorded books`
- Experiment 5 blind exit: `Set the exit floor against the blind exit and correct section 7`
- Experiment 5 final review: `Apply the final review of section 7 and cover two untested guards`
- Experiment 5 wording review: `Correct what section 7 says was seen early and how the methods differ`
- Round-trip fees: `Charge maker fees in the round-trip replay, rounded per fill`
- Experiment 6 rule: `Freeze experiment 6's rule before fetching any tape (ADR-036)`
- Experiment 6 code: `Add experiment 6's sample, fetch, book sessions and frozen reading`
- Experiment 6 review fixes: `Apply experiment 6's code review before any replay`
