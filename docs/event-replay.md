# Challenge 3 on recorded game books

## Run locally

Use Python 3.11+ and a new directory. Choose a current active two-market game
from the audited NHL, NBA or NFL series. Supply the event ticker without a
team suffix. Only the recording command makes network requests, all public
Kalshi GETs. The two-second pause follows each sequential round.

```bash
export PYTHONPATH=src
.venv/bin/python studies/lbtrading/event_capture.py YOUR_EVENT_TICKER data/game --samples 90
.venv/bin/python studies/lbtrading/event_replay.py data/game --output data/game-report
```

Recording saves the plan, event, both fee records, ordinary capture files and
collection summary. A failed lookup leaves a failure report. Recording uses
[Kalshi event metadata](https://docs.kalshi.com/api-reference/events/get-event),
[public prints](https://docs.kalshi.com/api-reference/market/get-trades) and
[both sides of each book](https://docs.kalshi.com/getting_started/orderbook_responses).
A game must satisfy the pinned team, ticker and rule checks. Both captures
must share a collection and the same event identities. Replay requires
pre-capture fee records at most an hour old through the last attempt.

Interrupted runs with valid footers require `--allow-partial`. This writes a
diagnostic over the shared attempt sequences, reports missing and failed
rounds separately and still exits nonzero. One failed book invalidates that
round for both. Completed runs can also contain errors. Check `capture_quality`,
per-case counters, late exclusions and skipped intervals before interpreting
a result. A failed interval or any late print in the following frame skips
that interval's fills. A late publication can still affect earlier results.

## How quotes and fills work

With teams A and B in ticker order, buying A YES or B NO takes the same
direction under ordinary winner settlement. A YES offer is implemented as
a NO bid. Each order waits in its own book. The simulator never reroutes a
trade from the other book. It estimates A's probability as the average of
the A midpoint and one minus the B midpoint.

| Mode | Rule |
| --- | --- |
| `join` | Join best prices as a benchmark without an edge check |
| `independent` | Skew each book using only its own YES quantity minus NO quantity |
| `shared` | Skew each book by half its net position difference from the other book |
| `offers` | Use shared inventory and keep only YES offers |
| `short_queue` | For each direction keep the highest shared bid, breaking ties by least queue ahead, then ticker |
| `reduce_shared` | Once net exposure reaches two at a decision, only quote shared prices that reduce risk until flat |
| `reduce_join` | Same pause, joining the best passive prices to reduce risk |

All seven policies reserve cash, gross size and exposure across both books.
The four-contract cap covers every simultaneous fill in the same direction.
The two-contract threshold triggers at a decision. Fills between decisions
can overshoot it. During reduction the orders together cannot buy more than
the open imbalance, including fractional remnants. A passive exit can remain
unfilled. Cash starts at $100 per simulation. The gross limit of 80 counts
both legs, with no collateral release. Each ordinary bid is for one contract.

The planner uses a 0.5¢ minimum half spread, 0.25¢ skew per unit, and 0.25¢
minimum estimated edge after fees except when joining. It rounds to cents
and uses the recorded maker rate with the package's $0.0001 cash precision.
Actual charges on fragmented fills can exceed the planning estimate.
The base case assumes strict displayed queues and 250 ms placement latency.
Other cases use price-level queues, one-second latency with doubled queues,
or an extra 0.0175 quadratic fee rate in both planning and accounting.

Decide at the later frame receipt, after both book and trade reads. Skip
pairs whose oldest book request is over two seconds old, missing or crossed
quotes, wide spreads over 30¢ and markets within a minute of closing.
Rebuild queues for each two-second order. Use only the next round's prints
after activation and strictly before expiry, through the earlier next book
request. Gaps over ten seconds suppress fills. There is no cancellation
credit. Polling can miss both fills and queue changes. Improving a bid may
change future flow, an effect this replay cannot identify.

## Interpreting results

Each case saves orders, displayed queue estimates, fill ledger, trade
filters, costs and holdings. Absolute contract-seconds integrate absolute
event exposure from the first to the last common attempt, including open
risk during gaps. Ten-second markouts use the first usable pair requested
at least ten seconds after the fill and received by fifteen seconds. A gap
interrupts measurement. Missing marks stay unknown. The mean weights by
filled quantity. A mark is a midpoint estimate, not executable proceeds.

Winner P&L equals remaining cash plus contracts paying on that winner minus
the original bankroll. These scenarios assume a normal game result. They
exclude cancellation, fair-price and other exceptional resolutions.
`summary.json` contains all cases, input hashes and source fingerprint.
For offline reproduction use the saved input directory and a new destination.

```bash
PYTHONPATH=data/game-report/source .venv/bin/python \
  data/game-report/source/studies/lbtrading/event_replay.py data/game --output data/game-replay
```

## Score a finalized game

Save a fresh [Get Event response](https://docs.kalshi.com/api-reference/events/get-event)
after both markets finalize. Keep it separate from the pre-capture event.
Substitute the same event ticker used during recording. Use a new file for
each download so an inconclusive observation stays available.

```bash
curl --fail --silent --show-error --no-clobber \
  'https://external-api.kalshi.com/trade-api/v2/events/YOUR_EVENT_TICKER?with_nested_markets=true' \
  -o data/game-final.json
PYTHONPATH=src .venv/bin/python studies/lbtrading/event_score.py \
  data/game-report data/game-final.json --output data/game-score.json
```

The scorer checks the event and final payouts, rejects fills at or after
the earlier close, and recomputes cash, fees, inventory and winner payouts
from each fill ledger. It records SHA-256 hashes of the inputs and scorer.
It preserves a partial capture's nonzero status. Any missing case or
inconsistent ledger fails scoring. The break-even credit in cents equals
100 times the net dollar loss divided by total filled contract quantity,
including both legs. Profitable cases require zero credit and cases without
fills have no per-contract estimate. This assumes every filled contract is
eligible. There is no evidence here of any actual incentive or of the
economics of a different venue.

## Pittsburgh vs Tampa Bay, December 12, 2026

Two public Kalshi recordings of `KXNHLGAME-26DEC12PITTB` cover different
minutes of **one** game selected for recent trading activity. The first
five policies were chosen before collection. The two reduction policies
were added after inspecting the partial replay and before inspecting the
repeat. Settlement scoring was added after the outcome was known. These
are exploratory comparisons. All trades attributed to the strategy are
hypothetical. No account or order endpoint was used.

| Recording | Start UTC | Rounds attempted / planned | Usable pairs | Trades after initial round | YES takers |
| --- | --- | ---: | ---: | ---: | ---: |
| Partial | 23:15:29 | 87 / 90 | 84 | 2,960 | 1,860 |
| Repeat | 23:22:01 | 90 / 90 | 17 | 905 | 494 |

Each book in the first recording had three consecutive public read failures
after round 84. The collector stopped with three rounds unattempted. Cause
unknown. All requests in the repeat succeeded, but the last 73 pairs lacked
a side on at least one book. Neither capture reported late exclusions.
The effective quadratic maker rate was 0.0175 on both books.

The [final public event](https://external-api.kalshi.com/trade-api/v2/events/KXNHLGAME-26DEC12PITTB?with_nested_markets=true)
reported Pittsburgh YES at $1 and Tampa Bay YES at $0. Both close times
were 23:25:33 UTC. The repeat still reported active status at 23:25:51
and included a public print after that final close time. No simulated fill
occurred at or beyond the close. Exposure time below extends through the
last attempt, including the tail after the reported close. It describes
the replay's holdings over the observation period.

### Base results

Each exposure column is the integral of absolute net contracts in seconds.
Net is the simulated dollar result at settlement after fees. Credit is the
uniform break-even amount in cents per contract at those same fills.

| Recording | Mode | Contracts | Exposure | Peak | Net ($) | Credit (¢) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Partial | join | 48.67 | 284.6 | 3 | −1.3392 | 2.752 |
| Partial | independent | 54 | 558.8 | 4 | −1.4215 | 2.632 |
| Partial | shared | 54 | 651.2 | 4 | −1.4315 | 2.651 |
| Partial | offers | 18 | 516.5 | 4 | −0.3783 | 2.102 |
| Partial | short_queue | 38 | 707.9 | 4 | −1.4025 | 3.691 |
| Partial | reduce_shared | 43 | 223.8 | 2 | −0.4445 | 1.034 |
| Partial | reduce_join | 45 | 231.1 | 2 | −0.3134 | 0.696 |
| Repeat | join | 11 | 216.2 | 2 | −0.3055 | 2.777 |
| Repeat | independent | 7 | 234.2 | 3 | −0.6977 | 9.967 |
| Repeat | shared | 7 | 234.2 | 3 | −0.6978 | 9.969 |
| Repeat | offers | 2 | 15.2 | 1 | −0.2760 | 13.800 |
| Repeat | short_queue | 7 | 234.2 | 3 | −0.6978 | 9.969 |
| Repeat | reduce_shared | 7 | 222.0 | 2 | −0.5760 | 8.229 |
| Repeat | reduce_join | 7 | 222.0 | 2 | −0.5760 | 8.229 |

All 56 cases lost after fees, including every queue, latency and fee
stress. All 14 base cases lost before fees too. The reduction controls
lowered exposure time relative to shared skew in all eight combinations
of recording and stress. In the base case, joining to reduce cut it by
64.5% on the partial recording and only 5.2% on the repeat. Simply joining
throughout had lower exposure and a smaller loss per contract on the repeat.
Offering YES on both books ended flat in both base runs and still lost money.

The repeat illustrates the timing problem. Pittsburgh's paired midpoint
jumped from 61.25¢ to 85.75¢ between decisions five and six. The shared
maker had just acquired two contracts paying on Tampa Bay. By the time
the pause could trigger, those fills were already in inventory. The shared
maker's mean after-fee markout was −11.38¢ on five of seven contracts,
versus +0.46¢ on all 54 contracts in the partial recording. The latter
ended four contracts exposed to Tampa Bay. A favorable short markout did
not cover the loss at settlement.

The next comparison should fix the rules before collecting independent
games, separate late-game periods, and measure how often quotes disappear
before an exit. Include a smaller entry limit from the first order to test
whether it controls losses incurred before the first pause. Keep the current
demo behavior unchanged.

### Local evidence

The recordings and reports stay under ignored `data/`. Both reports used
replay source fingerprint
`b82f25de084ced25cd5acb8f0324108172a0561d30addc19a38c6d0906b5d964`.
The outcome file `event-pittb-outcome-20261212.json` has SHA-256
`cab8bf3e70192376c4a267bf213f7f6c6f04c8772d1df87d4ec2c2737b04b525`.

| Input directory | Report directory | Score file |
| --- | --- | --- |
| `event-pittb-20261212` | `event-pittb-analysis-first-20261212` | `event-pittb-first-score.json` |
| `event-pittb-20261212-retry` | `event-pittb-analysis-repeat-20261212` | `event-pittb-repeat-score.json` |
