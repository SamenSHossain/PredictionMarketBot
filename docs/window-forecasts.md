# Reference-index forecasts for window contracts

Challenge 1 asks how a move in an underlying index and time remaining change a
contract's YES probability, including when settlement uses averages. The study
`window_binary.py` implements that model. `window_forecasts.py` now connects it to
the existing forecast-file interface used by `backtest-maker`.

This lets us compare an index-derived probability with the book-derived reference
on the same capture. The first validation uses synthetic inputs. Real market
performance remains unmeasured because the local captures lack aligned reference
index observations.

## Run the synthetic example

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

## Reference input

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
  it from an earlier period and save the method separately. The bridge uses the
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

## Timing and audit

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

## Real experiment requirements

Obtain book/trade captures and timestamped observations of the contract's exact
resolution index for the same windows. Include every opening-average sample and
closing-average sample that is due during the capture. Preserve local receipt times,
the audited rule, and a volatility assumption estimated before the test period.
The existing production recordings do not contain those underlying-index prices.
No additional trading credential supplies this missing history.

Fix the hypothesis, volatility method, fee and latency assumptions before collecting
new windows. Compare the model with the existing book reference on those same
windows, then use separate events/days to confirm the result. Keep no-fill periods,
losses, gaps and unavailable fixing samples in the research record. Synthetic checks
verify causal selection and integration, including an actual simulated fill. They
provide no estimate of forecast calibration or real returns.
