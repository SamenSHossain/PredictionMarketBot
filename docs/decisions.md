# Architecture decisions

Append an entry when a material choice changes. Record its reason, cost, and
the condition for revisiting it. Update [architecture](architecture.md) and the
[README](../README.md) when actual behavior changes. Do not store credentials here.

## ADR-001 — Local Python and the standard library

Accepted 2026-12-08. Keep the first research loop local with no runtime dependencies,
cloud service, database, or paid data subscription. This fits the team's exploratory
budget and makes setup and testing reproducible. It costs concurrency, storage-query
convenience, and mature retry/connection management. Revisit when measured workload
or a specific strategy requires more than local files and bounded HTTP reads.

## ADR-002 — Exact decimal prices at the adapter boundary

Accepted 2026-12-08. Parse prices and sizes with `Decimal` and serialize them as
strings. Derive YES ask as one minus the best NO bid for the current standard binary
Kalshi format. Never replace an absent quote with zero. This prevents binary-float
rounding from creating false spreads. Consumers must parse decimal strings explicitly.
Revisit normalization for a new venue or contract with a different payout structure.

## ADR-003 — Raw observations and versioned JSONL events

Accepted 2026-12-08. Preserve metadata and raw books alongside derived quotes. Each
bounded recording has start, sample/error, and end events, with schema version 1.
Flush each event; do not silently omit failed attempts. Raw data allows corrected
normalization to be replayed. The costs are redundant metadata, disk usage, and the
lack of database indexes. Revisit compression/partitioning after measuring actual
data size. Existing recordings must not be silently reinterpreted after schema changes.

## ADR-004 — Explicit collection limits and no hidden retries

Accepted 2026-12-08. One ticker per run, a maximum attempt count, a minimum pause
between attempts, and explicit error events. This makes workload visible and prevents
an accidentally unlimited collector. A request failure uses up an attempt. Sampling
drifts with request latency and is unsuitable for live market making. Revisit with
streaming data and exchange-specific rate-limit handling when the strategy needs it.

## ADR-005 — Offline replay reports observations, not profit

Accepted 2026-12-08. Replay never reads `.env` or accesses the network, and recomputes
quotes from raw data. It validates identity, ordering, and completion and flags book
quality issues. No assumed fills or P&L. Quotes alone do not prove that a resting
order would have executed. Revisit when an explicit, documented execution simulation
can incorporate queue/fill assumptions, fees, inventory, and settlement.

## ADR-006 — Keep venue, research, strategy, and execution separate

Accepted 2026-12-08. Connectivity stays in `market_data.py`; recording/replay stays
in `research.py`; the CLI orchestrates. Strategy and execution are future modules.
The current record schema remains Kalshi-specific. Avoid a speculative universal
trading abstraction until a second venue supplies concrete requirements. A change
to screened equities or forecasting software will require adapter/schema work, but
can preserve the collection, validation, and offline evaluation approach.

## ADR-007 — Compliance decisions belong to the user

Accepted 2026-12-08. The user will handle local legal and religious review and has
authorized continued research development. Do not label this system Shariah compliant,
or treat no-interest funding, arbitrage, or a change of event topic as approval of
the underlying contracts. Record the user's eventual scope decision when supplied.
This is project context, not an additional software permission gate.

## ADR-008 — Verify offline behavior before relying on exchange access

Accepted 2026-12-08. Tests currently use synthetic observations and mocked HTTP
responses. They cover failure preservation, interrupts, partial/corrupt recordings,
decimal normalization, and replay without credentials. A public production listing
passed a live TLS-verified read test on 2026-12-08 using the existing system CA
bundle. This updates connectivity status only; real data quality remains unverified.
Never equate a read or unit-test success with a profitable or production-ready bot.

Update 2026-12-08: a bounded live two-sided-book recording also completed three
samples and replayed without warnings, with the required simulation metadata.
Another capture exposed one-sided books, which remained missing values rather than
invented quotes. Longer-duration data quality and real execution remain unmeasured.

## ADR-009 — Use configured trust roots for Python TLS

Accepted 2026-12-08. The installed Python could not locate default CA certificates,
while the existing system bundle verified the public endpoint successfully. Use the
standard `SSL_CERT_FILE` setting, supported by `.env`, rather than adding a platform
path to application code or disabling TLS verification. Certificate errors now name
the corrective setting. Revisit packaging if this becomes a common setup problem.

## ADR-010 — Explicit point-in-time forecasts and conservative fee assumptions

Accepted 2026-12-08. Forecasts have an explicit ticker, source, and timezone-aware
availability time. Select only the newest forecast available at an observation,
and reject stale inputs. Support externally estimated YES probabilities and a
continuous normal-threshold baseline with explicit mean, outcome standard deviation,
threshold, and direction. Do not infer contract semantics from its title.

The pure strategy compares buying YES and NO against a configurable minimum edge,
including slippage and an aggregate fee estimate. Research defaults use the general
0.07 taker rate, multiplier 1, and conservative cent rounding of total cost. The
[current published schedule](https://kalshi.com/docs/kalshi-fee-schedule.pdf) has
series-specific exceptions and centicent rounding text alongside cent-rounded tables;
these defaults are explicit research assumptions, not an exact billing implementation.
Normal probabilities use standard-library erfc; money and fees use Decimal.
Revisit the model for discrete/rounded settlement, and rates/rounding for each series.

## ADR-011 — One-entry next-observation simulation before maker fills

Accepted 2026-12-08. Add a cash-limited taker-entry baseline with at most one fill,
held to settlement. Signals cannot fill on the observation that generated them.
Use the immediately following attempt, a bounded gap, a limit price, forecast-age
checks, displayed whole-contract capacity, fees, and the minimum edge. Recheck
unit economics after sizing. Skip inactive/closed markets and unsupported notional.

The cost is deliberately limited strategy coverage: no maker queue, repeated entries,
exits, or actual settlement labels. Reports show expected value and both possible
settlement cases, with no claim of realized profit. This makes accounting assumptions
inspectable before introducing a more ambitious market-making simulator. Store input
hashes and full policy in each report. Revisit after independent timestamped forecasts
and resolution data are available. Existing replay behavior remains observation-only.

## ADR-012 — Demo-only signing and optional maintained cryptography

Accepted 2026-12-08. Add cryptography as an execution extra; keep offline research
dependency-free. Require owned private PEM files, reject symlinks and permissive
access, support RSA-PSS SHA-256 and Ed25519, and exclude credentials from repr/logs.
Exact HTTPS demo endpoints and request routes are allowlisted. Never follow
authenticated redirects, inherit environment proxies, disable TLS verification,
or retry writes. Use current V2 writes and current portfolio reads. The cost is
POSIX-only execution and no proxy support. Revisit those constraints explicitly
before adding a different platform or transport; never relax host checks silently.

## ADR-013 — Journal before submit; preserve uncertainty through restart

Accepted 2026-12-08. A private SQLite journal with full synchronous commits records
each UUID and risk reservation before sending. Serialize commands with flock and
bind the journal to endpoint/key identity. Unknown submissions and cancel races
block new placement until reconciled. Missing API records do not prove rejection.
Cancellation remains available without successful fill reads and affects only
owned orders. Costs include conservative reservations, operator investigation for
persistently unknown orders, and one-journal-per-demo-account coordination.

## ADR-014 — Small demo limits and one-cycle strategy integration

Accepted 2026-12-08. Default to one-contract post-only orders with broker-side
expiry, self-trade prevention, and cancel-on-pause. Add independent order, inventory,
exposure, activity-budget, cash, and placement-rate checks. Account for remote
positions/orders and local lagging acknowledgements conservatively; never reset
reservations just because a process restarted. A persistent local stop blocks new
orders while allowing cancellations. The $0.10 fee allowance is an assumption,
not a universal guarantee; execution remains demo-only.

The forecast bridge submits at most one IOC entry per invocation. Require
point-in-time forecasts, fresh local observations, and a deadline checked after
preflight. This is a concrete execution baseline with limited strategy coverage;
continuous two-sided market making and production execution remain future work.

Validation update 2026-12-08: the one-contract $0.01 post-only demo lifecycle passed
on `feat/demo-order-lifecycle` using the existing adapter: accepted, resting,
cancellation acknowledged, and final canceled state reconciled with no fill or
remaining quantity. This verifies placement/cancellation and the no-fill recovery
path, not the actual exchange-fill path or strategy performance. No implementation
change was needed for this test.

## ADR-015 — A transparent inventory-aware quoting baseline

Accepted 2026-12-08. Add two-sided whole-cent quotes around a smoothed external-book
microprice, optionally replaced by a point-in-time independent probability. Remove
own resting size before computing the book estimate. Widen for movement and fees,
pause on discontinuities, shift the reservation price against inventory, and suppress
the risk-increasing leg at the inventory cap. The book model is not independent
evidence of fair value or profitability. Keep model calculations pure and explainable.
Revisit reference selection and parameters using measured post-fill adverse moves.

## ADR-016 — Finite quote sessions, one writer, and explicit cleanup

Accepted 2026-12-08. Hold one execution-journal lease across a bounded maker session,
with same-thread nested calls reusing the existing connection. Keep unchanged quotes;
cancel and reconcile changed quotes before replacement. Place sequential post-only
legs under the existing caps and a short plan deadline. Preserve uncertain writes,
always attempt owned-order cleanup, and persist a stop if final orders/fills/inventory
cannot be reconciled. Stop-marker writes remain independent of the writer lease.

Confirmed terminal orders are skipped only when their stored fills sum to the
confirmed filled count; incomplete ledgers continue reconciliation. Log plans,
snapshot paths, orders, fees, and account state locally. Cash change is not labeled
strategy P&L. Costs are conservative inventory accounting, REST latency, a limited
session budget, and sequential rather than atomic quote placement.

## ADR-017 — Accept real decimal-strike tickers without accepting URL controls

Accepted 2026-12-08. Live discovery returned a weather ticker containing a decimal
point. Permit dots after an initial alphanumeric character in identifiers and the
single-segment route patterns. Continue rejecting slashes, percent escapes, query
strings, fragments, header delimiters, and dot-only path components. Preserve the
exact demo-host allowlist. A regression test covers the discovered ticker shape.

Validation update 2026-12-08: the bounded maker completed three real demo cycles,
submitted a YES bid/ask pair, retained unchanged quotes, canceled both on exit,
and reconciled flat inventory with unchanged $100 demo cash. No fills occurred.
The report path and exact quote prices are recorded in [market-making.md](market-making.md).

## ADR-018 — Public production capture without production credentials

Accepted 2026-12-08. Keep authenticated execution demo-only while explicitly capturing
production books and public trades with a separate GET-only command. This needs no
new key, deposit, or environment switch. Preserve request-start/book-start/response
times, raw responses, bounded pagination, ID deduplication, late exclusions, and
failure events. Never simulate fills using a partial pagination result. Trade windows
end before the book request, avoiding the use of a subsequently observed book to
generate earlier quotes. Local timestamps do not make these reads atomic.

Costs: REST latency, publication delays, missed microstructure, repeated metadata,
and conservative treatment of gaps/late prints. Revisit streaming when longer
captures show that these omissions prevent useful evaluation. WebSocket production
authentication can then be introduced as read-only infrastructure, separately from
the demo execution adapter.

## ADR-019 — Explicit maker queue simulation before funding

Accepted 2026-12-08. Reuse the actual pure quote planner with simulated inventory.
Activate after one second, expire after 30 seconds, preserve unchanged queues, put
all displayed better/equal bids ahead, and reduce queues only with correctly directed
trades reaching our limit. Round multiplied queue estimates upward to .01 contracts.
Ignore cancellation credit, block trades, pre-activation prints and uncertain gaps.
Retain fully funded YES/NO holdings with cash and gross-size limits. Assume configurable
maker fees and round each partial fill debit up to $0.0001 without rebates; the quote
planner keeps its more conservative cent-rounded estimate. These are research
assumptions rather than a billing implementation or a guaranteed lower bound on fills.

Reports retain policies, input hash, skip reasons, fill ledger, fees, markouts and
settlement scenarios. Zero fills explicitly mean insufficient performance evidence.
Costs: unknown queue arrivals during latency, counterfactual market impact, skipped
adverse fills in gaps, no collateral netting, no liquidation, and no resolution labels.
Revisit using longer held-out periods and event-level data; do not tune on the same
capture then present that capture as independent evidence.

## ADR-020 — Strategy controls and chronological evaluation

Accepted 2026-12-09. Compare the actual planner against cash, fixed-midpoint and
best-book controls, plus a tighter adaptive candidate. Keep joining research-only.
Add an explicit midpoint reference without changing the demo default. Use one
simulator and independent bankrolls for each case. Split captures into development
and evaluation periods starting flat; validate the entire input and preserve hashes,
ledgers, drawdown and markouts. Declare latency/queue/fee stresses in strict tracked
JSON. Save settings/source hash before discovery; source changes during collection
prevent a claim of stable prospective results.

No automatic winner or trading authorization is produced. Sample/duration/fill/
markout thresholds screen evidence, not statistical significance. Costs: repeated
replay work, activity-biased selection, no portfolio netting and correlated frames.
Revisit confidence estimation after collecting enough independent markets/days.

Validation update 2026-12-09: two 120-frame public captures completed with no request
errors, producing 1,093 trades on one market and none on the other. Sixty configured
comparisons and sixty retrospective zero-maker-fee comparisons found insufficient
evidence; the tighter candidate lost in the later active-market period. Exact
settings/results are in [the research note](results/research-2026-12-09.md). Capture hashes
now cover bytes actually consumed and comparisons reject input mutation. The
experiment gross paper cap was raised from ten to 100 after this run so thirty
whole-contract fills are reachable; the original run's cap remains in its plan.

## ADR-021 — Shared local commands and offline CI

Accepted 2026-12-09. Add Makefile setup/check/example/research commands and an installed
CLI. Configure pinned GitHub Actions for offline tests and a synthetic comparison
on macOS/Linux and Python 3.11/3.14, with read-only permissions and no credentials.
Document teammate setup and short imperative commit subjects. Hosted matrix success
remains unverified until Actions runs pass. Revisit containers or cloud collection
when measured workloads or reproducibility require them.

## ADR-022 — Record selected markets in the same collection rounds

Accepted 2026-12-09. The first two-market experiment found the second market quiet
after waiting for the entire first capture. Visit every selected market each round
with sequential GETs and a pause after the round. Keep independent files, watermarks,
duplicate ledgers and three-error budgets. Continue healthy markets if one stops;
finish every open capture on normal interruption. Preserve quiet data rather than
substituting a more favorable market. Add group identifiers and activity summaries
as optional version-1 fields, keeping old captures and single-market commands readable.

Comparison excludes only inputs without enough frames for two periods, lists each
exclusion and its hash, and still processes healthy inputs. If all are excluded,
write the reasons and fail without a success summary. This prevents one unavailable
market from hiding useful data while preserving failure evidence for reviewers.

Costs: requests are still non-atomic, one slow request delays others, and repeated
metadata/trade pagination adds to the sampling period. Discovery activity is still
not a guarantee of sustained liquidity. Revisit streaming or bounded concurrent
reads if measured delays prevent useful evaluation. This closes the current branch's
collection/research workflow; further pricing hypotheses should use a separate PR.

Validation update 2026-12-09: the bounded live follow-up completed thirty frames on
each of two markets, recording 551 trades with no request errors or late exclusions.
All sixty comparisons completed; none met the evidence screen. The local suite passes
136 tests. See [the research note](results/research-2026-12-09.md) for the local artifact path.

## ADR-023 — Compare queue assumptions and bound markout timing

Accepted 2026-12-09. Retain the original strict queue as default and add a price-level
alternative that debits a known better level only when a trade prints at that exact
price. A later print reaching our bid clears remaining ahead volume before filling.
Use complementary outcome prices for NO. Never credit cancellations or future books.
Expose both assumptions in tracked queue experiments rather than claiming either
reconstructs the exchange queue. Reports identify simulation version 2.

Ten-second post-fill marks must arrive within five additional seconds and cannot
cross recorded gaps. Missing/late/gap-affected marks stay null with explicit counts.
Costs: fewer usable marks, continued unknown order arrivals, and sensitivity to
sampling. Revisit with event-level data and independently measured latency.

## ADR-024 — Explicit allowance for fully reducing inventory

Accepted 2026-12-09. Add zero-default `inventory_edge_relief` to the actual quote
planner. Scale the bounded allowance with inventory, apply it only when the entire
order reduces an existing position, and report the resulting required edge. Keep
entry, passive-price, market and inventory guards. Research can measure the tradeoff
between time holding risk and giving up expected entry value; demo defaults do not
change. Record inventory-seconds and time at the inventory cap in every simulation.

Exclude prints delivered in the next trade window whose execution time overlaps
the prior book response. Their quote/cancel state is ambiguous, and replaying them
after that decision can reverse exposure timestamps. Count exclusions explicitly
and fail the clean-data screen. This sacrifices observations and may omit adverse
fills; it does not establish a conservative lower bound on strategy losses.

## ADR-025 — Explicit recorded fees with availability checks

Accepted 2026-12-09. Add optional recorded-fee experiments that resolve market to
event to series using public metadata. Respect paired event overrides and preserve
raw responses before recording. Recognize published quadratic maker-fee categories;
reject flat/unknown/partial configurations. Require fee records to be available before
the evaluated period and fresh through its end. Pricing and accounting use the same
rate/multiplier, with experiment stresses applied afterward. Hash the fee file and
record provenance. Preserve assumed mode for old captures without earlier metadata.

The model rounds the trade fee to six decimals, then rounds the cash debit to the
configured balance precision. It still omits accumulator refunds, scheduled changes
and venue-specific exceptions outside the captured metadata. Revisit against actual
demo fill ledgers before claiming exact billing or enabling funded execution.

## ADR-026 — Disjoint later windows and explicit consistency counts

Accepted 2026-12-09. Allow one to ten later evaluation windows while retaining the
earlier development period. Cover each later frame exactly once, restart positions
and planner state per window, and preserve full-capture validation. Summarize traded
wins/losses, missing values and no-fill periods separately. Do not pool bankrolls,
select parameters or claim statistical independence from adjacent market periods.
Costs: less data and more cold starts per window. Revisit confidence estimation
using independent events/days once those datasets exist.

## ADR-027 — A persistent simulated loss stop that permits reduction

Accepted 2026-12-09. Add disabled-by-default `loss_stop` to paper execution. Trigger
on a sampled midpoint loss from starting cash, retain the stop through recovery,
withdraw risk-increasing legs and permit only fully reducing orders afterward.
Record trigger and suppression counts. Do not describe this as liquidation or a
guaranteed loss cap: open inventory and unsampled moves can produce larger losses.
This remains an offline policy; authenticated demo behavior is unchanged.

## ADR-028 — Report a separate depth-limited exit valuation

Accepted 2026-12-09. Keep midpoint marks, but also estimate exiting funded holdings
through final YES/NO bid depth with explicit taker-rate assumptions. Walk best prices
first, preserve unsold quantities, reject closed/crossed/zero-price exits, and leave
total exit P&L unknown when depth is insufficient. Reuse a common six-decimal fee
then balance-alignment calculation without accumulator refunds. This is a hypothetical
diagnostic, not execution or guaranteed proceeds. Costs include unknown depth survival,
per-counterparty rounding and potentially inferior forced exits versus paired payouts.

## ADR-029 — Resize simulated stopped exits after partial fills

Accepted 2026-12-09. A stopped account may hold less than one contract after a partial
fill. In paper execution, resize the reducing leg to the lesser of its planned size
and the remaining net position; preserve price and fee/risk accounting. This permits
a partial exit without opening the opposite exposure. Keep authenticated demo sizing
unchanged and report fractional exit-quote counts. This supersedes the whole-order
restriction in ADR-027 for the simulator only.

Validation includes a same-price replacement race: an old whole-contract ask cannot
remain active when the stopped exit plan shrinks to a partial position. Replace an
order whenever its remaining quantity exceeds the desired quantity, even if price
is unchanged. Retain smaller safe partial orders to preserve queue priority.

## ADR-030 — Preserve known cash and matched-pair value without quotes

Accepted 2026-12-09. A missing final midpoint does not make flat cash or equal YES/NO
holdings unvalued. Mark equal holdings as cash plus their fixed $1 pair payout; retain
unknown midpoint value for unmatched exposure. This is a valuation identity, not
immediate collateral redemption or an available book exit. Post-trade price checks
still require an actual timely midpoint observation.

## ADR-031 — Reuse point-in-time forecasts in maker backtests

Accepted 2026-12-09. Connect existing forecast files to offline adaptive quotes.
Require ticker identity, newest-available selection and explicit freshness, with no
market-price fallback when a file was supplied. Cap order expiry at forecast expiry,
so a stale prediction cannot fill between observations. Reject forecast files on
controls that would ignore them. Store per-observation selection and the loaded-byte
SHA-256; share bounded loading/hashing with paper and demo. This validates causal
plumbing, not a forecast's authenticity or predictive accuracy.

## ADR-032 — Archive the implementation and freeze caller settings

Accepted 2026-12-09. A hash alone cannot recover code that changed before a commit.
Save all package Python files alongside each experiment/comparison, with per-file
hashes and interpreter/platform details. Fingerprint the canonical hash manifest,
check it against the saved implementation ID, and reject source symlinks. Do not
copy credentials, environments or account data. Deep-copy configuration before
validation/use so caller mutations cannot alter an active plan. A separate-process
test replays a comparison using only the archived package and verifies matching
source IDs/results. Earlier hash-only reports retain their original limitations.

## ADR-033 — Keep external strategy studies outside the package

Accepted 2026-12-10. Worked answers to LB Trading's three public challenges, a gauge
of its published statistics and a public-tape study live in `studies/lbtrading/`, with
tests in `tests/test_lbtrading_*.py`. They are standard-library scripts that the bot
does not import, so the package stays Kalshi-only (ADR-006) and experiment archives
(ADR-032) still contain exactly the code that produced a result. The study reads
public, keyless endpoints of Kalshi and Polymarket and public files from lbtrading.com;
it sends no orders and no credentials. Its Polymarket parsing is a research reference
for exact matching, not a second venue adapter. Costs: a small public GET helper is
duplicated, the pinned team and rule-text reference must be re-audited whenever either
venue rewords its rules, and study results are not covered by experiment archives.
Move a model into the package only together with an experiment that uses it through
the existing forecast or quote interfaces. See [the research note](results/research-2026-12-10.md).

## ADR-034 — Measure reported round-trip exits before adopting them

Accepted 2026-12-11. A mechanism reported to us second-hand (buy a small lot, at once
rest a sell limit a set threshold away, and the mirror image) is studied in
`studies/lbtrading/round_trips.py` and is not added to the maker. The study holds the
fee and completion arithmetic, `exit_order` (the threshold as a floor under the
fair-value quote, released once fair value has moved a set distance against the entry),
a replay of complete public tapes under explicit queue assumptions for the exit (first
in the queue, a stated number of contracts ahead with no credit for cancellations, and
last in the queue), and a measurement of how far past each exit price the market first
traded. On 48 settled Ether and Solana 15-minute markets a fixed exit one, two or five
cents from every maker fill between 10¢ and 90¢ lost money under each assumption and
each setting of the replay; outside that band a one-cent exit could not be told from
zero. On ten Bitcoin markets, which traded far more contracts, the result of the
one-cent exit turned on its place in the queue. First in its queue, each trip alone, it
could not be told from zero at the default settings (-0.09¢, -0.44 to +0.23) and lost
with entries of up to 1,000 contracts or a one-second delay. With entries of up to 10
contracts and the exit already first in its queue when the entry filled it made +0.48¢
(+0.33 to +0.60), and still +0.38¢ and +0.32¢ when that order was credited only with
prints from 0.05 or 0.1 seconds after the fill: the replay's most generous case, picked
after the single settings had been seen. For all entries together, with 100 contracts
ahead no setting showed a gain that could be told from zero, and from 1,000 contracts
back the exit lost under every setting (-0.66¢ to -2.11¢). Books read after the sampled
windows held a median of 6,300 contracts at the best Bitcoin price, behind which the
replay gives -1.38¢ (-2.20 to -0.62). So for all entries the replay showed a gain only
from a place at the front of the queue, which the rule does not provide; maker buys
alone, in a sample where six of ten markets resolved YES, also showed one with up to 100
contracts ahead. Outside 10¢ to 90¢ the Bitcoin rows were positive (+0.2¢ for a one-cent
exit, +0.7¢ for five cents) in a sample where no market turned after trading beyond 90¢
or below 10¢: a rare loss that ten windows did not contain, and so no evidence of an
edge. On the 25 other 15-minute series of the same contract (19 point-fixed series:
metals, energy, currencies, Treasury yields and the S&P 500; and six more coins), read
the same day with groups, settings and a rule for the place of a new exit in its queue
written down before their tapes were replayed, the one-cent exit lost in every series at
that place under each of three settings, and at the default settings at the front of the
queue as well; no exit row between 10¢ and 90¢ lay above zero at settlement. At the
default settings the least loss was XRP's, -0.48¢ first in its queue (-1.13 to -0.02).
The package's maker therefore keeps quoting around its reference price with inventory
skew ([market-making.md](market-making.md)) and gains no per-fill exit rule. Add an exit
floor to the maker only together with a recorded-book experiment that runs it through
`backtest-maker` and its queue models (ADR-019, ADR-023). For the series that trade on
weekdays, `fetch --listed` (added the same day) lists each series' settled markets of
the period once and draws, in the same seeded order, only windows in which the series
had a market; a series listed in every window gets the windows the plain draw gives it,
and `fetch_meta.json` also records how many markets each series listed. Study files stay
under the git-ignored `data/lbtrading/trips/` (the other series under `trips_other/` and
`trips_coins/`): `trades.csv` (every print of each sampled market, oldest first,
`slot_ts` holding the market's close), `windows.csv` (one row per market with its
result), `fetch_meta.json` and `depth.csv` (top-of-book samples). Costs and limits: a
tape has prints only, with no books and no cancellations; replayed entries are fills
that went to other traders; the sample is one week; and the description of the mechanism
has no published source. See section 6 of [the research note](results/research-2026-12-10.md).

## ADR-035 — Offer a per-fill exit floor in the offline maker only

Accepted 2026-12-11; amended 2026-12-12 (below). Experiment 5 of
[the research note](results/research-2026-12-10.md) runs rule 3 of F, the threshold as a floor
under the exit, through the package's own maker on recorded books, as ADR-034
required. `QuotePolicy` gains `exit_floor` (θ; zero, the default, turns it off) and
`exit_release` (one, the default, never releases); `backtest-maker` takes
`--exit-floor` and `--exit-release`, and `research-compare` profiles may set both.
The rule is the pure function `exit_floor` beside the planner. The open (unpaired)
simulated buys of one outcome, oldest first, price the leg that buys the other
outcome. A buy whose outcome's fair value, the plan's reference, is more than the
release distance below its price is released, a test repeated every round; with a
released buy the leg keeps the planner's price. Otherwise the leg keeps the planner's
price when it already lies θ beyond the cheapest open buy, moves to that floor in its
place among the legs, or is dropped, the buys held, when no price above zero is
left. The floor price is rounded down to the cent, so a buy off the cent grid gets an
exit up to 0.9¢ further away; the recorded 15-minute crypto books showed sub-penny
prices only below 10¢ and above 90¢. The leg then closes only the buys its price
clears, released ones oldest first and the others cheapest first, and its quantity is
cut to what they hold, so no exit the floor priced sells a buy inside its floor. Any
other fill closes the oldest buys of the other outcome first. The backtester reports the
closed trips with their profit per contract after both fees (a YES and NO pair locks it
whatever the result), completion (closed entry contracts over all entry contracts), the
buys still open, and the number of planning rounds in which the exit leg kept the
planner's price, moved to the floor, was released or was dropped, and in which its
quantity was cut. A close by an order the floor never priced, such as a buy opened and
closed between two planning rounds, is reported as `unchecked` and can lock less than
the floor. Every fill also records the contracts the book displayed at or better than
its order's price when the order was placed (and the modelled queue, that size times the
queue multiplier rounded up, level by level under the price-level model) and how long
the order rested after it became live; `queue_at_fill` summarises the displayed size:
the place in the queue that the Bitcoin result of section 6 turns on. With the floor
off, every figure that existed before is unchanged, so the simulation keeps the label
`maker_rest_trade_queue_v2`; tests pin those figures against the code before the floor.
The demo runner refuses a floor because it does not pair its fills into open buys. The
experiment's two study files import the package, the only studies that do (an exception
to the standard-library rule of ADR-033; the package still imports no study):
`window_capture.py` records consecutive windows of the 15-minute crypto series with
`collect_markets`, the code behind `collect-live`, through a client that paces by the
venue's rate headers, and `exit_compare.py` runs the comparison and saves the same
markets' complete tapes for `round_trips.py report`. Costs: one more option whose
default must stay off, per-fill bookkeeping in every report, and a recording client that
only the study uses.

Amended 2026-12-12 after an adversarial review of the first version. That version
priced the exit for the cheapest open buy but left the leg at the planner's quantity,
so a fill larger than that buy, such as one closing a fractional remnant, also closed
older and dearer buys at the same price, inside their floors, and was still counted as
a floor or quote exit. In the reviewer's run on 40 synthetic markets with fractional
prints under the four queue conditions, 87 of the 653 trips of the `join_floor` case
closed inside the floor this way, as did 11 of 169 in `floor`, 2 of 180 in
`floor_release_5c` and 54 of 810 in `join_floor_release_5c`; on the same markets the
corrected code closes none inside the floor. On the first 15 recordings the reviewer
found none under the default cap of 10 gross contracts; with the cap lifted, 8 trips
closed inside the floor this way and 20 more by closes the floor never priced. The leg
is now cut and paired as above,
and the backtester raises an error if a floor exit ever fills beyond its buys. Closes
the floor never priced were reported as `quote` and are now `unchecked`. In the
comparison on 48 recorded markets (section 7 of the note) 55 trips, of one contract
each, all in the two join cases with a floor and counted over the four queue
conditions, were closed this way for less than the floor, at prices off the cent grid,
in 13 markets; one of them lies between 10 and 90 cents. The report
key `exit_legs_by_basis` became `exit_rounds_by_basis`, with `exit_rounds_capped`
beside it; fills gained `displayed_ahead_at_placement`, because
`queue_ahead_at_placement` already includes the queue multiplier; and
`seconds_resting` now starts when the order becomes live rather than when it was
placed. In `exit_compare.py` every condition now runs with simulation limits that
cannot bind, 10,000 gross contracts and a $10,000 bankroll, and each row reports how
often a gross or cash limit refused a quote. The default cap of 10 gross contracts
counts both legs of a closed trip, so it stopped the join cases within minutes and the
comparison would have measured when each case reached the cap rather than the exit
rule. This change came after the cases and queue conditions were fixed and after a
reviewer's run on the first recordings, with made-up market results, had reported
contract counts and completion for the nine markets closing 22:15 to 22:45 UTC;
settlement figures under both outcomes for two markets (Solana closing 22:30 and
Bitcoin closing 23:00); for Bitcoin closing 23:00, the skew and floor cases' contract
counts and refused quotes with the cap and without it, and the cash the join case had
left with the cap lifted, which is why the bankroll was raised as well; and the profit
of each trip of a three-contract join run on Ether closing 22:30. From the same
recordings it reported queue medians at fill, exit rounds by basis, planned stops, and
how often the floor priced or released an exit; for the nine markets under the strict
queue, how many fills of the skew, floor, release and join cases lay outside 10 to 90
cents, how many quotes the cap refused, and when the join case last filled in Ether
closing 22:15 and Solana closing 22:30; that on the recordings the two release cases
filled exactly as the skew case; the median depth at the best prices in each series;
and that none of the 362 trips of the `floor`, `join_floor` and `floor_release_5c`
cases under three of the queue conditions, in the 18 captures finished by then, closed
a buy inside its floor. Before that, a check run at 22:24 UTC on the three markets
closing 22:15, under the old limits and before any had settled, printed fill counts and
exit rounds by basis for every case, its data-quality counts and the depth at the best
prices in each series (median and quartiles). At 22:25 a report of its summary, its
lines cut at 250 characters, printed the contract counts and open entries of `floor`
under all four conditions and of `floor_release_2c` under the two price-level ones, from
which their completion follows, and of their trips by basis only the number of contracts
closed on the `quote` basis, without the dollars; its profit fields read zero or n/a.
The check run's saved rows also hold, for each market, case and condition, the midpoint
mark and the trip total in dollars, and the first two rows were read at 00:30 UTC: under
the one-second queues the skew case had closed three trips in the Bitcoin market closing
22:15 for 5 cents in all, with no contract left open, so the 5 cents was already its
settlement result there whichever way the market settled (the midpoint mark read the
same), as in the comparison. The first wording of this entry, "but no profit figure",
missed that read. The cases, queue conditions and pairs are unchanged. The 300-second
span screen was likewise added after a first run on the three one-minute captures of the
22:00 UTC window, which gave no fill in any case. The comparison's outputs changed with
these fixes: its queue figures are the displayed size (`displayed_ahead_opening` and
`_closing`, with the modelled queue beside the displayed one in `fills.csv`); the four
figures of each row (the settlement result per contract and per entry contract, the
trips' cents per closed contract and completion) and, since the second pass below, each
paired difference have a twin for entries between 10 and 90 cents, the band of section
6's headline table; captures are found by name in the recording's own folder, and those
that cannot be read are listed instead of dropped; intervals share their draws per
window count, as `round_trips.py` does; and `tapes` writes temporary files, fails when
it saves no market, and lists the markets it did not save.

The same review corrected `window_capture.py`, after the experiment's windows had
begun to be recorded; none of them was recorded with these corrections. The file was
first committed in 10cbc7d, at 22:28 UTC, after the runs that recorded the windows
closing 22:00 to 00:00 had started. Those windows came from the uncommitted working
copy as it stood at 21:58 (closing 22:00 and 22:15) and, with more retries in its
client and transient errors counted apart, from 22:08 (22:30 to 00:00). Neither state
waited, as 10cbc7d does, for a close less than `--min-left` away before looking for
markets, so the run started at 22:14:41 began the 22:30 window with Solana alone. The
windows closing 00:15 to 02:00 came from a frozen copy of 8554768, whose recorder is
that of 10cbc7d. `capture.py`, which writes the captures, has been unchanged since
2026-12-09. The corrected recorder's journal now has a line for every window a run
attempts. A window with nothing to record,
because no market was listed, the markets were found too close to their stop time,
or the lookups ran past the close, gets a line marked `skipped`, and `--windows`
counts it, so a run ends at a time fixed by its start; lines written before have no
`skipped` key, which reads as false. Each line's request counts now include the
window's lookups, and its `lowest_remaining` is the window's own rather than the
run's. The period, and its stretch after slow windows, is held to 24 seconds, inside
the backtester's 30-second gap limit; options are checked before any wait or lookup;
a rate header that is not a finite number is ignored; and SIGTERM, which `timeout`
sends, takes the Ctrl-C path, so open captures get their footers, and the run exits
with status 130.

A second pass of that review, made while the last windows were being recorded, found
three more faults in the recorder; they were fixed in the working copy while the
frozen copy at commit 8554768 went on recording. A window that went by while the
previous window's lookups or rounds ran got no line, so a run could end later than its
start fixed; such a window now gets a line marked `skipped`, with zero requests, that
counts toward `--windows` and toward the eight empty windows that end a run.
`--min-left` was accepted below 900 seconds. In the regular schedule a lookup starts at
least 3 seconds after a close, so the new window's markets have at most 897 seconds
left at its first try and at most 882 at its last, 15 seconds later: a value above 897
left such lookups nothing to find and made the recorder sleep through every other
window without a line, and one above 882 could miss a market the listing showed late.
It must now stay under 870. A Ctrl-C inside a request counted the round it cut short
as done and its time as busy; such a round is now neither. In the experiment's
recording no window went by without a line, `--min-left` kept its default of 60
seconds, and no line was ended by a Ctrl-C. The abandoned first run at 22:00 UTC, kept
in its own folder, was stopped inside its fifth round and reports five rounds done
where four were complete.

The same pass corrected `exit_compare.py`. A run the backtester stops with an error
now names its market, capture, case and condition; `tapes` now lists a missing or
unreadable capture as excluded rather than skipped when its market has a readable
capture that the screen left out as too short, as it already did when the screen kept
the market, and its no-market error counts the excluded entries as well as the skipped
ones; and the paired differences gained their twin for entries between 10 and 90
cents, before any comparison was run on the full recording. The list above of what was
seen before the limits changed was corrected too: it had named the first three
windows, where the nine markets close 22:15 to 22:45, and had left out everything
after the settlement figures. The last reviews of the write-up found more that this list
had left out, none of it a profit figure, and found that it had overstated what the
22:25 report showed; both are now corrected. They also found that the rows read at 00:30
had shown no contract left open, so that the 5 cents was already that run's settlement
result, as now stated above.

Result, 2026-12-12: section 7 of the note reports the first comparison, on the 48
markets of the 16 windows closing 22:15 to 02:00 UTC. The floor could not be told from
the inventory-skew exit under any queue condition; with quotes at the best bid and ask
it lost about half a dollar a market less than the same quotes without it, and neither
case made money. Replayed on the same markets, the blind exit of section 6 lost too at
the places in the queue where most of the maker's exits stood, and no case of the maker
beat it by a margin these markets can show. The option stays off by default.

## ADR-036 — Apply section 6's exit to a frozen sample of every other Kalshi series

Accepted 2026-12-12. Experiment 6 replays section 6's micro round trip (a resting exit
a set distance from every maker fill, `round_trips.replay`) on complete public tapes of
a sample of Kalshi's other series, in `studies/lbtrading/all_markets.py`, with each
market's maker fee. The rule was frozen in `studies/lbtrading/all_markets_rule.json`
(SHA-256 `92ed5dcd6e96742a41f84b3deeeef578c80b9594f01b54f3c83c19555a6c81da`) before any
tape of a drawn market or any book of a drawn series was read. It came after two
reviews of an earlier draft. The mechanics review moved the period 48 hours before the
listing, so every market had settled, and asked for complete tapes. The statistics review
found that the draft's design would show false gains:
- ten clusters with unequal weights give a 95% interval wholly above zero in 7% to 74%
  of runs with no edge;
- a market's own close hour splits one event or game across clusters;
- a same-week redraw is not an independent check;
- counting gains against 2.5% of the series read understates chance.

The rule:
- **Period and universe.** Settled markets closing 2026-12-03 18:52:53 to 2026-12-10
  18:52:52 UTC: binary, settled yes or no, traded, on a whole-cent grid, in a listed
  series. The 15-minute series are left out: section 6 replayed them. The listing has
  743,241 markets; 213,930 are kept, in 1,849 series holding 4.29 billion contracts
  (listing SHA-256 `8217d263cfb7e9fb56e06f93cd0b8d0315c8f749fc07410560cbd25c6a068971`).
- **Cluster.** A market's anchored close hour: the hour of the latest close among the
  listed markets of its event, or of its game for Sports. The game is the event ticker
  after the series prefix, shared across series. Clusters are resampled jointly across
  all strata.
- **Strata.** A series is its own stratum when 30 draws proportional to volume are
  expected to reach at least 20 distinct anchored hours: 57 series, 37.2% of the kept
  volume. The review's test, 20 anchored hours, would have admitted 30 series whose
  volume sits in a few hours. The other series are pooled by category. The Sports pool
  (57.6%) and the Climate and Weather pool (0.3%) pass the same test and are read. Nine
  pools (4.9%) are context: point values only.
- **Draw.** In each stratum, 30 draws (10 for context) by systematic sampling with
  chances proportional to anchored-hour volume, in time order, with a seeded random
  start. Each draw takes one market of its hour with chance proportional to volume. A
  market drawn n times stands for n·V/(m·v), so each stratum's weighted volume is its
  volume. The draw reproduces byte for byte: 1,762 markets, `sample.json` SHA-256
  `382301f9c3ad22fb4f69673be027ff1310212a319c002315752d7904595b3340`. That file is under
  the git-ignored `data/exp6/sample/`; the hash commits it.
- **Fetch.** Every print, without the block-trade filter. A tape is saved only when its
  prints add up to the listed volume, block trades included; block trades are then left
  out of it. A tape over 2,000 pages is recorded once and not read again. Strata are
  fetched in a fixed order (series strata by volume, the read pools, then context). No
  reading decides when the fetch stops. A stratum that loses more than 10% of its draws
  is not read. The fee history is saved when each run starts and ends, and the first 60
  drawn events are read for fee overrides.
- **Fees.** Each fill's maker fee is rounded up to $0.0001, the package's billing model
  (ADR-025); a cent per fill is a stress row. `round_trips.replay` and `maker_account`
  gained `fee_quantum`, and 0 leaves them unchanged bit for bit.
- **Places.** At least two book sessions on different UTC days, at least three hours
  apart. Each session takes ten reads of up to five open markets per drawn series, found
  by close time: on 2026-12-12 the listing's `status=open` filter returned no markets. The
  reads use the `tickers=` batch form of `GET /markets`. Section 6's `place_in_queue` sets
  each series' place. Too few books (under 10 rows between 10 and 90 cents, under 3
  markets, or one session) place it last. `places.json` is frozen before any replay.
- **Reading.** The confirmatory cell is a one-cent exit, entries up to 100 contracts, at
  the frozen place, entries between 10 and 90 cents, result at settlement, in cents per
  entry contract. There are 4,000 joint draws of anchored hours, with the 1.25% and 98.75%
  quantiles and a one-sided p-value. A stratum is read only when:
  - at least 20 hours have entries;
  - the Kish effective number of hours is at least 10;
  - no hour holds more than 25%;
  - at least 3 hours lose.

  A lead needs:
  - its lower quantile above zero;
  - that bound to stay above zero without its best hour and with its worst hour counted
    twice;
  - Benjamini-Hochberg at q = 0.10 over the read strata.

  The count of strata with a gain is set against a null from the same draws. The pooled
  row covers all non-15-minute series, with Kish effective numbers. Every other cell is
  exploratory.
- **Confirmation.** Leads are drawn by the same rule in the preceding week (closes
  2026-11-26 18:52:53 to 2026-12-03 18:52:52 UTC). A lead is confirmed only when it is read
  there with a lower quantile above zero and Holm over the leads rejects at 0.025.
- **Null check.** Before any replay, the reading code runs on synthetic results with no
  edge laid on the drawn strata, hours and weights, and the share of runs with a lead is
  recorded.

Files go under the git-ignored `data/exp6/`:
- `universe/`: `series.json`; `chunks/<first>-<last>.jsonl` with the listing's kept
  fields; `scan_meta.json`; `scan_log.jsonl`.
- `sample/`:
  - `sample.json`: the draw, its strata, series and markets in fetch order, each with its
    anchored hour, draws and weight;
  - `tapes/<ticker>.csv`;
  - `fetch_log.jsonl`, `fetch_meta.json`, `events.json`, `fee_changes.jsonl`;
  - `depth.csv` and `books_meta.json`;
  - `places.json`.

Costs and limits:
- About 6,400 trade pages at about 4 seconds each, under a rate budget the egress
  address shares with others.
- One week, and per-stratum readings only.
- Entries are fills that went to other traders, so the replay can only overstate a new
  exit's fills (ADR-034).
- A confirmed lead is a lead for demo-only testing, not a profitability claim.

The implementation and frozen rule are recorded here. A completed experiment-6
reading is not yet included in the research note.

### Amendment, 2026-12-12, before any replay

Recorded before any tape was replayed and before `places.json` was frozen. Nothing of the
replay had been seen, only the fetch's progress and book session 1.

**Null check.** First run 20:38 UTC; rerun 21:26 UTC with the added fields, the first run's
fields identical. 200 runs of each shape, 4,000 draws, on the drawn strata, hours and
weights (sample `382301f9…`):

| No-edge shape | Runs with a lead | Mean leads | Strata read | Read strata with lower quantile above zero | Runs whose count beats the null's 95th |
|---|---|---|---|---|---|
| Normal shocks | 21.5% | 0.255 | 42.1 | 2.1% | 7.0% |
| Rare loss: +0.5 cents 95% of the time, −9.5 cents otherwise | 58.0% | 0.97 | 42.2 | 5.7% | 56.0% |

The reading is anti-conservative.
- With no edge, a run shows a lead 21.5% to 58% of the time, against the 10% that
  Benjamini-Hochberg aims at.
- Under rare losses, the count is no evidence.
- The smallest p-value the draws allow (1/4,001) is reached in 13 of 200 normal runs and
  41 of 200 rare-loss runs, so no threshold on these draws is calibrated.

The rule is not changed. A lead in the period is weak evidence on its own; only
confirmation counts. In the confirmation week, a stratum with no edge has its lower
quantile above zero about 2.1% (normal) to 5.7% (rare loss) of the time, so that is
roughly the confirmation's error rate per lead, above the nominal 1.25%. A micro round
trip earns small gains with rare large losses, the rare-loss shape, which one week of 30
draws a stratum may not see.

**Book session 1.** It ran 2026-12-12 20:19:29 to 20:35:05 UTC with 10 reads and no failed
listing.
- 145 drawn series were listed. 91 had books chosen: 43 of 57 series strata, 29 of 34
  drawn pooled series and 19 of 54 context series.
- The reads covered 391 markets and wrote 3,882 rows.
- 28 market reads had a side empty or crossed.

Session 2 runs on 2026-12-13 UTC, at least three hours after session 1.

**Corrections from the code review.** Four reviewers covered rule fidelity, statistics,
mechanics and tests. Each correction changes only what it says.
- Fees. On the saved history no drawn market is refused, and none of the 60 events read
  names a fee key.
  - Only changes scheduled up to the series listing's read (2026-12-12 18:55:09 UTC)
    count; a later change touched neither the market nor the listing.
  - A change that repeats the fee in force is no change.
  - A change strictly between a market's open and close refuses the market; one at the
    close comes after it.
  - A change without a readable time refuses the market.
  - Empty event values are absent; an event naming only one of type and multiplier refuses
    its market.
- Fetch.
  - A market that failed in two runs is left, whatever the failure; the rule named only a
    volume mismatch.
  - A complete tape that ends exactly at the page cap is saved.
  - A line cut off by a stopped run is skipped, and the next run starts on a new line
    (fetch log, fee history and depth file).
  - Every drawn ticker is checked before any request; all 1,762 pass.
  - `fetch_meta.json` counts the markets left and those still to try.
- Report.
  - A tape on disk counts as saved: it is written whole, after the volume check.
  - A market with no tape that `fetch` would still try is not finished: its stratum is
    incomplete, and the market is not counted lost. Lost means over the page cap, failed in
    two runs, or a refused fee.
  - Frozen places must be among the replayed queues, and a fee history must have been
    saved. The report records whether it ran at the frozen settings.
  - Context strata get point values only, as the rule says. An interval for which no draw
    holds entries is empty.
  - The sensitivities are labelled exploratory ("would pass lead tests"). The 6-hour and
    UTC-day block sensitivities re-read only the primary read set, without the gate, which
    no UTC day could pass.
  - A relative universe path not found from the working directory is read under the
    repository root.
- Places, decided before `places.json` is frozen.
  - Every row of a session that `books_meta.json` records as finished with ten reads enters
    `place_in_queue`, as the rule's "all of a series' rows" says.
  - Rows of a stopped session, and rows that cannot be read, are left out and counted.
  - The two-session test counts only sessions on different UTC days at least three hours
    apart.
  - With the two planned sessions none of this changes anything.
  - From session 2, each chosen market's status is recorded.
- Confirmation (`confirm`).
  - The confirmation week's sample is replayed at the period's `places.json` (the same
    SHA-256). A drawn series that file does not place is placed last, and counted.
  - A lead is confirmed when it is drawn there as the same kind of stratum and read with
    its lower quantile above zero, and Holm over all of the period's leads rejects at
    0.025. A lead not read enters Holm with p = 1.

**Left as it is.** The exit is charged as one fill per valuation time, not one per print. In
the reviewer's example (100 contracts filled at 0.51 by ten prints), at $0.0001 the
confirmatory cell overstates the result by 0.0006 cents per entry contract; at the cent
the overstatement is 0.06 cents. The cent stress therefore understates the fee and is not
a conservative bound.

## ADR-037 — Retain microprice after the reference comparison

Accepted 2026-12-12. Compare the current maker's microprice and midpoint references
in otherwise identical policy pairs, alongside the earlier tighter policy and cash.
Use every available local capture, three later windows, and the existing queue,
latency and fee stresses. Keep the original evidence thresholds and save full input
hashes, policies and archived source through `research-compare`.

This is retrospective research on previously examined recordings. The 800 cases
reuse ten captures from one UTC day. All fail the evidence screen. Midpoint worsens
the current-default mean under each stress. It improves the tighter policy under
normal timing but reverses under slow execution. Retain the microprice default.
The next pricing change needs new events/days recorded after its hypothesis and
settings are fixed. See [the result and reproduction command](results/research-2026-12-12.md).

## ADR-038 — Connect the window model through causal forecast files

Accepted 2026-12-12. Reuse the study's `WindowContract` math in a standalone forecast
exporter. Match one capture's ticker and closing time to explicit fixing schedules,
require the exact already-due fixing observations and a fresh index tick available
at every successful book observation, and require volatility to have been declared
by that decision. Missing inputs fail export. Never fill missing fixings from later
prices. Keep the model outside the installed package and use its existing forecast
interface for offline replay. Record exact input and study-source hashes.

Reference prices and independently estimated volatility can supply information
beyond the contract's own book. Their real predictive value remains unmeasured.
The current recordings lack aligned resolution-index observations. Source freshness,
forecast lifetime and placement latency need separate assumptions. Tests cover
future-data independence, delayed observations, point and averaged fixings, failure
before export, exclusive output creation and a fill through the existing backtester.
See [the schema, example and data requirements](forecasts.md#reference-index-window-forecasts).

## ADR-039 — Evaluate reference forecasts at a fixed horizon and match execution timing

Accepted 2026-12-12. Add an offline window evaluator using the existing forecast
bridge and maker backtester. Score at most one forecast per unique market, selected
by a declared time-to-close horizon before reading its book quality or result. Pair
the model's Brier score and calibration bins with raw midpoint probabilities. Retain
unlabelled markets, missing horizons and invalid inputs explicitly. Keep settlement
labels separate from model inputs and require their availability after final fixing.

Give model and book maker comparisons equal quote lifetimes and latency assumptions.
Report both settlement and hypothetical book-exit P&L with each window's own bankroll.
Freeze the manifest and settings, copy reference inputs, check capture hashes across
passes, and archive package plus study sources. Failed windows preserve artifacts and
return a nonzero CLI status while other windows continue. Counts of closing times
and UTC days expose repeated/correlated samples; summaries remain descriptive.

The runnable synthetic example is also exercised in CI. Real calibration and returns
await aligned, honestly timestamped index data and settlement evidence. Current
Kalshi documentation provides an authenticated CF Benchmarks data path requiring
account entitlement; prospective collection or as-published history is needed to
address receipt timing and revisions. See [evaluation and data access](forecasts.md#reference-index-window-forecasts).

## ADR-040 — Separate published rebate coverage from total program income

Accepted 2026-12-12. Use each venue's lifetime JSON for both the income split and
volume denominator. Leave missing components unknown. Show the gap to daily profit
because the CSV totals can differ and daily residual income cannot identify rebates.
Keep rebates out of simulated fills until venue, tier and eligibility are evidenced.
See [the comparison](results/research-2026-12-12.md#do-lb-tradings-reported-rebates-cover-its-trading-losses).

## ADR-041 — Estimate prior BTC volatility from published fixing pairs

Accepted 2026-12-12. Use a bounded public listing for the preceding seven UTC
days of KXBTC15M openings. Require consistent finalized settlements, compare
adjacent fixings, and scale mean squared fractional moves by the discrete
variance time of two sixty-sample averages. Default to complete weeks. After
the [first observation](results/research-2026-12-12.md#bitcoin-volatility-from-settled-windows),
add explicit exploratory gap handling and corroborate numeric targets against
both the strike and preceding settlement. Report missing closes. No return spans
a gap. Short samples and changing volatility limit the estimate.

Preserve the raw response, receipt and computation times. Verify the estimate
before preparing an ordinary later reference and keep the preparation hash
with the upstream history. Existing version-1 references remain valid. Freeze
bounded evaluator reference inputs before validation and compare the generated
forecast hash with the backtest's loaded bytes. Revisit the volatility estimator
once timestamped index history and held-out calibration results are available.

## ADR-042 — Measure settlement disagreement before considering cross-venue hedges

Accepted 2026-12-12. For challenges 1 and 2 compare all 672 UTC quarter hours
opening December 5–11. The Kalshi side was examined in ADR-041. Before retrieving
Polymarket results for that week, fix the primary measure as the fraction of
validated pairs with opposite outcomes, counting each window once. Show both
directions, days by UTC open, and absolute Kalshi moves of up to 1, (1,5],
(5,10] and over 10 basis points. Also record absolute differences between fractional
moves, missing evidence and the possible range if all unpaired Kalshi observations
agreed or disagreed. Two Polymarket schema probes used the following day.
Never insert these pairs into the equivalence matcher. Separate indices can
disagree, close windows can be correlated, and this retrospective comparison
has no trading prices. Revisit with other weeks and point-in-time prices.

Follow-up fixed after seeing 4 disagreements in 664 pairs, all within 1 basis
point, and before reading either venue for November 28–December 4. Repeat on
the immediately preceding UTC week with the same checks and bins. Use the same
explicit missing-window policy. Report whether disagreements also occur beyond
1 basis point. The cutoff uses final prices and cannot be a live trading signal.

Result, 2026-12-12. The earlier week had only 29 pairs under the original
wording. Preserve this failed coverage check. After inspecting the earlier
outcomes add a separate diagnostic for a second pinned text and legacy
resolution field. Keep it outside primary counts. See [results](results/cross-venue-windows.md).

## ADR-043 — Target Python workers with optional PM2 supervision

Accepted 2026-12-12. Exercise a bounded offline Python job under PM2 in fork
mode with one instance and no automatic restart. Preserve direct Python commands.
Redis Streams become useful when multiple independent consumers share a live
feed. Defer that operational dependency and EC2 deployment until timing,
recovery and storage needs are measured. See [offline replay under PM2](development.md#offline-btc-report-under-pm2).

## ADR-044 — Separate event inventory from removing bids

Accepted 2026-12-12 before the comparison. For challenge 3 add a four-quote
control using event inventory. Compare independent four-quote books, event
inventory with both routes, and event offers alone with zero, half and full
rerouting. All use the same 0.25-cent minimum edge, one-cent half spread,
0.0005 skew, 50% fair probability, 3,000 synthetic arrivals, elasticity 60,
no position cap, seeds 0–11 and identical random draws. YES buyer shares are
50%, 72.8% (the earlier two-market tape share of prints) and 90%. Report
fill counts, modeled edge, worst settlement and peak imbalance, with flat
per-fill cost sensitivities of 0, 0.5 and 1 cent. These illustrate mechanisms.
Actual rerouting, queues, adverse selection and venue costs remain unknown.

Result, 2026-12-12. Event inventory with bids and offers increased fills at
72.8% YES demand. A flat cost of half a cent reversed the ranking by modeled
expected settlement value. Retain both routes for the next recorded-book
comparison and leave the demo unchanged. See [the follow-up](results/research-2026-12-12.md#challenge-3-follow-up-on-inventory-and-routing).

## ADR-045 — Reject ambiguous identifiers in both matching directions

Accepted 2026-12-12. Challenge 2's original slug and numeric-ID aliases could
overwrite one another in input order. A condition ID could also name two
different games without either canonical game key having two candidates.
Track all owners of each alias. Reject ambiguous lookups, repeated primary
IDs and tokens shared across parsed conditions, including on the return path.
An ambiguous numeric alias alone leaves distinct canonical conditions usable.
Impossible calendar dates in audited slots reject that market locally.
Synthetic tests cover both directions and reversed input order. Live game
coverage has not been remeasured after these changes.

## ADR-046 — Replay complementary game books at shared decision times

Accepted 2026-12-12 before paired collection. Among the audited NBA, NHL and NFL
families on one public page of 1,000 prints, select KXNHLGAME-26DEC12PITTB
(59 PIT and 53 TB prints). Its public rules and two-market structure were
checked before this plan. Record 90 rounds two seconds apart with public fee
metadata. Freeze two-second orders at the later recorded frame time. Rebuild
queues each round, use no prints past the next common cutoff and skip gaps.
Use one-contract bids with $100, a gross cap of 80 contracts and at most four
contracts of net event exposure, including all simultaneous same-direction fills.

Compare best-price joining, separate book inventory, shared inventory on both
routes, shared offers only, and the shorter queue at the best shared quote
per economic outcome. Use the mean of the complementary midpoints, 0.5-cent
half spread, 0.25-cent skew per unit, minimum 0.25-cent edge after estimated
maker fee, whole cents and no crossing. Compare strict queues with 250 ms
latency, price-level queues, one-second latency with double queue, and a fee
stress adding 0.0175 to the effective maker rate. Report exposure, fees, fills
and both ordinary winner payouts. No assumptions about cancellation settlement.
This is one activity-selected pilot, with no automatic parameter changes.

Amendment before running any simulated fills. The first collection reached 84
successful rounds on both books, then three public read failures on each.
The strict reader refused the incomplete collection. Preserve it and permit
an explicitly requested diagnostic replay on the common recorded rounds,
including errors and reporting missing rounds. No mark is carried through a
missing final book. Attempt a separate 90-round collection under the same
settings. Keep the two reports separate. Add a 10–15 second after-fee midpoint
markout diagnostic to inspect movement after fills.

## ADR-047 — Test a pause on additional event exposure

Accepted 2026-12-12 after the first partial replay, while recording the repeat
and before inspecting its books or replaying it. Independent and shared skew
each filled 54 contracts and finished four contracts net short Pittsburgh
in the base case. First comparison only. Test two exploratory controls at
two contracts of event exposure, half the existing cap. At a decision with
absolute exposure at or above two, stop new risk until flat. Share a single
reducing quantity across both books. Keep normal shared quotes in one version,
join the best passive price when reducing in the other. Both resume the original
shared policy when flat. Reserve and charge fees as before. A burst can reach
the original four-contract cap before the next decision. Compare absolute
exposure integrated over time, peak and final risk, fills and both ordinary
settlement values under every stress. Lower activity alone is no evidence
of an edge. No demo change.

Result on 2026-12-12. The pause reduced absolute contract-seconds in all
eight comparisons against shared skew, but the base reduction fell from
about 65% in the partial recording to 5% in the complete one. Joining
throughout did better per contract on the repeat. Keep both controls
exploratory. Revisit with independent games and explicit late-game coverage.

## ADR-048 — Score finalized games separately from quote replay

Accepted 2026-12-12 after examining both replays and retrieving the public
Pittsburgh result. Keep the finalized event outside every quote decision.
A separate offline scorer requires a matching audited game, one final winner
and the corresponding $1 and $0 payouts. Reject fills at or after the
earlier close and reconcile cash, fees, exposure and both payouts from
the ledger. Retain the collection quality flags. Report the hypothetical
uniform credit per filled contract needed to cover any loss. Attribute
no incentive income. Exceptional settlements require their own payout model.

All 56 cases lost after fees on this one game. Both base recordings showed
losses before fees in every mode. No strategy promotion. See the
[paired study](event-replay.md) for timing discrepancies and results.

## ADR-049 — Serve local research reports through a read-only dashboard

Accepted 2026-12-12. Start with the paired replay and settlement artifacts.
Use an explicit list of local files and a loopback Python HTTP service. Keep
pending, incomplete and unavailable runs visible. Only display settlement
figures when the score matches the report hash and case totals. Use the same
files as the offline CLI so the dashboard can recover after a process restart.
PM2 supervises a single viewer process with delayed restarts.

The run list requires manual edits and the viewer handles paired replay
reports only. Revisit report indexing when multiple writers need to publish
completed work. Revisit Redis when there is shared mutable state or a live
stream with multiple consumers. EC2 deployment remains a separate decision.

## ADR-050 — Queue offline comparisons on a single host

Accepted 2026-12-12. Add a Python worker and Redis Streams delivery for a
saved capture, using the existing maker comparison. Use a transaction to
bind an idempotent job ID to its input and enqueue it. A stable consumer
and a filesystem lock allow one worker to recover pending deliveries.
Archive reports in separate attempt directories and publish a terminal
result on disk before acknowledgement. Reuse the published record after
an interruption in that window. Other interruptions may replay the same
offline comparison. PM2 supervises only the worker.

Keep Redis loopback with a local append-only file and the evidence on
disk. This first job type fixes the maker experiment configuration.
Terminal state has no automatic retention limit. Revisit storage,
backups and claim fencing before introducing multiple hosts or live feed
consumers. The public capture, strategy, and authenticated demo paths are
separate from this worker.

## ADR-051 — Bind configurable comparisons to input hashes

Accepted 2026-12-12. Let researchers submit one saved capture with an optional
validated experiment JSON and, in recorded-fee mode, one fee JSON. All named
files resolve inside the runtime inputs directory. Preserve the default spec
for jobs submitted before this change. Hash the exact configuration bytes
consumed by validation and check the simulator's capture, implementation and
fee hashes before declaring success. Preserve any report that fails the check
inside its attempt directory.

Expose paged job history and a queue health snapshot through the CLI. Use
Redis scan cursors for browsing rather than maintaining a second index.
A scan page supports filtering and local ordering. It can show duplicates
while the hash changes. Use the filesystem lock to report worker ownership
and pending delivery count to diagnose interrupted work. This keeps the
first operations surface local and avoids a write-enabled web interface.

## ADR-052 — Inspect the worker through the local dashboard

Accepted 2026-12-12. Add an explicitly enabled Jobs page to the loopback
dashboard. Reuse the CLI's queue health and paged scans. Require an existing
namespace bound to the same artifact directory. Return status fields and
relative report locations without serving job files. Keep submission,
worker control and artifact access in the local CLI and filesystem.

Use a short Redis timeout and return an unavailable state if the job view
cannot connect. The file-backed replay view stays independently usable.

## ADR-053 — Verify completed report files offline

Accepted 2026-12-12. Hash the published report files, including the archived
source, as part of completing a job. Write a versioned manifest in the same
attempt directory, and record its SHA-256 in the durable result and Redis
status. The worker publishes success only after the manifest exists.

The verifier compares the local report with its manifest without a Redis
connection. An independently retained manifest hash lets a teammate check
a transferred copy. Skip generated Python bytecode caches. Keep old reports
available with an explicit legacy status when there is no manifest. This
adds a sequential read of the report and keeps backup policy separate.

## ADR-054 — Checkpoint one research queue for portable recovery

Accepted 2026-12-13. With the worker paused under its normal lock, read the
job records and stream entries together in a Redis transaction. Copy
referenced inputs and each recorded job's run files. Record a SHA-256 for
every copied file and verify any existing completed report manifest.
Preserve jobs with published results even when their original inputs have
been removed. Require matching input bytes for jobs still awaiting work.

Restore into a new directory and empty namespace. Check all copied bytes
before making the queue visible. Preserve attempts and restore outstanding
deliveries in order as queued work. The existing result marker handles an
interruption after disk publication and before acknowledgment. Use the same
implementation and configuration for unfinished work. This checkpoint
covers one namespace and needs a separate copy outside the source disk
for disk-loss recovery. Scheduling and retention stay separate.

## ADR-055 — Schedule backups at worker job boundaries

Accepted 2026-12-13. Enable scheduled checkpoints only with an explicit
archive directory. Reuse the worker's existing lock and the manual
checkpoint format. Attempt the first checkpoint at startup and check again
between jobs. A long comparison or backup can delay later work.

Persist the latest attempt alongside the last successful receipt. Record
an attempt before copying so an interrupted worker leaves visible status.
Resume the cadence after restart and retry a failed backup within a minute.
Failure stays separate from job processing. Expose status through the
local CLI and Jobs page without sharing archive paths in the dashboard.
Each successful checkpoint is a full copy. Archive location and retention
remain operator choices.

## ADR-056 — Inventory checkpoint storage before selecting retention candidates

Accepted 2026-12-13. Provide read-only archive inventory and an optional
retention plan. A metadata scan measures logical bytes from manifest files.
Retention verifies their hashes before comparing snapshots. Preserve the
requested newest verified restore points per namespace. Only list an older
checkpoint as a candidate when one newer retained copy contains all of its
listed bytes and original job submissions. Preserve checkpoints with extra
files or failed verification. This protects evidence that may have been
removed from the live runtime. Deletion remains an operator decision.

Keep the saved checkpoint status visible in the Jobs page during Redis
failures. Retain the HTTP unavailable status for the queue and project
only the local checkpoint timing and state.

## ADR-057 — Verify unchanged checkpoints before writing a new copy

Accepted 2026-12-13. Compare the saved queue snapshot and referenced
artifact contents with the current worker state. Skip a scheduled full copy
only if they match and the archive still verifies. Keep the timestamp of
the last full copy and show the new verification time separately. If the
archive has been changed or removed, publish a fresh full copy from the
valid source and preserve the prior evidence. Manual copies remain explicit.
A local synthetic trial with a 32 MiB artifact wrote no duplicate payload,
although the two verification reads took longer than one full copy.

Record attempt directories in checkpoint manifests, including empty ones,
and keep earlier manifests readable. Let operators set a free-space reserve
on scheduled copies. Apply it before and during writes and publish only
after checking free space again. The reserve is optional and cannot prevent
concurrent processes from consuming disk space.

Use a reusable cold-restore drill with synthetic jobs and disposable Redis
instances over private sockets. Stop the source instance and remove its
original path from the drill before verifying recovery. The drill covers
a completed report, an empty interrupted attempt, and a resumed job.

Flush checkpoint and restore files and their directory entries before
reporting success. Publish restored Redis keys only after filesystem
publication and synchronization. Test an injected sync failure and
retain the copied files if it happens after the rename. This does not
change the Redis service's own persistence settings.
Flush newly created destination ancestors as well so a successful copy can
be reached through a newly created archive path. A restore racing with a
new live queue preserves that queue and keeps the copied files for inspection.

Provide an explicit resume preflight before operational restore. Validate
the checkout against saved implementation hashes and the default experiment
configuration used by unfinished jobs. A job with a verified published
result only needs acknowledgement. Keep ordinary restore available for
archiving when the matching checkout is elsewhere.

## ADR-058 — Report checkpoint manifest size and capacity

Accepted 2026-12-13. Report actual manifest bytes per archived copy and the
current reader limit in the archive inventory. Keep the archive data format
and the 16 MiB limit. A local synthetic workload with 200 completed
30-case reports used a 2.0 MB manifest and 95 MB of listed bytes. The full
copy took about three seconds under the worker lock. A large queue with
shared inputs approached the limit more slowly. Monitor completed report
growth as well as the number of queued jobs when sizing a runtime.

## ADR-059 — Flush job attempts before acknowledging deliveries

Accepted 2026-12-13. Synchronize attempt files and directories before
publishing the result marker. Flush the rename and run directory entries
before setting terminal state and acknowledging the Redis delivery. A sync
failure leaves the delivery pending. A restart checks the saved report
manifest, flushes the attempt and marker again, and acknowledges the same
result. A missing marker allows another attempt and preserves prior evidence.
Pending legacy reports remain readable with their original summary. Keep the
existing report and job formats and Redis persistence configuration.
In 30 paired local runs of a synthetic comparison, median job processing
time increased from 28.4 ms to 30.0 ms with these flushes.

## ADR-060 — Reconnect the continuous worker after a Redis outage

Accepted 2026-12-13. Retry Redis connection and timeout errors inside the
continuous worker with a five-second pause, including before initial queue
binding. Keep the worker lock and rebuild the queue and its saved schedule
on reconnect. Persistent configuration and authentication errors still exit
through the normal PM2 supervision path. Keep single-job commands fail-fast.

## ADR-061 — Check Redis append-only persistence on demand

Accepted 2026-12-13. Add an opt-in CLI health check that reads Redis's AOF
configuration and last-write status. Require an existing namespace and exit
nonzero when AOF is disabled, Redis reports a write error, or the status is
unavailable. Keep queue connectivity distinct from AOF status and leave
Redis's sync policy under operator control.

## ADR-064 — Use published NBA Stats Parquet for historical game data

Accepted 2026-12-22. Cache the public SportsDataverse season files and use
DuckDB to export four tables with the original NBA IDs and a provenance and
coverage manifest. This uses a small set of keyless bulk downloads and preserves
source values for auditing. Coverage and timing depend on the published releases,
and lineup reconstruction can contain missing players. Revisit the source when
a study needs play timestamps, corrections, or more recent data.

Record the season type in filtered export manifests. Use the NBA game ID type
to distinguish regular-season and playoff games across all four tables. Keep
play-in games and NBA Cup finals in the combined export.
