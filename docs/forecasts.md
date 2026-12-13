# Forecasts and offline evaluation

Use the threshold workflow for a single simulated paper entry based on a
timestamped probability. Use the reference-index workflow to price a window
contract and compare model-driven maker quotes with book-driven quotes.

[Threshold workflow](#threshold-paper-entry) · [Forecast file schema](#supply-actual-model-inputs) ·
[Window forecasts](#reference-index-window-forecasts) · [Paired evaluation](#evaluate-predictions-and-matched-backtests) ·
[BTC volatility](#btc-volatility-from-public-settlements)

## Threshold paper entry

The current pipeline evaluates one standard $1 binary market. It is an entry
research baseline, not a complete market-making strategy. It never sends orders.

### Run the complete offline example

```bash
PYTHONPATH=src python3 -m kalshiquant.cli evaluate \
  examples/threshold-recording.jsonl \
  --forecasts examples/threshold-forecasts.json
```

Both example inputs are synthetic and checked into Git. The example assumes a
continuous normally distributed outcome with mean 100, standard deviation 2, and a
YES condition strictly above 100, giving a 0.5 probability. A signal is generated
at observation 1 and a simulated entry occurs at observation 2. Under the defaults:

- 10 YES contracts at $0.45 cost $4.50 plus an estimated $0.18 fee.
- $100 starting cash leaves $95.32 unspent.
- Model expected net P&L is $0.32, conditional on the assumed 0.5 probability.
- YES settlement produces $5.32 net P&L; NO settlement produces a $4.68 loss.

These numbers demonstrate accounting and decision logic, not a discovered advantage.
To save a report, add `--output PATH_TO_A_NEW_FILE.json`. Create the parent
directory first. Existing reports are preserved.

### Supply actual model inputs

Use this schema for a probability supplied by an external model:

```json
{
  "schema_version": 1,
  "ticker": "REPLACE_WITH_EXACT_MARKET_TICKER",
  "forecasts": [
    {
      "as_of": "2026-12-08T12:00:00+00:00",
      "source": "model name, version, and input dataset identifier",
      "model": {"type": "probability", "probability_yes": "0.60"}
    }
  ]
}
```

Forecast timestamps must be unique, strictly increasing, and include a timezone.
`as_of` means the estimate and its underlying inputs were available then. Backdating
a forecast made after the outcome would invalidate research; the program can enforce
timestamps, but cannot establish that the provenance assertion is true. Sources are
required. Probabilities and model parameters are decimal strings.

For the normal baseline, use `model.type = normal_threshold` with `mean`, `stddev`,
`threshold`, and `direction` (`above` or `below`), as in the example file. `stddev`
is the uncertainty of the outcome in the same units as mean and threshold. It is
not an arbitrary confidence score. Rounded temperatures, threshold inclusivity,
brackets, and discrete outcomes require correctly transformed probabilities; do
not point this continuous model at such contracts without adapting it.

To evaluate real observations:

```bash
PYTHONPATH=src python3 -m kalshiquant.cli evaluate data/recordings/YOUR_RUN.jsonl \
  --forecasts YOUR_FORECASTS.json --bankroll 100 --max-contracts 10 \
  --min-edge 0.02 --slippage 0.02
```

This is entirely offline and ignores `.env` and credentials. The forecast ticker
must match the recording. Each observation uses the newest forecast whose `as_of`
is no later than that observation and whose age is within `--max-forecast-age`
(default 300 seconds). No future forecast is backfilled into earlier observations.

### Decision and simulated execution

The decision compares buying YES and buying NO. Each candidate must exceed the
minimum edge after its price, an adverse slippage allowance, and estimated fees.
The normal and external models are explicit assumptions; market prices are never
silently substituted as an independent fair-value estimate.

A signal becomes a pending limit-price candidate. It can fill only on the next
recorded attempt, at that later book's displayed ask. A failed collection attempt
between signal and execution cancels the candidate. A non-advancing observation
time or a delay over `--max-execution-gap` (default 30 seconds) also prevents a fill.

At execution, the simulator checks market status/close time, standard $1 notional,
both quote sides, the price limit, forecast freshness, displayed top-level quantity,
cash including fees, and the remaining estimated edge. Sizes are whole contracts;
fractional available size is rounded down. YES ask size comes from NO bids, and NO
ask size comes from YES bids. A changed book can produce a partial fill or no fill.

Only one entry is allowed per run, then held to settlement. This deliberately avoids
repeatedly treating the same displayed liquidity as new capacity. There are no exits,
maker queue simulations, rebates, or interest assumptions. Settlement is shown as
two possible outcomes; neither is reported as an observed or realized return.

### Fee assumptions

The research defaults are `--fee-rate 0.07`, `--fee-multiplier 1`, and
`--fee-rounding 0.01`. The estimate applies the rate to quantity × price × (1-price),
then rounds combined contract cost plus fee upward to the configured quantum.
Zero-rate trades have zero estimated fee. Rounding is per simulated aggregate entry,
not per individual contract; different partial execution patterns can change fees.

The [published schedule](https://kalshi.com/docs/kalshi-fee-schedule.pdf), checked
2026-12-08, has series-specific rates and inconsistent precision between its
centicent wording and cent-rounded tables. Cent rounding is a conservative default.
Set the actual market's fee assumptions explicitly before interpreting an edge.
The [fee page](https://kalshi.com/fee-schedule) may list subsequent changes.

### Threshold reports

Reports include the full policy, SHA-256 hashes of both input files, collection
warnings, signal/no-trade reasons, simulated entry, cash, model expected P&L, and
both settlement scenarios. An incomplete recording remains marked incomplete.
Hashing supports reproducibility; it does not certify forecast quality.

## Reference-index window forecasts

Challenge 1 asks how a move in an underlying index and time remaining change a
contract's YES probability, including when settlement uses averages. The study
`window_binary.py` implements that model. `window_forecasts.py` now connects it to
the existing forecast-file interface used by `backtest-maker`.

This lets us compare an index-derived probability with the book-derived reference
on the same capture. The first validation uses synthetic inputs. Real market
performance remains unmeasured because the local captures lack aligned reference
index observations.

### Run the synthetic example

From the repository root with the development environment installed:

```bash
mkdir -p data/window-forecasts
PYTHONPATH=src .venv/bin/python studies/lbtrading/window_forecasts.py \
  examples/window-reference.json examples/maker-capture.jsonl \
  --output data/window-forecasts/forecast.json
PYTHONPATH=src .venv/bin/python -m kalshiquant.cli backtest-maker \
  examples/maker-capture.jsonl --forecasts data/window-forecasts/forecast.json \
  --max-forecast-age 2 --latency 0.25 \
  --output data/window-forecasts/model-report.json
PYTHONPATH=src .venv/bin/python -m kalshiquant.cli backtest-maker \
  examples/maker-capture.jsonl --max-forecast-age 2 --latency 0.25 \
  --output data/window-forecasts/book-report.json
```

Choose new output filenames on a second run. Export publishes a complete file
exclusively and preserves an existing destination. The example is an hourly
point-fixing TEST contract. It demonstrates the interface with fabricated prices.

### Reference input

The [example file](../examples/window-reference.json) specifies:

- `ticker` matching the capture exactly, a provider/index `source`, and `rule_source`
  identifying the audited settlement rule and index. The exporter records these
  labels but cannot authenticate the provider or audit the rule automatically.
- `start_times` and `end_times`, explicit timezone-aware fixing timestamps. A point
  fixing has one timestamp. A sixty-sample average has all sixty exact timestamps.
  The start schedule must finish before the end schedule begins. The exporter
  supports decisions after the last opening fixing and before the last end fixing,
  and requires that final fixing to equal the captured market close.
- Positive `sigma`, a decimal string giving fractional volatility per square-root
  second, and `sigma_as_of`, when that assumption became available. For example,
  50% annual volatility would be `0.5 / sqrt(365 * 86400)` in these units. Estimate
  it from an earlier period and save the method separately. The BTC workflow
  below can supply both fields. The bridge uses the
  Gaussian arithmetic-price model already implemented by `WindowContract`.
- `observations`, strictly ordered by `observed_at`, each with a positive decimal
  string `price` and an `available_at` local receipt timestamp. The receipt must be
  at or after observation. Delayed arrivals are supported. A late older tick cannot
  displace a newer known price.

At each successful capture frame, the bridge consumes only observations received
by the frame's `observed_at`. It requires the exact price for every fixing due by
then and a latest index observation no more than one second old by default. It
refuses the entire export if any successful frame lacks these inputs, or if the
volatility assumption was unavailable. It creates no forecasts for missing data.
`--max-reference-age` can explicitly allow an age greater than zero and up to thirty
seconds. Timestamp checks depend on honestly recorded receipt times.

The model treats the latest accepted index tick as the current price. It does not
reconstruct moves during its age. A proxy such as another exchange's last trade may
have basis risk relative to the settlement index. Name a proxy honestly in `source`
and measure that difference before interpreting results.

### Timing and audit

Each output forecast's `as_of` is the captured decision time. It records the index
observation/receipt times and counts of available fixing samples. Provenance includes
SHA-256 values of the exact reference input bytes, consumed capture bytes, bridge
source and model source, plus capture completeness and the reference-age setting.
Retain those original inputs and the study source to regenerate the forecasts.
The package's backtest archives/reports do not copy the study or original index file.

Forecast freshness and input freshness are separate. The command above permits a
forecast for two seconds after its decision, with placement latency of a quarter
second. Together with a one-second-old accepted index tick, that permits roughly
three seconds of source age before expiry. One-second forecast freshness paired
with one-second placement latency leaves no usable quote lifetime. Test shorter
latency and tighter freshness only when those settings match measured feed and
order timings. Existing backtests cap a quote's expiry at forecast expiry.

Replay has the complete reference file on disk, including later prices, but every
forecast reads only prices available by its decision. Changing future observations
leaves earlier forecasts unchanged. Missing opening or already-due closing-average
samples cause an explicit failure rather than an estimated fixing.

### Real experiment requirements

Obtain book/trade captures and timestamped observations of the contract's exact
resolution index for the same windows. Include every opening-average sample and
closing-average sample that is due during the capture. Preserve local receipt times,
the audited rule, and a volatility assumption estimated before the test period.
The existing production recordings do not contain those underlying-index prices.
Kalshi documents a CF Benchmarks passthrough for current and historical index values.
It requires authenticated production requests and an account with the appropriate
data entitlement. This access has not been tested in this project. Documentation
was checked on 2026-12-12. [Kalshi data access](https://docs.kalshi.com/cfbenchmarks/rest-passthrough)

An historical download does not establish when a price was originally received.
Kalshi also notes that values obtained after expiry can reflect later revisions.
Collect live receipt times for a prospective test, or obtain an as-published archive
with that evidence. Historical prices can help estimate volatility, but should not
be backdated into the bridge's availability field as if they were observed locally.
Each contract's settlement terms still determine its actual fixing schedule.
[Kalshi crypto pricing explanation](https://help.kalshi.com/en/articles/13823838-crypto-markets)

Fix the hypothesis, volatility method, fee and latency assumptions before collecting
new windows. Compare the model with the existing book reference on those same
windows, then use separate events/days to confirm the result. Keep no-fill periods,
losses, gaps and unavailable fixing samples in the research record. Synthetic checks
verify causal selection and integration, including an actual simulated fill. They
provide no estimate of forecast calibration or real returns.

### Evaluate predictions and matched backtests

`window_evaluate.py` accepts a manifest of up to 100 windows. Each row gives a unique
`id`, `capture` and `reference` paths relative to the manifest, and an `outcome`.
The outcome is either null for an unresolved/unlabelled market, or an object with
`result` (`yes` or `no`), `available_at` at or after its final fixing, and `source`
identifying the settlement evidence. Duplicate captures are rejected before output
creation. Duplicate tickers are retained as failed windows so they cannot inflate
the scored sample. The original labels are frozen before evaluation and kept out of
forecast generation.

```bash
PYTHONPATH=src .venv/bin/python studies/lbtrading/window_evaluate.py \
  examples/window-evaluation.json --output-dir data/window-evaluation-example \
  --score-seconds-to-close 3585 --score-tolerance 10
```

This checked-in example has fabricated index prices and a fabricated YES outcome.
It validates the complete command. Its results describe that fixture only.
The default scoring horizon for real inputs is 300 seconds before close with a
30-second tolerance. Select the closest observation whose time remaining is between
300 and 330 seconds, using clock time before checking quote quality. A missing or
crossed book at the selected observation leaves the score unavailable; another time
is not substituted. Missing horizons and unknown labels remain explicit.

The output gives the model probability, raw book midpoint, Brier scores (squared
probability errors, where smaller is better), and ten fixed probability bins with
mean prediction and observed YES frequency. It scores at most one observation per
ticker. Calibration counts are market counts rather than repeated frame counts.
Markets can still be correlated; distinct closing times and UTC days are recorded.
There is no automated significance or profitability decision.

The same command runs the index-driven maker and the book-driven adaptive maker
with identical policies, bankroll, quote lifetime and placement latency. Defaults
use two-second lifetimes and a quarter-second latency. `--lifetime` changes both
forecast freshness and quote TTL; latency must leave a usable quote lifetime.
This avoids confounding the price reference with different quote lifetimes. Each
backtest starts independently. Maker fees, rounding and exit fees are explicit
assumptions in `settings.json`; the library entry point also accepts `QuotePolicy`
and `SimulationPolicy` for measured fee/queue/latency sensitivities. The accuracy
baseline is the raw midpoint, while the trading control uses the existing adaptive
planner with its microprice/smoothing defaults.

Each window keeps the forecast file, model and book backtests, fixed-horizon score,
settlement P&L when labelled, hypothetical book-exit P&L, paired differences and
quality counts. Settlement P&L uses cash plus holdings' labelled payouts, including
entry fees. It is separate from the hypothetical exit estimate. Failed windows are
listed alongside successful ones, and the command exits nonzero if any window fails.
No-fill windows remain in paired summaries. Means across windows are descriptive
and do not pool their bankrolls. Missing scores stay null.

The output directory must be new. It stores the original manifest, frozen settings,
copied reference inputs and exact input hashes. Even malformed reference files
within the size limit are copied before validation. The evaluator checks that
the model backtest loaded exactly the forecast bytes generated for scoring.
The `source/` folder contains the package, window model, forecast bridge and
evaluator, with `source-manifest.json` file hashes. Keep upstream volatility
inputs and the estimator separately.
For an archived replay use `PYTHONPATH=YOUR_OUTPUT/source`, run the archived
`source/studies/lbtrading/window_evaluate.py`, pass the original manifest and the same
CLI settings, and choose a new output directory. Capture files remain at their
original paths and must match their recorded hashes. Replay from archived source
is verified in a separate-process test.

### BTC volatility from public settlements

The [public market listing](https://docs.kalshi.com/api-reference/market/get-markets)
supplies settled KXBTC15M opening targets and final averages. A week of these
pairs can supply a historical volatility assumption for a later test. They do
not recover the 60 separate prices in each average or when those prices arrived.

```bash
PYTHONPATH=src .venv/bin/python studies/lbtrading/window_volatility.py fetch \
  data/btc-week --end 2026-12-12
```

The date is the last included close at UTC midnight. The study makes one
keyless HTTPS GET with a 1,000-market limit for the preceding seven days.
A complete week has 672 quarter-hour windows. Use a fresh directory for each
attempt. The December 5–11 example above is expected to **fail the strict check**
because eight closes were absent when checked. For the separate exploratory
reading use the following commands, or run only `verify` on the existing snapshot.

```bash
PYTHONPATH=src .venv/bin/python studies/lbtrading/window_volatility.py fetch \
  data/btc-volatility-20261212-observed --end 2026-12-12 --allow-gaps
PYTHONPATH=src .venv/bin/python studies/lbtrading/window_volatility.py verify \
  data/btc-volatility-20261212-observed
```

The request, raw response (when received) and estimate or failure remain on
disk. An oversized response retains only its first 10,000,001 bytes. The gap
option lists missing closes and uses only observed 15-minute pairs. It never
connects levels across gaps. A nonempty cursor, duplicate, unexpected duration,
unrecognized fixing language, inconsistent adjacent values or conflicting
settlement still fails. If the rule gives a numeric opening target it must match
both the strike and the preceding final average. These are structural checks.
Audit the actual settlement terms before using a new rule or index.

For each window use the fractional change from `floor_strike` to
`expiration_value`. Under the driftless model estimate
`sigma = sqrt(mean(fractional_change²) / variance_time)`. The variance time is
`WindowContract.trailing_average(900, 60).variance_time(-59)`, about 880.006
seconds. This accounts for smoothing at both ends. The estimate approximates
spot scale with the opening average, ignores cent rounding and assumes stable
volatility. Adjacent windows can share a fixing. Missing periods can bias it.

`verify` reads local files only. It recomputes the estimate and raw response
hash and checks request, receipt and availability ordering. Local timestamps
depend on a trustworthy clock and unaltered records. Use the saved
`sigma_as_of` from after computation. A later download gets a new timestamp.

To make a version-1 reference for a **later** window, start with the reference
input described above, omit both volatility fields and give `source` a separate
`BRTI` word, for example `CF Benchmarks BRTI`. Supply the actual KXBTC15M ticker,
rule source, sixty one-second fixing times at each boundary fifteen minutes
apart and honestly timed observations. The estimate must precede the first
opening sample. Run from the repository root with a new output filename.

```bash
PYTHONPATH=src .venv/bin/python studies/lbtrading/window_volatility.py prepare \
  data/btc-volatility-20261212-observed data/btc-template.json \
  --output data/btc-reference.json > data/btc-preparation.json
```

This verifies the original week again and inserts the two volatility fields.
Keep the preparation report with the estimate. Its `reference_sha256` links
the training history and gaps to the exact reference used by the evaluator.
The bridge checks the ticker, final fixing, freshness and due samples when the
capture is supplied. Each forecast file records sigma and its availability.
See [the first measurement](results/research-2026-12-12.md#bitcoin-volatility-from-settled-windows).
