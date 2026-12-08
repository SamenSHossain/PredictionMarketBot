# From observations to a paper decision

The current pipeline evaluates one standard $1 binary market. It is an entry
research baseline, not a complete market-making strategy. It never sends orders.

## Run the complete offline example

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
The generated example report is saved locally at `data/reports/threshold-demo.json`
in this checkout. Reproduce it using the command above. To save another report, add
`--output PATH_TO_A_NEW_FILE.json`; the parent directory must already exist and
existing files are never overwritten.

## Supply actual model inputs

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

## Decision and simulated execution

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

## Fee assumptions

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

## Reports and next research work

Reports include the full policy, SHA-256 hashes of both input files, collection
warnings, signal/no-trade reasons, simulated entry, cash, model expected P&L, and
both settlement scenarios. An incomplete recording remains marked incomplete.
Hashing supports reproducibility; it does not certify forecast quality.

The next research milestone is an independently generated, timestamped forecast
dataset with actual resolution labels, followed by calibration and net-return
evaluation on a separate period. The current example supplies neither statistical
evidence of profitability nor enough data to measure live execution quality.
