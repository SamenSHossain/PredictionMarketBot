# Repeatable maker experiments

We are testing whether quotes obtain useful fills after fees without unacceptable
inventory. Merely placing demo orders does not answer that. Public production data
lets us investigate before production credentials or money.
The [first experiment report](research-2026-12-09.md) records an actual two-market
run, losing later-period results and a zero-maker-fee sensitivity comparison.

## Hypotheses and controls

The [configuration](../experiments/maker.json) declares these profiles:

| Profile | Purpose |
| --- | --- |
| cash | Hold cash; no trading |
| join | Quote the observed best bid/ask; measure competitiveness and adverse selection |
| fixed | Quote around midpoint without smoothing, skew or volatility widening |
| adaptive | Existing microprice, smoothing, volatility and inventory algorithm |
| adaptive_tight | Test one-cent spacing, faster smoothing, stronger skew and finer fee precision |

The tighter profile is a candidate, not a chosen winner. Demo defaults are unchanged.
Joining is research-only and makes no minimum-edge claim. All cases share the same
accounting and risk limits. Market/depth guards still apply to trading controls.
Experiment cases permit 100 gross funded contracts so a thirty-fill screening target
is reachable without relying on fractional fills. The one-file backtest keeps its
older ten-contract default. Net inventory remains capped at two and initial cash at
$100; these are paper assumptions and do not change demo execution limits. Matched
YES/NO holdings remain funded, so the gross limit can still halt a longer simulation.

Stresses are baseline assumptions, three-second activation with double the displayed
queue, and double the configured maker fee in both pricing and accounting. Rates
remain assumptions requiring series-specific verification. Kalshi's [fee guide](https://docs.kalshi.com/getting_started/fee_rounding)
documents direct-member balance precision; the simulator still omits accumulator
rebates and is an approximation.

## Run it

```bash
make example
make research SAMPLES=120 MARKETS=2
make research
```

The example is synthetic. The short live run checks integration. The longer default
requests 1,800 observations per market with two-second pauses after each round.
The recorder visits each selected market once per round, so all start collecting
immediately after discovery. It uses sequential requests rather than worker threads;
HTTP time across every market adds to the period. The default run takes at least
one hour plus request time. Three consecutive failures stop only that market;
others continue. Ctrl-C writes a valid partial footer for every open capture.
Keep the computer awake; HTTP time adds to elapsed time. Discovery requires recent
prints, standard $1 notional, two-sided prices between 5 and 95 cents, at most a
ten-cent spread, top size at least one, distinct events and enough time to closing
for a conservative estimated run. It inspects at most thirty candidates from one recent
public trade page. This is activity-biased selection, not all markets. If none qualify,
inspect `selection.json`; the system never silently substitutes demo.

Reuse captures offline:

```bash
.venv/bin/python -m kalshiquant.cli research-compare data/your-capture.jsonl \
  --config experiments/maker.json --output-dir data/new-comparison
```

Output directories must be new. Analysis validates the complete capture, including
events outside the evaluated period, and never reads `.env` or accesses the network.

## Artifacts

Each online run creates `data/experiments/<uuid>/`:

- `plan.json`: resolved settings, UTC creation time and source hash, saved before discovery.
- `selection.json`: selected markets, initial books and rejection reasons.
- `production/`: book/trade captures, explicit failures and completeness.
- `collection.json`: group ID, sampling mode and per-market activity/failure summaries.
- `reports/config.json` and per-case JSON files: settings, input hashes and ledgers.
- `reports/summary.json`, `.csv`, `.md`: comparisons for scripts, spreadsheets and reading.
- `reports/excluded-captures.json`: inputs without enough frames for two periods.
- `status.json`: completion or failure and preserved artifact paths.

The implementation hash covers data capture, pricing, simulator, controls and
experiments. Changing these files during an online run prevents a claim of stable
prospective comparison; collected data remains usable offline. Offline comparisons
are retrospective. Hashes support audits but do not prove a person never saw the data.

## Interpretation

Split each capture chronologically into development and later evaluation frames
(half each by default). Every case starts flat with $100 in its own period. Quotes,
inventory and reference state do not cross the split. The first observation creates
quotes only for later trades. This is chronological evaluation, not model training;
two halves of one market are not independent markets.

Compare fills, fees, final midpoint P&L, sampled midpoint drawdown, maximum inventory,
ending inventory and delayed markouts. Negative markouts mean prices later moved
against the modeled entry after fees. Sampled drawdown misses moves between books.
Midpoint valuation does not guarantee exit prices. Rows have separate bankrolls and
cannot be added as a pooled-portfolio return.

Evidence screening requires 300 frames, 30 minutes, 30 modeled fills and 80% filled-
quantity markout coverage per case, with complete captures and no observed errors,
gaps or late exclusions. These are initial screens, not significance tests, profit
proof or trading authorization. No winner is selected automatically. Cash is labeled
as a control. Zero fills remain insufficient even when arithmetic P&L is zero.

Use longer periods across different days/events, preserve losing runs, and require
improvements to survive later periods and stress assumptions. Fully funded holdings,
missing events, cancellation races and counterfactual queue assumptions still limit
results; see [fill assumptions](maker-research.md). The path forward is stronger
evidence, extensive demo execution checks, then an explicit funded-execution decision.

## Recorded fee assumptions

Use `experiments/recorded-fees.json` to fetch public market/event/series metadata before
collection. The event's paired fee-type/multiplier override takes precedence over
the series values. The [series schema](https://docs.kalshi.com/api-reference/market/get-series)
distinguishes general quadratic, maker-fee and combo-maker schedules; unsupported
flat/unknown schedules stop rather than guessing a rate. The [event schema](https://docs.kalshi.com/api-reference/events/get-event)
defines the override and the authoritative series relationship.

```bash
make research CONFIG=experiments/recorded-fees.json SAMPLES=120 MARKETS=2
.venv/bin/python -m kalshiquant.cli research-compare data/YOUR_RUN/production/*.jsonl \
  --config experiments/recorded-fees.json --fees data/YOUR_RUN/fee-records.json \
  --output-dir data/recorded-fee-review
```

Both quote generation and fill accounting use the recorded maker rate and multiplier;
the declared stress multiplier still applies afterward. Reports include provenance
and an optional `maker_fee_rate_floor` for a hypothetical fee introduction. Doubling
a recorded zero rate remains zero; use the explicit floor when testing that risk.
The floor is labeled as a stress assumption and does not replace the saved metadata.
Reports include the fee-file hash. The metadata must predate the first observation and remain
within the configured maximum age through the final observation. New metadata cannot
retroactively establish old fees. Assumed mode refuses a supplied fee file rather
than ignoring it.

Metadata is held constant for the period. Scheduled fee changes and order accumulator
rebates are not modeled; this is a timestamped research assumption, not verified
billing. Fill fees are first rounded up to six dollar decimals and then debits are
aligned to the configured balance precision, without rebate credit, following the
[published rounding sequence](https://docs.kalshi.com/getting_started/fee_rounding).

## Multiple later-period checks

Use `experiments/inventory-windows.json`, or pass `--windows 3` to offline comparison,
to divide the later half into three disjoint periods. The first half remains development
data. Each later period starts with fresh cash, no positions and no smoothed state.
This tests consistency of fixed profiles; it does not train or choose parameters.

`window-consistency.json` and `.csv` count windows with fills, wins, losses, missing
valuations and sufficient screening evidence. They report the minimum, median and
maximum P&L among traded windows only. No-fill windows are not winning/losing trades.
Results stay separate by dataset, strategy and stress; they are not pooled portfolio
returns or independent-day confidence estimates. Increasing window count reduces
data per period, so evidence screening may reject each shorter period.

## Loss-stop research

`experiments/loss-stop-study.json` compares no stop with a ten-cent observed-loss
threshold, including slower execution and higher fees. These values are deliberately
small research settings, not a recommendation for funded trading. `loss_stop` defaults
to zero (disabled) in the general simulator.

Once sampled midpoint equity falls by the threshold from initial cash, the stop
stays active for that period. Cancel risk-increasing quotes; resize reducing orders
to the remaining position, including fractions from partial fills, so an exit cannot
cross through zero. This resizing applies only in paper execution; demo order sizing
is unchanged. No automatic rearming or forced liquidation
occurs. Reports retain the trigger time and suppressed quote-leg count. Missing
prices, losses between observations, remaining positions and exit costs can make
final losses exceed the threshold. Tests cover that failure case explicitly.

## Exit value versus midpoint value

Reports also estimate selling every remaining YES/NO holding into the final displayed
bid depth, using best prices first and continuing through deeper levels. Exit taker
fees default to rate 0.07 with the effective multiplier, and remain explicit assumptions.
Each price level is treated as one aggregate fill with six-decimal fee rounding and
configured cash alignment; unknown individual fills and rebates can change the result.

`simulated_book_exit_pnl` is separate from midpoint P&L. It stays null if depth is
insufficient or the market is closed/crossed; the report retains unsold quantities.
Zero-price bids do not create exits. No actual order or liquidation takes place.
Displayed depth may disappear, and paired YES/NO holdings may be worth more at
settlement than a forced book exit. Compare both valuations instead of presenting
midpoint gains as withdrawable profit.

## Test a separate probability forecast

The [window-contract forecast bridge](window-forecasts.md) generates this format
from a timestamped underlying-index recording using Challenge 1's pricing model.
It supports point and averaged fixings and checks input availability against every
successful frame of a capture. The runnable example uses synthetic reference data.

The maker backtest accepts the same timestamped forecast format as demo. It uses only
the newest prediction available at each observation. Missing/stale predictions pause
quoting without falling back to book estimates. An order expires no later than its
forecast's freshness deadline, including between recorded observations. Controls must
be run without forecasts so inputs cannot be silently ignored.

```bash
.venv/bin/python -m kalshiquant.cli backtest-maker examples/maker-capture.jsonl \
  --forecasts examples/maker-forecasts.json
```

This example is synthetic and demonstrates integration only. Real files must use
the exact market ticker, a source description, availability timestamps and YES
probabilities; the existing continuous-threshold model format is also accepted.
Use `--max-forecast-age` to declare an offline freshness assumption. Reports retain
the exact file hash and which prediction was selected for each observation. The
loader reads at most five megabytes and hashes those same bytes; paper and demo
reuse that fingerprint. See [forecast formats](research-workflow.md). Timestamp
checks cannot verify whether a supplied forecast was honestly created before an
outcome; original provider evidence and separate unseen periods are still needed.

## Compare quote references

The [quote-reference comparison](research-2026-12-12.md) tests whether using the
midpoint instead of the size-weighted microprice improves the current maker.
Use `--config experiments/quote-reference.json` with `research-compare` and saved
captures. The configuration pairs otherwise identical policies, includes a cash
control, and evaluates queue, latency and fee sensitivities over three later windows.
Its first retrospective run produced mixed results and retained the microprice
default. The note records the exact data, outcomes and remaining evidence gaps.

## Reproduce the saved implementation

New online runs and offline comparison folders contain `source/kalshiquant/*.py`
and `source-manifest.json`. The manifest identifies every copied file, the combined
source hash, Python version and platform. Only package Python source is copied;
local `.env`, keys, account state and the virtual environment are excluded. Settings
are frozen before work begins. Earlier hash-only runs do not contain source archives.

To run a saved comparison's code after the checkout changes:

```bash
PYTHONPATH=data/YOUR_REPORT/source .venv/bin/python -m kalshiquant.cli research-compare \
  data/YOUR_CAPTURE.jsonl --config data/YOUR_REPORT/config.json \
  --output-dir data/reproduced-report
```

Supply its original `--fees` file as well when recorded mode was used. Use a compatible
Python environment and the original captures/hashes. This reproduces implementation
and settings; it does not authenticate the dataset's economic history. A subprocess
test verifies that the copied package reproduces the original comparison offline.
