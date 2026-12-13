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
settings/results are in [the research note](research-2026-12-09.md). Capture hashes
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
136 tests. See [the research note](research-2026-12-09.md) for the local artifact path.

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
the existing forecast or quote interfaces. See [the research note](research-2026-12-10.md).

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
has no published source. See section 6 of [the research note](research-2026-12-10.md).

## ADR-035 — Offer a per-fill exit floor in the offline maker only

Accepted 2026-12-11; amended 2026-12-12 (below). Experiment 5 of
[the research note](research-2026-12-10.md) runs rule 3 of F, the threshold as a floor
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

See section 8 of [the research note](research-2026-12-10.md).

### Amendment, 2026-12-12, before any replay

Recorded before any tape was replayed and before `places.json` was frozen. Nothing of the
replay had been seen, only the fetch's progress and book session 1.

**Null check.** First run 20:34–20:38 UTC; reruns at 21:29–21:33 and 21:51–21:56 UTC with
added fields, the earlier fields identical each time (a scratch run of the same
null-check code, ending 21:26, gave the second run's bytes). 200 runs of each shape,
4,000 draws, on the drawn strata, hours and weights (sample `382301f9…`):

| No-edge shape | Runs with a lead | Mean leads | Strata read | Read strata with lower quantile above zero | Runs whose count beats the null's 95th |
|---|---|---|---|---|---|
| Normal shocks | 21.5% | 0.255 | 42.1 | 2.1% | 7.0% |
| Rare loss: +0.5 cents 95% of the time, −9.5 cents otherwise | 58.0% | 0.97 | 42.2 | 5.7% | 56.0% |

| No-edge shape | Runs with a clear loss | Mean clear losses | Read strata with upper quantile below zero | Runs whose count's null share is at most 5% | Null 95th percentile, by run |
|---|---|---|---|---|---|
| Normal shocks | 55.5% | 0.91 | 2.2% | 7.0% | 2 in 148 runs, 3 in 52 |
| Rare loss | 28.0% | 0.35 | 0.8% | 56.0% | 1 in 85 runs, 2 in 115 |

The reading is anti-conservative.
- With no edge, a run shows a lead 21.5% to 58% of the time, against the 10% that
  Benjamini-Hochberg aims at.
- Under rare losses, the count is no evidence.
- A clear loss is no evidence on its own either: the rule puts no multiplicity control on
  clear losses, and with no edge a run shows one 28% to 55.5% of the time.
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
  - Only changes scheduled up to the series listing's read count; a later change touched
    neither the market nor the listing. The listing was read by a probe at 18:52:35 UTC on
    2026-12-12 and copied into the universe folder before any scan run (`scan` keeps a
    listing it finds), so the code took the start of the first logged scan run, 19:35:09
    UTC. No saved change is scheduled after 2026-09-03, so no maker rate moves. `scan` now
    saves the listing's read time with it (`read_at`), and the code prefers that.
  - A change that repeats the fee in force is no change.
  - A change strictly between a market's open and close refuses the market; one at the
    close comes after it.
  - A change without a readable time refuses the market.
  - Empty event values are absent; an event naming only one of type and multiplier refuses
    its market.
- Fetch.
  - A market whose failure would repeat (a volume mismatch, a print that cannot be read or
    a refused request) is left after failing in two runs; the rule named only a volume
    mismatch. A market whose requests kept failing after the retries is tried again in
    every run, so it is never left that way; while any remains, its stratum is incomplete
    and `fetch_meta.json` counts it.
  - A complete tape that ends exactly at the page cap is saved.
  - A line cut off by a stopped run is skipped, and the next run starts on a new line
    (fetch log, fee history and depth file).
  - Every drawn ticker is checked before any request; all 1,762 pass.
  - `fetch_meta.json` counts the markets left and those still to try.
- Report.
  - A tape on disk counts as saved: it is written whole, after the volume check.
  - A market with no tape that `fetch` would still try is not finished: its stratum is
    incomplete, and the market is not counted lost. Lost means over the page cap, failed in
    two runs, or a refused fee. Only a tape over a cap of at least the rule's 2,000 pages
    counts; under a smaller cap `fetch` would try it again.
  - Frozen places must be among the replayed queues, and a fee history must have been
    saved. The report records whether it ran at the frozen settings.
  - Context strata, unread strata and the category and fee rows get point values only,
    marked not readable, as the rule's claims clause says. An interval for which no draw
    holds entries is empty.
  - The sensitivities are labelled exploratory ("would pass lead tests"). The 6-hour and
    UTC-day block sensitivities re-read only the primary read set, without the gate, which
    no UTC day could pass. Each records its number of clusters and is description only
    with fewer than the gate's 20: the period's markets fall in 8 UTC days (description
    only) and 29 six-hour blocks. ADR-036's statistics review found that ten unequal
    clusters give a 95% interval wholly above zero in 7% to 74% of runs with no edge.
  - A relative universe path not found from the working directory is read under the
    repository root.
- Places, decided before `places.json` is frozen.
  - Every row of a session that `books_meta.json` records as finished with ten reads enters
    `place_in_queue`, as the rule's "all of a series' rows" says.
  - Rows of any other session (a stopped one leaves no record), and rows that cannot be
    read, are left out and counted (`rows_of_unfinished_sessions` and `rows_unreadable` in
    `places.json`).
  - The two-session test counts only sessions on different UTC days at least three hours
    apart.
  - With the two planned sessions none of this changes anything.
  - From session 2, `books_meta.json` records each chosen market's status and the counts
    by status; session 1 ran before either was added and recorded neither.
- Confirmation (`confirm`).
  - The confirmation week's sample is replayed at the period's `places.json` (the same
    SHA-256). A drawn series that file does not place is placed last, and counted.
  - A lead is confirmed when it is drawn there as the same kind of stratum and read with
    its lower quantile above zero, and Holm over all of the period's leads rejects at
    0.025. A lead not read enters Holm with p = 1.
  - `confirm` refuses a confirmation week that does not end the second before the period
    starts or is not as long as the period.

**The rule's changes clause.** None of these corrections changes the rule's text. Each makes
the code do what the rule says, or settles a point the rule leaves open, and each was made
before anything was replayed. Where one could move a figure:
- Fees: on the saved history, every drawn market gets the same maker rate from the
  corrected code as from the code first committed (9124e17): 1,619 have no maker fee and
  143 a maker rate of 0.0175, and none is refused. No reading moves.
- Fetch: under the rule, a market whose tape could not be saved is lost. The corrected
  code leaves its stratum incomplete while its requests keep failing. If any is still
  failing when fetching stops, this entry will list it, and the report will be read both
  ways: as the code reads it, and with `report --still-failing-lost`, which counts a market
  lost when its last attempt failed because its requests kept failing, as the rule does.
- Places: with the two planned sessions both finished, the places are the same however
  the sessions are counted.
- Report: point values without intervals, the labels on the sensitivities and the
  confirmation step move no reading.

**Tests.** The tests now pin:
- the rule file's SHA-256, and against it the constants and each command's keyword and
  command-line defaults, among them the scan's chunk, the draw's grids, the places' queues
  and the report's still-failing option, off;
- the gate at each boundary;
- the read path through `report` against direct replays, with one worker and with two,
  with the fee rows, the count of prints after the close and the block sensitivities'
  description-only flag;
- the draw's sequence over ten seeds, and a series at exactly the least hours;
- the null check's arguments, its shared draws and its counts per run;
- the confirmation week's end and length, and a lower quantile of exactly zero there;
- the listing's read time, the rows of unfinished sessions, each chosen market's status,
  and which unsaved markets `report` counts lost, with and without `--still-failing-lost`.

Five batches of mutants were run, all of them on the final code, and all 103 distinct
mutants were caught (four whose code moved were rerun with new anchors in a later batch).
One mutant from the first review's batch survives, and it is equivalent: it drops the
lead's test that the lower quantile is above zero, which the lead's worst-twice test
already implies. A lower quantile at or below zero needs a draw whose results sum to at
most zero, so the worst hour's result is at most zero. Counting that hour twice then
lowers or keeps every draw's summed result and leaves the same draws with entries, so the
worst-twice quantile is at or below zero too.

**Left as it is.** The exit is charged as one fill per valuation time, not one per print. In
the reviewer's example (100 contracts filled at 0.51 by ten prints), at $0.0001 the
confirmatory cell overstates the result by 0.0006 cents per entry contract; at the cent
the overstatement is 0.06 cents. The cent stress therefore understates the fee and is not
a conservative bound.

### Amendment, 2026-12-13, places frozen

Both planned book sessions are read, finished and counted under the rule. Session 1 ran
2026-12-12 20:19:29–20:35:05 UTC (10 reads, 3,882 rows, 391 markets chosen, 0 failures,
no statuses recorded: it ran before `books` recorded them). Session 2 ran 2026-12-13
00:02:30–00:19:38 UTC (10 reads, 3,718 rows, 376 markets chosen, 0 failures, all 376
with a recorded status, all "active"). They fall on different UTC days at least three
hours apart, so the rule counts both. `rows_unreadable` is 0 and
`rows_of_unfinished_sessions` is 0: no session appended rows without a finished record,
and no row failed to parse.

Of the 145 drawn series, a book with a chosen market came from 91 in session 1 and 89 in
session 2. 76 had enough books between 10 and 90 cents (`>= LEAST_BOOK_ROWS` rows from
`>= LEAST_BOOK_MARKETS` markets, in both counted sessions) to place a new one-cent exit
by queue position: 34 of the 57 series-stratum series, 26 of the 34 pooled-stratum
series, 16 of the 54 context-stratum series. Places by rule, over all 145: touch 45,
10 contracts ahead 2, 30 ahead 0, 100 ahead 6, 300 ahead 4, 1,000 ahead 19, through 69
(the 69 without enough books, placed through the book with no resting size ahead
counted). `places.json`'s SHA-256 is
`dfecb7adaac94926367f626b1f23ebe1ca952e89ecd13fd64f0bfcc9bdf976f0`, recorded here before
any tape is replayed, as the rule requires. `data/` stays untracked; this entry is the
record of what was frozen.

Fetch is not complete and the report has not been run. Nothing here reads the replay.

### Amendment, 2026-12-13, the venue's archive of old prints, before any replay

Recorded before any tape was replayed and before `report` was run; `places.json` was
already frozen. Nothing of the replay had been seen, only the fetch's progress.

**What the fetch found.** When fetch round 5 reached the long-running markets, 1,689 of
the 1,762 drawn markets were saved. 14 had failed the volume test: 9 in two runs, so they
were left, and 5 once. 59 had not been tried. Each of the 14 opened between 2025-08-06
and 2026-09-10. For each, the prints from `GET /markets/trades` fell short of the listed
volume, by 0.4% to 49%. No market that opened later had failed the test. The venue keeps
prints created before a cutoff in a separate archive, `GET /historical/trades`. At 03:03
UTC on 2026-12-13, `GET /historical/cutoff` gave `trades_created_ts`
2026-10-13T00:00:00Z. Five of the 14 were read from both endpoints:

| Market | Listed contracts | `/markets/trades` | `/historical/trades` | Prints in both | Both, each print once |
|---|---|---|---|---|---|
| KXFED-26DEC-T3.75 | 136,582.76 | 276 prints, 89,604.43 | 1,090 prints, 52,424.59 | 50 | 136,582.76 |
| KXFEDDECISION-26DEC-C26 | 1,611,470.59 | 695, 1,555,262.39 | 241, 82,710.13 | 14 | 1,611,470.59 |
| KXRANKLISTGOOGLESEARCHTOP5-26DEC-BAD | 116,685.39 | 1,911, 104,891.12 | 618, 12,801.34 | 23 | 116,685.39 |
| KXTIME-26-MARK | 612,404.19 | 2,378, 583,433.83 | 652, 32,025.99 | 77 | 612,404.19 |
| KXHEISMAN-27-BBAC | 1,610,804.37 | 683, 1,374,054.88 | 91, 286,703.11 | 18 | 1,610,804.37 |

In all five, the two endpoints together, a `trade_id` counted once, add up exactly to the
listed volume. The prints both hold are identical field for field, and both endpoints
give the same fields. The live endpoint's oldest print was on 2026-10-06 or 10-07, and
the archive's newest on 2026-10-10 to 10-12. Read from `/markets/trades` alone, every
market that traded before about 2026-10-06 fails the volume test. That leaves out
markets by age, which is not what the rule's completeness test was for: it was meant to
keep tapes complete.

**The change.** This changes the rule's `fetch.trades` line, which names only
`GET /markets/trades`. The rule file is not edited, and its SHA-256 stays pinned; this
entry is the change.
- When a market's prints from `/markets/trades` fall short of the listed volume, `fetch`
  reads `GET /historical/trades` for the same ticker the same way (limit 1000, every page,
  without the block-trade filter). A print both endpoints hold counts once. The volume
  test is unchanged.
- The archive is not read when the live prints already reach the listed volume or exceed
  it, which the archive cannot mend.
- The 2,000-page cap counts both endpoints' pages. A short tape whose live pages already
  reach the cap is over the cap.
- The two copies of a print both endpoints hold must agree, compared as values, so a time
  or number spelled differently still agrees: a print on time, taker side, size, price and
  ticker; a block trade, which no tape keeps, on its size and on being a block trade. If
  any differs, the market fails, its line says how many did, and the failure is a fixed
  one: tried twice, then left. Each copy is compared once, however often the archive
  repeats it. An archive copy that could not be saved (another ticker, a time without a
  zone) fails the market with its own reason, and a tape that reaches the page cap without
  adding up to the listed volume is recorded as over the cap, whatever its copies. This
  checks the premise that the two
  endpoints serve the same prints on the prints both hold (`prints_in_both` counts them);
  a tape whose endpoints share no print is not checked.
- Each attempt's line records the archive's pages (`historical_pages`) and, once
  `/markets/trades` has been read to its end, the contracts its prints add up to, block
  trades included (`live_contracts`). A saved tape's line also records the prints, block
  trades included, that only the archive held (`historical_prints`; a block trade is left
  out of the tape, so such a tape may hold no archived print), and the prints both
  endpoints held (`prints_in_both`). `fetch_meta.json` counts the saved tapes that needed
  archived prints (`tapes_with_archived_prints`), each by its last saved line.
- The saved line is written before the tape is renamed into place, so a run stopped in
  between leaves a line without a tape, and the next run reads the market again and writes
  a second saved line: a market's last saved line is the one whose tape is on disk. (Before,
  a stop there left a tape with no record of whether it needed the archive. None of the
  1,689 tapes saved before this change lacks its line.)
- A tape with archived prints is saved sorted by parsed print time: the venue spells
  fractions of a second with 3 to 6 digits, so the text does not sort. Prints of one
  instant from one endpoint keep the order a tape from that endpoint alone would give
  them; prints of one instant held by different endpoints are saved archive first, as if
  the archive's list, newest first, followed the live one. A tape read from the live
  endpoint alone is written exactly as before.
- A volume mismatch logged by a run that read only `/markets/trades` (a line without
  `historical_pages`) no longer counts toward leaving a market, whether its prints fell
  short of the listed volume or went beyond it. The nine left markets, and the others that
  failed that way, are read again.
- The 1,689 tapes already saved passed the exact volume test and are complete; they are
  not read again.

**Which strata it touches.** 22 drawn markets opened before 2026-10-06. When this change
was made, every one of them was unsaved: the 14 that failed and 8 not yet tried. No saved
market had opened before then. None of the 22 is in a series stratum:
- 21 are in context pools, which get point values only: Entertainment 6, Economics 5,
  Elections 5, Crypto 3, Politics 1, Mentions 1;
- one, KXHEISMAN-27-BBAC, is in the Sports pool, which is read. It holds 1 of the pool's
  30 draws.

So the 57 series strata keep the same markets, weights, gates and point values in either
reading. The joint draws resample the anchored hours of every replayed market, context
included. Before any replay, each of the 22 was found to share its anchored hour with at
least six saved markets that opened later, from `sample.json` and the saved tapes. So both
readings draw from the same hours, as long as those markets are replayed. A series
stratum's lead can still differ between the readings: Benjamini-Hochberg runs over every
read stratum, the Sports pool included, and so does the count of gains against its null.
In the frozen rule's reading the Sports pool can lose at most that draw (3.3% of its draws)
more than in the complete-tapes reading. Losing it can also change the pool's other gate
figures (its hours with entries, Kish hours, largest-hour share and losing hours) and its
interval, so the pool can be read in one reading and not in the other: whether it is read
in each depends on its whole gate, and the write-up compares the pool in both. The pooled
row and the context point values include these markets in the complete-tapes reading only.

This list is a snapshot by opening date. The live endpoint keeps prints from about a week
before the cutoff on, and that window moves forward with the cutoff, so a market fetched
later may need the archive although it opened after 2026-10-06. When fetching stops, and
before `report` runs, `statuses` lists every drawn market's status in the four readings,
from the log and the tapes on disk, replaying nothing, with the markets and strata the two
deciding readings treat differently. It compares every market, not only those whose live
prints fell short, so a tape saved after two failures that count only in the frozen rule's
reading would show as well (a check of the log before fetch round 6 found none). The
anchored-hours check and the cutoff will also be read again.

**Readings.** Two of `report`'s options change which markets count as lost:
`--live-only` and `--still-failing-lost`. Of the four readings they give, two decide the
leads and the confirmation, together:
- the complete-tapes reading, `report --still-failing-lost` once fetching has stopped:
  tapes completed from the archive, and a market whose requests still fail is lost, as the
  rule's "could not be saved" says;
- the frozen rule's reading, `report --live-only --still-failing-lost`: what the rule's
  one endpoint would have given.

A stratum is a lead only when both readings give it as a lead (`leads`, from the two
period reports). The confirmation week is drawn for exactly those leads (`draw --only`
with the list `leads` gives), as the rule's "only the strata that are leads in the period
are drawn there" asks; with no lead there is nothing to confirm and no week to draw. The
week is fetched as the period was, with the archive, and reported in the same two
readings. `decide` runs `confirm` in each reading with those leads as its Holm family
(`confirm --leads`), and a lead is confirmed only when it is confirmed in both. A stratum
that is a lead in one reading only is listed; it is not drawn in the confirmation week and
decides nothing. So the archive cannot add a lead that the rule's one endpoint would not
give, and a lead that holds only while short tapes are left out does not count either.
The cost is known: a stratum whose markets need the archive in the confirmation week can
fail to be read there in the frozen rule's reading, and then cannot be confirmed. Both
readings are reported in full for the period, and both confirmations, as the rule's
changes clause asks: the frozen rule's reading is the reading under the rule, and complete
tapes the reading under this change.

The other two readings, without `--still-failing-lost`, are context. The earlier amendment
said that markets whose requests still fail would be read both ways. That stands: both are
reported, and this entry says which decide. If no market's requests are still failing when
fetching stops, each pair reads alike. Each report names its reading in
`settings.reading`: complete tapes, the frozen rule or context.
`settings.the_frozen_settings` covers only the replay's own settings. A report counts as a
deciding reading only when it is one of the two, `settings.the_frozen_settings` is true,
and it was made once fetching had stopped, with no drawn market unfinished or unattempted:
`confirm`, `leads` and `decide` refuse any other, and `confirm` refuses two weeks read
differently and records the reading. In every reading, a market over the rule's page cap
is lost, even if a run with a raised `--max-pages` saved its tape: the complete-tapes
reading counts both endpoints' pages, as `fetch` does, and the frozen rule's reading those
of `/markets/trades` alone.

Under `--live-only`, each market's attempts are read in order, as the rule's own runs would
have gone:
- An attempt that read `/markets/trades` to its end is a save when its prints added up to
  the listed volume, and a volume mismatch when they did not, whatever the archive gave
  after. A mismatch logged before this change counts too: its reason names the total ("the
  prints add up to X contracts").
- Any other attempt keeps its own outcome: requests that kept failing, a fixed failure, or
  the page cap reached while `/markets/trades` was read.
- A save ends the market's reading. Two failures, or the cap, leave it, with the rule's
  reason: "volume did not match twice" when every failure was a mismatch, otherwise "failed
  twice" or "over the page cap".
- A market neither saved nor left is lost when its last read of `/markets/trades` to its
  end fell short. That covers a tape completed from the archive, an archive that kept
  failing or refused, and a union that still did not add up.
- A saved market is replayed only when its tape on disk came from that endpoint alone (its
  last saved line counts no archived print); otherwise it is lost, as the rule's tape is
  not on disk.

The rule's one endpoint fails a short market's volume test, and every later run of it
would too: that endpoint only loses old prints, to the archive, as the cutoff moves
forward. That is an assumption. The evidence: `GET /historical/cutoff` gave
2026-10-13T00:00:00Z at 03:03 and again at 03:42 UTC on 2026-12-13; and in the log at
05:34 UTC, during fetch round 6, each of the 14 markets with more than one total from
`/markets/trades` (at least one logged before this change and one by round 6) gave the
same total every time. `statuses` checks the log for a total that grew. The cutoff will be
read again when fetching stops.

Both deciding readings are reported, and the write-up shows which strata, intervals and
leads they read differently. A stratum is not read in a reading in which it loses more than
10% of its draws, in the period and in the confirmation week alike. The confirmation week
will be fetched later than the period, after the cutoff has moved on, so more of its
markets may need the archive, and its frozen rule's reading may lose more markets than the
period's. The deciding readings, and the rule that both must agree, are recorded here,
before any replay, so they cannot follow the results.

**The archive, checked live** at 03:42 UTC on 2026-12-13, read only:
- `/historical/trades` honours `limit=1000`: KXFED-26DEC-T3.75's archive came as 1,000
  prints and then 90.
- Both endpoints list prints newest first.
- For a market with nothing archived (KXRAIN-26DEC09-MIN), the archive returns an empty
  page with status 200, not a refusal, so a genuine shortfall stays a volume mismatch.
- `is_block_trade` is a JSON boolean on both endpoints.
- Times carry 3 to 6 digits of fractional seconds.

Fetch round 5 was started with the code before this change and was still running when
the change was made. Its lines lack `historical_pages`, so its mismatches do not count
toward leaving a market in `fetch` or in the complete-tapes reading; in the frozen rule's
reading they do. It was stopped at about 03:24 UTC, before the amended fetch ran, while it
paged KXBTC50VS100-BTC-26DEC31 (13,146,919.63 contracts listed, opened 2026-06-02).
Nothing of that market was saved, and round 5's log lines stay.

**Review.** Two adversarial reviews read this change before any replay.
- The first found 25 issues (23 confirmed, 2 partly); they were applied in 60bcb39.
- The second read 60bcb39 with three reviewers, each followed by a verifier that tried to
  refute its findings. The documents reviewer's 13 findings and the mutation-test
  reviewer's 14 were all upheld. The mechanics reviewer's 9 were not verified (its verifier
  gave no usable verdict), so each was checked instead by reading the code, by a test, or
  as a duplicate of an upheld finding. None changed what fetch round 6 saves.
- Its fetch-side fixes were committed in e8055ab before round 6 started: a differing copy
  is counted once, and tests pin the archive comparison.
- Its report-side fixes came next, before any replay: the frozen rule's reading follows the
  rule's runs in order; the two deciding readings decide together; only deciding readings
  are confirmed; `statuses` lists every market's status before `report`; and a tape saved
  after its market went over the rule's page cap is lost in every reading.

## ADR-037 — A fair-value-gated cross-leg round trip for complement pairs (Experiment 7)

Accepted 2026-12-13. The user asked that the strategy under development include elements
of LB Trading's published challenges (`docs/research-2026-12-10.md` section 5), not
section 6's round trip alone, which that note already found second-hand and unpublished
by the firm. Of the three challenge-derived mechanisms (A, short-window fair value; B,
event-level sports quoting; C, cross-venue consensus), the user chose to build B now and
leave A and C design-only. This is Experiment 7, a new and separate piece of work from
ADR-036/Experiment 6: nothing here reads, modifies, or is blocked by that experiment's
frozen rule, sample, or in-flight fetch.

Mechanism (Challenge 03, `studies/lbtrading/complement_quotes.py`): post a YES offer on
every outcome of a two-outcome Kalshi event rather than quoting each market on its own,
since a bid on one outcome and an offer on the other are the same economic quote and
takers almost only ever take the offer. `round_trips.replay`'s round trip takes every
maker fill as an entry and rests the exit a fixed distance away on the SAME ticker --
exactly the rule section 5/6 found losing money on these tapes, because the entry carries
no edge of its own. `studies/lbtrading/event_round_trips.py`'s `replay_pair` instead:

- gates the entry on a running devigged fair value (`complement_quotes.devig` over each
  leg's latest trade price): a fill counts only once its price clears `half_spread` past
  that fair value in the maker's favour;
- rests the exit on the OTHER leg of the pair, same direction as the entry (a maker long
  both legs, or short both, of a two-outcome event locks a profit regardless of the
  outcome, the arithmetic `complement_quotes.locked_profit` already scores), at the price
  that keeps exactly the threshold before fees;
- fills the exit under the same touch/queue_N/through assumptions `replay` already uses,
  read off the other leg's tape instead of this ticker's own.

A sale entry's completed pair equals `round_trips.pair_net(1 - entry, other, rate)`; a buy
entry's equals `pair_net(entry, 1 - other, rate)` -- the same identity after the YES/NO
duality `round_trips.py`'s own module docstring states, since `maker_fee` is symmetric
under `p -> 1 - p`. `tests/test_lbtrading_event_round_trips.py` checks both directions
against `pair_net` directly, reusing the existing 0.50/0.01/0.0175 -> 0.1252-cent fixture,
along with the entry gate, theta taken from `smallest_threshold` unmodified, the
touch/through/queue_N distinction, and boundary cases (an exit price outside (0, 1), no
entry before both legs have traded, a print inside the half spread).

**This slice only.** `event_round_trips.py` alone: the tape merge, the fair-value tracker,
and `replay_pair`. No horizons (only the exit fill and settlement are valued), no
band/bucket stratification, one `half_spread` and one fee rate per leg at a time, no tick
rounding of the exit price, and `thresholds` are caller-supplied candidates exactly as
`replay` takes them, not computed internally. Deferred to later slices: pairing two
tickers into one sample (a sibling-ticker lookup via `taker_flow.lookup_events`), a new
`data/exp7/` sample/places/report built the way ADR-036's was, folding `replay_pair`'s
cells through `all_markets.py`'s existing statistics (`_gate`, `_Joint`,
Benjamini-Hochberg, Holm), a null-check dry run on synthetic no-edge data before any real
replay, and the live-readiness controls (a per-event exposure cap, a stale-feed
stand-down, a daily loss stop). None of this is a profitability claim. A and C stay
design-only by the user's own choice; D (Polymarket program income) was never requested
and stays out of scope.

### Review, 2026-12-13

Two rounds of review ran before any real tape was replayed.

**First round.** It reviewed commit 38c0166 with two reviewers and one verifier. Of ten
findings, the verifier confirmed four, naming three issues (two reviewers found the same
one), and refuted six. Re-reading the code against the review found two more issues. Each
code fix has a test that fails on 38c0166 and passes now:
- **Prints of one instant** (confirmed). `_fair_track` sorted the two tapes by time alone.
  So of two prints at the same instant on different legs, the first tape's updated the fair
  value the second leg's print was judged on: whether a fill counted as an entry depended
  on which tape was passed first. Every print of one instant, on either leg, is now judged
  on the prices from before that instant. That includes a sweep of several prints at one
  instant on one leg, since all of its fills hit quotes resting before it.
- **Exit fills** (found on re-reading). The exit counted prints at exactly `delay` seconds
  after the entry, and with `delay` 0 a print of the entry's own instant could fill it. It
  now counts only prints strictly later, as `round_trips.replay` does: its baseline when
  the exit is placed includes prints up to and including that time.
- **Settlement** (found on re-reading). A filled pair was booked as the locked margin,
  which holds only when exactly one leg settles YES. It is now valued at the two legs'
  recorded settlements. That changes nothing when they are complementary, and books what
  the pair actually paid when a tie or void settles both legs alike.
- **Malformed prints** (confirmed). A price outside [0, 1] raised `round_trips.TripError`
  from inside `maker_fee`, and a size that is not positive or a time that is not finite
  raised nothing. All three now raise `PairError` before any print is read.
- **The buy side's fill rules** (confirmed). Only `through` was tested there; its at-level,
  touch and queue rules now are.

Of the six refuted findings:
- four were coverage gaps on behaviour the verifier confirmed correct, now tested: fee
  rounding at $0.0001 and at a cent, a lot smaller than a print, both legs entering in one
  call (one print filling the other leg's exit and entering on its own), and the gate's
  boundary (though, as the second round found, that test never reached the tolerance);
- one was input outside the function's contract: the same tape passed for both legs;
- one was an unordered tape. It changes no entry or fill, because the fair value sorts by
  time itself and the exit reads every print.

**Second round.** It reviewed those fixes, with one reviewer and one mutation tester, which
ran 142 single-point mutants and killed 89. The reviewer found the code right for the
rules it states. An independent brute force agreed with it on 60,000 random cases, and
20,000 random checks of the exit against `replay` all agreed; 38c0166 failed 6,374 of
them. The reviewer raised four kinds of problem:
- **The gate assumed instant quotes.** Only a print of the same instant went unseen. A
  quote stays stale for a moment after the other leg moves, and a real maker would be
  filled on it. Such a fill was judged on the new fair value and dropped, and whether it
  counted depended on whether two timestamps matched exactly. These are the fills a move
  against the quote brings, so dropping them can flatter the result. `replay_pair` now
  takes `lag`, by default 0.25 seconds (the default `delay`): a fill is judged on prints
  strictly more than `lag` seconds before it. With `lag` 0 the rule is the first round's.
- **Inputs `replay` refuses were accepted.** These were:
  - no thresholds, or one named twice, which double-counted its rows;
  - a settlement that is not a number in [0, 1], which after the settlement fix silently
    corrupted filled pairs;
  - two queues whose rule names coincide, such as 10.00001 and 10.000049, both
    `queue_10`. They shared one row and booked each entry twice.

  Each is refused now, as is a negative or infinite `lag`.
- **Docstrings overstated.**
  - The rows hold four values, not `replay`'s fifteen, so `all_markets.py`'s fold cannot
    read them as they are.
  - The prose about `pair_net` did not give its own formulas.
  - A pair keeps exactly theta, and the exit locks a margin, only when exactly one leg
    settles YES.
  - Which tape is passed first changes no entry or fill, but the results agree only to
    float rounding.
- **Tests did not pin what they claimed.** These were the gate's boundary (0.50 − 0.48 is
  above 0.02 in floats, so the tolerance never mattered), the last print of an instant,
  unequal fee rates, prices of 0 and 1, an infinite size, and the exit price's tolerance.

Of the 53 surviving mutants:
- one is equivalent: it sorts whole tuples;
- two are equivalent in effect: one reorders the queue rules, which changes only the
  order of keys, and one moves the gate's edge to exactly `half_spread` - 1e-9;
- the other 50 were test gaps.

The 19 tests the mutation tester proposed, a test for the queue-name collision, and 13
tests for the reviewer's points are in the suite: 61 tests, up from 28. On the final code,
31 targeted mutants of each change and each class of survivor are all killed.

A third agent then rechecked, on the code the first two had read, 52 of the 53 survivors
(all but the equivalent one) and the reviewer's 11 findings. It refuted none. It found
each handled in the final code except the two survivors that are equivalent in effect,
which still survive. It advised against pinning those, since a test would freeze an
arbitrary choice: the order of the queue rules' keys, and the gate's edge at exactly
`half_spread` - 1e-9.
