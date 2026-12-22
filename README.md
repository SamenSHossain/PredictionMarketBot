# PredictionMarketBot

KalshiQuant is a local research and demo-trading system for prediction
markets. It records public books and trades, tests quoting and forecasting
on saved data, and can place bounded orders on Kalshi demo. The research has
yet to establish a profitable strategy.

## Start locally

Run from the repository root on macOS or Linux with Python 3.11 or newer.

```bash
make setup
make check
make example
```

`make setup` creates `.venv` and installs signing support for the demo tests.
The example uses synthetic data and saves a comparison under `data/examples/`.
These checks need no account or `.env`. See the [development guide](docs/development.md).

## Workflows

| Task | Entry point | Guide |
| --- | --- | --- |
| Record and compare active Kalshi markets | `make research SAMPLES=120 MARKETS=2` | [Maker experiments](docs/experiments.md) |
| Replay a book capture | `python -m kalshiquant.cli backtest-maker` | [Maker research](docs/experiments.md#capture-and-replay-one-market) |
| Evaluate threshold forecasts | `python -m kalshiquant.cli evaluate` | [Threshold workflow](docs/forecasts.md#threshold-paper-entry) |
| Compare timed window forecasts with market prices | `studies/lbtrading/window_evaluate.py` | [Window forecasts](docs/forecasts.md#reference-index-window-forecasts) |
| Record, replay and score both sides of a game | `studies/lbtrading/event_capture.py`, `event_replay.py`, `event_score.py` | [Paired game replay](docs/event-replay.md) |
| Export NBA games, box scores and lineups to Parquet | `.venv/bin/python studies/nba/export.py` | [NBA data export](docs/nba-data.md) |
| Browse paired replay reports | `make dashboard` after configuring the local run list | [Dashboard setup](docs/development.md#paired-replay-dashboard) |
| Queue offline comparisons | `apps/backend/worker.py` with local Redis | [Backend setup](docs/development.md#redis-replay-worker) |
| View worker and job status | `KQ_DASHBOARD_BACKEND=1 make dashboard` and open `/jobs` | [Jobs view](docs/development.md#jobs-in-the-dashboard) |
| Rehearse queue recovery | `make recovery-drill` | [Cold restore drill](docs/development.md#rehearse-a-cold-restore) |
| Preview quotes or run bounded demo sessions | `python -m kalshiquant.cli quote-plan`, `demo-make` | [Market making](docs/market-making.md), [demo execution](docs/demo-execution.md) |

For direct Python commands, activate `.venv` or use `.venv/bin/python`.
Public production research is keyless. The default `make research` requests
1,800 observations per market and takes at least an hour plus network time.
The shorter run above requests 120 observations per market.

The dashboard listens at `http://127.0.0.1:8765/`. Its run list selects saved
replay summaries and optional settlement scores. The viewer shows capture
quality, exposure, simulated P&L and break-even credit by stress. Use PM2
for local supervision. See the [runtime and venue guide](docs/development.md#paired-replay-dashboard).

## Project map

| Path | Contents |
| --- | --- |
| [`src/kalshiquant/`](src/kalshiquant/) | Public capture, experiments, offline simulation and guarded demo execution |
| [`studies/lbtrading/`](studies/lbtrading/) | Standalone forecast, matching, fees and market-making studies |
| [`apps/research/`](apps/research/) | Read-only Python API and browser dashboard |
| [`examples/`](examples/), [`experiments/`](experiments/), [`tests/`](tests/) | Synthetic examples, experiment settings and checks |

The [project status](docs/status.md) tracks findings and open work. Read the
[architecture](docs/architecture.md) for module and data boundaries and
the [decision log](docs/decisions.md) for why they were chosen. Coding agents
start with [`AGENTS.md`](AGENTS.md).

## Account and data boundaries

Authenticated execution is limited to Kalshi demo. For demo setup, copy
`.env.example` to `.env` if needed and configure your own demo key ID and
private-key path. Keep `.env`, secrets, logs and local captures out of Git.
Public reads and offline analysis use separate paths from signed execution.
The team handles legal and religious review locally. Review the venue's
data terms before redistributing captures. See [demo execution](docs/demo-execution.md)
and [Kalshi’s data terms](https://kalshi-public-docs.s3.amazonaws.com/kalshi-data-terms-of-service.pdf).
