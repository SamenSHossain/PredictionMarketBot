# Maker replay and experiments

Use public production books and trades to simulate passive quotes with queues,
latency and fees. Start with a single capture if you have a ticker or saved
file. Use the experiment runner to compare profiles and stresses across
chronological periods. Both workflows are keyless.

[Single capture](#capture-and-replay-one-market) · [Batch comparisons](#compare-maker-profiles) ·
[Fill assumptions](#how-the-maker-simulator-fills-orders) · [Recorded fees](#recorded-fee-assumptions) ·
[Reproducibility](#reproduce-the-saved-implementation)

The [December 8 pilot](results/research-2026-12-09.md#public-connectivity-and-first-replay-december-8)
verified public collection. The [December 9 experiment](results/research-2026-12-09.md)
records the first chronological comparison and follow-up tests.

## Capture and replay one market

Choose an active ticker with recent trades and two-sided depth.

```bash
.venv/bin/python -m kalshiquant.cli collect-live YOUR_TICKER --samples 300 --interval 2
```

The command always uses the approved production public endpoint, independently of
the demo environment in `.env`. Progress goes to stderr; the final JSON on stdout
contains the capture path. At least ten minutes plus HTTP time elapse for 300 samples.
Run it in a terminal while the computer stays awake. Ctrl-C writes a valid partial
footer. Power loss or process kill can leave a file without a footer; the backtest
rejects that file. Three consecutive errors stop collection for inspection.

```bash
.venv/bin/python -m kalshiquant.cli backtest-maker data/production/capture-YOUR_ID.jsonl \
  --output data/production/baseline-YOUR_ID.json
.venv/bin/python -m kalshiquant.cli backtest-maker data/production/capture-YOUR_ID.jsonl \
  --latency 2 --queue-multiplier 2 --output data/production/stress-YOUR_ID.json
```

Output files must be new paths; the CLI never overwrites reports. All data is local
and ignored by Git. Reports contain the exact capture hash and policies. Analysis
works without network or valid API configuration. Adjust `--maker-fee-rate` and
`--fee-multiplier` for the series; defaults are assumptions, not verified billing.

### Synthetic accounting example

```bash
.venv/bin/python -m kalshiquant.cli backtest-maker examples/maker-capture.jsonl
```

This intentionally constructed example buys one YES for $0.47 and one NO for $0.47.
Assumed fees total $0.0088, leaving cash $99.0512 and one of each contract. Their
combined $1 settlement value gives hypothetical profit $0.0512 under either outcome.
The example demonstrates bookkeeping; it is not a result obtained in a real market.

## Compare maker profiles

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

## Interpret experiment comparisons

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

Use independent days or events, preserve losing runs, and require improvements
to survive later periods and stress assumptions.

## How the maker simulator fills orders

These are the single-capture defaults. Experiment profiles can vary the settings.
The adaptive policy uses the demo quote planner with each book and the simulated inventory.
Its new quote becomes eligible one second after the response was observed. A YES
bid can fill only against a NO-directed taker at or below our YES limit; the NO bid
(YES ask) requires a YES-directed taker at or above our ask. A trade before quote
activation cannot fill it. Block trades never fill it.

All displayed better/equal prices on our side are ahead of us. Eligible trade size
must consume that queue before touching our order. Disappearing book size receives
no cancellation credit. Unchanged quotes retain their queues; changed quotes start
again. Quotes expire after 30 seconds. Errors or observation gaps over 30 seconds
withdraw simulated quotes and skip trades through the recovery observation.

Each partial fill debits its cost plus the assumed maker fee, rounding the debit up
to $0.0001. No fee accumulator refunds or rebates are credited. Cash starts at $100;
fully funded YES/NO holdings plus open orders cannot exceed ten gross contracts.
Opposing holdings stay funded until the report, even though the real venue may net
collateral. Net inventory still controls the quote planner's default two-contract cap.

REST books and trades arrive in separate responses. Queue arrivals during
activation, intervening book changes, cancel races and publication delays are
unobserved. Conservative queue settings give no proven lower bound on fills.
Skipping gaps can omit fills of either sign and delay markouts. Check data
quality before comparing cases.

### Single-replay report fields

- `fill_count`, `contracts_filled`: modeled executions, including partial fills.
- `trade_filters`: why each non-block trade filled or was excluded (no quote,
  latency, expiry, price not reached, queue ahead, or a data gap).
- `simulated_midpoint_pnl`: cash plus both holdings valued at the final midpoint,
  less starting cash. This is not realized profit or a guaranteed exit price.
- `settlement_pnl_if_yes/no`: remaining cash and payouts under each possible result.
- `mean_markout_after_fees`: quantity-weighted per-contract value movement after
  fees at the first valid book at least ten seconds after each fill. The actual
  observation time is retained; unobserved markouts stay null.
- `performance_evidence: insufficient_no_fills`: zero fills tell us nothing about
  return performance. A zero P&L in this case is arithmetic, not a successful strategy.
- `round_trips`: each fill closes open buys of the other outcome. A floor exit closes
  only the buys it was priced for; any other fill closes the oldest first. `closed`
  lists the trips with their profit per contract after both fees, which a YES and NO
  pair locks whatever the result. `entry_price` and `exit_price` are each on their
  own outcome's axis: a YES bought at 0.47 and closed by a NO at 0.52 is a YES sale
  at 0.48 (`exit_side` names the exit's outcome). `exit_basis` is the exit leg's basis
  below, or `unchecked` for a close by an order the floor never priced (the floor is
  off, or no buy of the other outcome was open in the latest planning round before the
  fill); such a close can lock less than the floor.
  `completion` is the closed entry contracts over all entry contracts, closed plus
  still open; each closed trip also bought an exit contract, so `contracts_filled` is
  twice the closed contracts plus the open ones. `open_entries` are still held. Trips
  and open buys add up to the settlement figures.
- `queue_at_fill`, from each fill's `displayed_ahead_at_placement`: the contracts the
  book displayed at or better than the order's price when it was placed, which its
  fills had to wait behind, for opening and closing fills. `queue_ahead_at_placement`
  is the modelled queue, that size times `--queue-multiplier` rounded up (level by
  level under the price-level model), and `seconds_resting` runs from the moment the
  order became live to the fill.
- `exit_floor`: the settings, and the number of planning rounds in which the exit
  leg kept the planner's price (`quote`), was moved to the floor (`floor`), followed
  the planner after a release (`released`) or was dropped because no price above
  zero was left (`held`); `exit_rounds_capped` counts the rounds in which its
  quantity was cut to the buys its price clears.

## Optional per-fill exit floor

`--exit-floor 0.01` prices the exit of each simulated buy at the buy price plus one
cent or beyond, and `--exit-release 0.05` gives a buy's floor up while fair value is
more than five cents below it (ADR-035). The release is tested again every round, so
the floor returns if fair value recovers. A released buy lets the exit keep the
planner's price; otherwise the exit is priced for the cheapest open buy. The floor
price is rounded down to the cent, so a buy off the cent grid (sub-penny prices, which
the recorded 15-minute crypto books showed only below 10¢ and above 90¢) gets an exit
up to 0.9¢ further away. The exit closes only the buys its price clears, released ones
first, and its quantity is cut to what they hold. A close by an order the floor never
priced, such as a buy opened and closed between two planning rounds, is reported as
`unchecked` and can lock less than the floor. The floor is off at 0 and never released
at 1, the defaults; `research-compare` profiles can set `exit_floor` and
`exit_release` in their `quotes`. The demo runner refuses a floor.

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

The [window-contract forecast bridge](forecasts.md#reference-index-window-forecasts) generates this format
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
reuse that fingerprint. See [forecast formats](forecasts.md#supply-actual-model-inputs). Timestamp
checks cannot verify whether a supplied forecast was honestly created before an
outcome; original provider evidence and separate unseen periods are still needed.

## Compare quote references

The [quote-reference comparison](results/research-2026-12-12.md) tests whether using the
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
