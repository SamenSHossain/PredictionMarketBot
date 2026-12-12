# Test the maker without real money

Keep demo credentials for actual order-management testing. Collect public production
data for price/flow research; simulate orders locally. No new key or deposit is
needed for this workflow. No orders are sent by either command below. Kalshi's
[public trades endpoint](https://docs.kalshi.com/api-reference/market/get-trades)
requires no authentication and supplies aggressor direction and fractional quantity.

## Run it

Choose an active ticker from the real Kalshi website. Prefer actual recent trade
activity and two-sided depth, rather than cumulative volume alone. Then:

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

## How a hypothetical fill happens

The same quote planner used in demo reads each book and the simulated inventory.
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

## Learn the accounting on synthetic data

```bash
.venv/bin/python -m kalshiquant.cli backtest-maker examples/maker-capture.jsonl
```

This intentionally constructed example buys one YES for $0.47 and one NO for $0.47.
Assumed fees total $0.0088, leaving cash $99.0512 and one of each contract. Their
combined $1 settlement value gives hypothetical profit $0.0512 under either outcome.
The example demonstrates bookkeeping; it is not a result obtained in a real market.

## Interpret results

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

REST books/trades are separate requests. Queue arrivals during activation, intervening
book changes, cancel races and publication delays remain unknown. Conservative
queue settings are not a proven lower bound on fills; skipping gaps can omit losing
fills as well as winning ones. Reported markouts can also be delayed by gaps. Use
independent longer periods, compare parameter stresses, and inspect data quality
before interpreting apparent gains. Do not optimize on a capture and then call the
same capture an independent test. Production streaming is a later data-quality
improvement, not a prerequisite for this first money-free experiment.

## Verified on 2026-12-08

An initial production BTC capture completed 30 frames with zero errors but no public
trades, so it supplied no fill evidence. A second capture selected a currently active
market from recent public trades: `KXNHLGAME-26DEC08COLSTL-COL`.

- 60 frames over 133.886101 seconds; zero request errors.
- 256 in-window public trades; five startup overlap prints excluded. This first run
  counted startup overlap under `late_trades_excluded`; current code distinguishes
  pre-start overlap from genuinely late prints.
- Baseline: 55 quote decisions, four depth pauses, one reference-jump pause.
- No simulated fills under either default assumptions or doubled latency/queue.
- Baseline trade filters: 130 prices did not reach our quote, 66 consumed queue only,
  46 occurred during activation latency, 13 had no matching quote, one after expiry.

These are integration and fill-model observations, not profitability evidence.
No demo or production orders were placed during these captures. Local artifacts:

```text
data/production/capture-cdd48b2f648045719695db736e7d087b.jsonl
data/production/capture-6a7cfafeeaf8429984eebd5d16c1a8b1.jsonl
data/production/capture-6a7cfafeeaf8429984eebd5d16c1a8b1-baseline.json
data/production/capture-6a7cfafeeaf8429984eebd5d16c1a8b1-stress.json
```

Next useful work is collecting independent longer active-market periods and comparing
fill rate and adverse markouts. You need only an awake computer and time to collect;
no additional account credentials or money are needed yet.
