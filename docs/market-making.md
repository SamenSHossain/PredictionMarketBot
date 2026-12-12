# The first market-making algorithm

This version generates two-sided quotes and manages them on the demo exchange.
It is an operational baseline, not a demonstrated profitable pricing model.
The algorithm lives in `market_maker.py`; exchange orchestration lives in
`maker_runner.py`. The existing demo adapter still enforces destination, credential,
order, cash, exposure, and activity limits independently of the algorithm.

## What it computes

1. Read the public order book and remove this bot's resting size from it. Otherwise
   we could mistake our own quotes for independent information and move prices in
   response to ourselves.
2. Estimate a reference price from the best external bid/ask and their sizes:
   `microprice = (ask * bid_size + bid * ask_size) / (bid_size + ask_size)`.
   More size on the bid shifts the reference toward the ask. This is a book-based
   estimate, not an independent assessment of the event's true probability.
3. Smooth that reference with an exponential moving average. Default alpha is 0.25:
   `reference = 0.25 * new_estimate + 0.75 * previous_reference`.
4. Measure recent movement with an exponential average of absolute changes. Widen
   the half-spread when that movement rises, including a fee allowance and minimum
   estimated edge. Withdraw for one cycle on a jump over 8 cents; reset the center
   to the new estimate instead of carrying a stale quote through the jump.
5. Shift the center down when long YES and up when short YES:
   `reservation_price = reference - inventory * inventory_skew`.
6. Bid below the reservation price and ask above it. Round the bid down and ask up
   to whole cents, keep them passive relative to the external book, and move them
   farther out if necessary to preserve minimum estimated edge after maker fees.
7. Suppress the side that would exceed the inventory cap.

An optional `--forecasts` file replaces the raw microprice with an independent
timestamped YES probability. Smoothing, volatility, inventory, and fee rules still
apply. A stale/unavailable forecast pauses quoting; it does not silently switch
back to the book model. See [forecast schema](research-workflow.md).

## Work through an example

Assume the external book is 45 cents bid / 55 cents ask, with equal size. The
reference is 50 cents. With a 3-cent minimum half-spread:

| YES inventory | Reservation price | YES bid | YES ask |
| --- | --- | --- | --- |
| 0 | $0.50 | $0.47 | $0.53 |
| +1 | $0.49 | $0.46 | $0.52 |
| -1 | $0.51 | $0.48 | $0.54 |

When long, the cheaper bid discourages additional buying, and the lower ask makes
selling more competitive. When short, the reverse applies. The fee/edge guard can
limit how far inventory skew moves a quote toward the reference.

Run those calculations without credentials or network access:

```bash
.venv/bin/python -m kalshiquant.cli quote-plan examples/market-making-snapshot.json
.venv/bin/python -m kalshiquant.cli quote-plan examples/market-making-snapshot.json --inventory 1
```

An ask at YES price 53 cents is sent through the existing adapter as buying NO at
47 cents. The API uses one YES-price book; this complementary order expresses the
other direction. Both legs are post-only and expire broker-side.

If we buy at 47 cents and later sell at 53 cents, the gross difference is 6 cents
per matched contract. Fees reduce it. One side might fill before information moves
the reference against us, so the displayed spread is not guaranteed profit.

## Run the bounded demo strategy

```bash
.venv/bin/python -m kalshiquant.cli demo-make YOUR_DEMO_TICKER --cycles 3 --interval 5
```

Defaults: one contract per leg, a net inventory cap of two, three observations with
five-second pauses, and at most 120 seconds before stopping new work. CLI limits
allow at most 20 cycles and 180 seconds. The existing execution caps may stop the
run earlier. There is no background daemon or production mode.

The runner holds the journal's exclusive writer lease for the entire session.
Nested operations on its own executor reuse that connection; another executor or
thread cannot interleave writes. It starts only when there are no unresolved local
orders or resting account orders. `demo-stop` can still write its stop marker
without acquiring the lease.

Each cycle reconciles orders, fills, and positions, records a fresh book snapshot,
and computes a plan. Unchanged, sufficiently long-lived quotes are kept to preserve
queue position. Changed or expiring quotes are canceled and reconciled before
replacement. Paused plans withdraw the session's quotes. Minimum placement spacing
is respected, and each plan has a five-second local observation deadline checked
again after preflight. The two legs are sequential, not atomic.

Startup account inventory is reconciled against subsequent journal fill changes.
If account and journal views disagree, quotes are withdrawn while reads catch up.
If the mismatch persists at exit, a persistent stop is activated. The same applies
to unresolved final fills, account reads, or quote cleanup. No automatic position
liquidation is performed.

On completion, error, stop, or Ctrl-C, the runner attempts to cancel every active
order it created and polls for terminal state. It never cancels pre-existing or
unowned orders. An uncertain submission is recovered by client ID before cleanup;
it is never resubmitted. Broker-side expiry remains the backup for a network outage
or an uncatchable process kill. A process cannot promise cleanup after power loss.

## Read the run report

`data/demo/maker-run-<uuid>.jsonl` is a private, flushed event log. It includes:

- Full policy and reference mode, plus the forecast-file hash if used.
- Quote plans: external book, raw/smoothed reference, volatility, inventory shift,
  each limit, estimated fee, estimated edge, and pause reasons.
- Saved raw snapshot paths for reproducing the calculations.
- Accepted quotes, quotes retained, cancellations, failures, and final cleanup.
- Starting/ending cash, gross filled contracts, fees, inventory, and reconciliation flags.

`cash_change` is a balance observation, not a strategy P&L claim. Collateral changes,
open inventory, and unrelated account activity can affect it. Actual fill fees come
from the exchange ledger. Quote-time fees default to rate 0.0175, multiplier 1, and
conservative cent rounding; supply `--maker-fee-rate` and `--fee-multiplier` for the
market being studied. Direct-member precision differs from that conservative
default; [Kalshi's rounding guide](https://docs.kalshi.com/getting_started/fee_rounding)
describes account-specific precision and fee accumulation.

## Limitations and next evidence

REST polling misses events between reads, local response time does not prove the
exchange book's freshness, and the first pricing model learns no fundamental event
information. It may quote behind competitors or attract better-informed traders.
The next evidence needed is fill rate, inventory paths, fees, and price movement
after fills, evaluated over a meaningful dataset. Streaming data and independent
forecasts are improvements motivated by that evidence, not assumptions of profit.
The [maker research workflow](maker-research.md) now collects real books/trades
without credentials and simulates the same quoting policy offline.

## Verified demo run

On 2026-12-08 the implemented runner completed three cycles on
`KXHIGHNY-26DEC09-B50.5`. It submitted a one-contract YES bid at $0.49 and a
one-contract NO bid at $0.44 (equivalent to a YES ask at $0.56). Unchanged quotes
were kept across subsequent cycles, then both were canceled and reconciled at exit.
There were no fills, fees, or ending inventory; demo cash remained $100. The private
event report is `data/demo/maker-run-0aae798365d44be7be548c40ec6bef28.jsonl`.

The run validates the real quote-management loop, not fill quality or returns.
Synthetic tests additionally cover inventory lag, a completed round trip and quote
replenishment, unknown accepted submissions, partial quote-pair failure, cancellation
timeouts without repeat writes, and cleanup during stops/interruptions.

## Researching faster position reduction

`inventory_edge_relief` defaults to zero. A positive research value lowers the minimum
estimated edge only for an order whose entire quantity reduces an existing position.
The allowance scales with position size up to its configured cap, with a hard bound
of ten cents per contract. Orders that add risk or cross through zero receive no
allowance. Market/depth, passive-price and inventory limits still apply. Each quote
reports `risk_reducing` and `minimum_required_edge` so a negative expected edge is
visible rather than described as a profitable entry.

This addresses a conflict in the original rule: inventory skew moved the exit price,
then the entry edge guard moved it back. Accepting a worse estimated exit can reduce
time holding risk, but can also reduce profit or realize a loss. Demo defaults remain
zero; the new allowance is exposed only in offline CLI planning/backtesting and
research settings. `experiments/inventory-study.json` compares otherwise identical
control/relief profiles under both queue models, slower activation and higher fees.

Reports add absolute inventory integrated over seconds and seconds spent at the
inventory limit. These use the simulated fill history, not actual account exposure.
Prints from inside the previous book HTTP read are excluded with `response_overlap`:
the quote/cancel state for that earlier instant cannot be reconstructed from a later
decision. Such exclusions count as data-quality limitations, not evidence of no risk.

## A fixed exit per fill (studied; offered offline as an optional floor)

A variant of market making that was described to us rests an exit for every fill a
set threshold away: buy at b and at once rest a sale at b + θ, or the mirror image.
In this maker the opposite quote already is the exit, and by default its price
follows the reference and the inventory skew, not the entry price. Tying the exit to
the entry was measured on public tapes in `studies/lbtrading/round_trips.py`
(ADR-034); the offline maker offers it only as the optional floor described below
(ADR-035). On 48 settled Ether and Solana 15-minute markets a fixed
exit one, two or five cents from every maker fill between 10¢ and 90¢ lost money under
each queue assumption, and for 41% of the contracts whose one-cent exit was reached
the market had already traded beyond it. On ten Bitcoin markets, which traded far more
contracts, the result turned on the exit's place in its queue. In the replay's most
generous case, picked after the single settings had been seen, trips of up to 10
contracts whose exit was already resting first in its queue when the entry filled made
+0.48¢ per contract (+0.33 to +0.60). For all entries together, with 100 contracts
ahead no setting showed a gain that could be told from zero, and from 1,000 contracts
back the exit lost 0.7¢ to 2.1¢ under every setting. The books read afterwards held a
median of 6,300 contracts at the best Bitcoin price, which would put a new order near
the back. On 25 other 15-minute series (metals, energy, currencies, Treasury yields,
the S&P 500 and six more coins) the same exit lost in every series at the place in its
queue that the series' books would give a new order, and at the default settings at
the front of the queue as well. Those were other traders' fills replayed with a blind
rule, so they say nothing about this maker's own quotes.

The offline maker now offers that threshold as an optional floor on risk-reducing
quotes, off by default (`exit_floor`, `exit_release`; ADR-035). It is the opposite of
`inventory_edge_relief`: the relief accepts a worse exit to shorten the time at risk,
the floor waits for a better one. The exit of an open simulated buy at b is priced at
b + θ or beyond while fair value is no more than the release distance below b; past
that the exit follows the planner, and the test is repeated every round, so the floor
returns if fair value recovers. The exit leg closes only the buys its price clears and
no more than they hold; a close by an order the floor never priced, such as a buy
opened and closed between two planning rounds, is reported as `unchecked` and can lock
less. The demo runner refuses a floor because it does not pair its
fills into open buys. Its comparison with the inventory-skew exit on recorded books,
experiment 5, is section 7 of the [2026-12-10 research note](research-2026-12-10.md): on
48 markets of one evening the floor could not be told from the skew exit, and with
quotes at the best bid and ask it lost about half a dollar a market less than without
it; neither made money. Section 6's blind exit, replayed on the same markets, lost too
at the places in the queue where most of the maker's exits stood, and none of the seven
maker cases of section 7 beat it by a margin the data can show.
