# Project status

Updated 2026-12-22. Start with [development and local operations](development.md)
or [maker replay and experiments](experiments.md). Browse the
[research results](results/) for dated findings and reproduction steps.

| Workstream | What is implemented and verified | Open work |
| --- | --- | --- |
| 1. Window pricing | Receipt-aware forecast export, volatility input from earlier BTC settlements, and a paired model/book evaluator. The end-to-end forecast example is synthetic. [Forecast guide](forecasts.md#reference-index-window-forecasts) | Capture synchronized books, trades, exact BRTI fixings and index receipt times with settlement outcomes. Local entitlement to the CF Benchmarks feed is unverified. |
| 2. Cross-venue matching | Audited NBA, NHL and NFL moneyline matcher with synthetic ambiguity and duplicate-ID checks. A separate public BTC study found four opposing settlements in 664 aligned windows in the primary week. [Matcher rules](results/research-2026-12-10.md#3-challenge-02--deterministic-cross-venue-market-matching), [BTC settlement comparison](results/cross-venue-windows.md) | Remeasure live matcher coverage after hardening and keep BTC windows out of the equivalence matcher. Add venues as their identifiers and payout rules are verified. |
| NBA data | Verified Parquet files covering 6,605 completed games across five seasons, with separate bundles for 6,150 regular-season games and 422 playoff games. Two lineup rows retain missing source player IDs. [NBA data export](nba-data.md) | |
| 3. Complementary quoting | Seven policies under four stresses, scored against a finalized Kalshi game. All 56 cases lost after fees across two recordings of the same NHL game. The exposure pause helped much less in the complete repeat. Both recordings replay from archived source. [Paired game findings](event-replay.md#pittsburgh-vs-tampa-bay-december-12-2026) | Predefine a smaller entry cap and test on independent games. Track periods with one-sided books and rapid price moves. |
| Application and runtime | Local dashboards and a Redis comparison worker. Local fault drills verified result recovery before Redis acknowledgement, automatic reconnect under PM2, and cold restore from verified checkpoints. [Backend](development.md#redis-replay-worker), [archive](development.md#inspect-the-archive-and-plan-retention), [drill](development.md#rehearse-a-cold-restore), [venues](development.md#venue-list-from-the-team) | Worker supports one host and one job type. Completed report history increases checkpoint time and consumes manifest capacity. Retention and EC2 deployment stay operator-managed. |
| Demo execution | Bounded signed order placement, journal, cancellation and position checks. One live demo order was placed, canceled and reconciled on 2026-12-08 with zero fills. [Demo execution](demo-execution.md) | Actual exchange fills and continuous-operation reliability are unverified. |

LB Trading’s published lifetime figures show rebates covering its losses on
international Polymarket. Polymarket US needed its separate incentive line.
Those unaudited figures provide no estimate of this team’s eligibility or
rate. [Rebate comparison](results/research-2026-12-12.md#do-lb-tradings-reported-rebates-cover-its-trading-losses)

Saved captures and local dashboard configuration under `data/` are Git-ignored
and may be absent in another checkout. The reproducibility guides list the
required artifacts. Use `git status --short --branch` for the current branch
and worktree. Use `make check` for current validation.
