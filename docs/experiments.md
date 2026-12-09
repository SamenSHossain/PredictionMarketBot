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
requests 1,800 observations per market with two-second pauses, recorded sequentially.
Keep the computer awake; HTTP time adds to elapsed time. Discovery requires recent
prints, standard $1 notional, two-sided prices between 5 and 95 cents, at most a
ten-cent spread, top size at least one, distinct events and enough time to closing
for the estimated serial run. It inspects at most thirty candidates from one recent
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
- `reports/config.json` and per-case JSON files: settings, input hashes and ledgers.
- `reports/summary.json`, `.csv`, `.md`: comparisons for scripts, spreadsheets and reading.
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
