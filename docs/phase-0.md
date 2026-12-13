# Phase 0: Local Foundation

This note records the original foundation phase. For current status, including
demo execution and the research dashboard, see [project status](status.md).
Current setup and commands are in the [README](../README.md).

Phase 0 keeps the system local and cheap. It creates the project boundaries we need before
market data, pricing, or sandbox execution are added.

## Goals

- Keep secrets out of Git.
- Validate configuration on process start.
- Use structured logs from the beginning.
- Keep modules separated so venue code, models, strategies, risk, and execution do not blur.
- Avoid AWS, Redis, Docker, and live trading until there is a working local research loop.

## Non-goals

- No real-money trading.
- No production infrastructure.
- No cross-exchange arbitrage.
- No authenticated order placement.

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
cp .env.example .env
python -m kalshiquant.cli check-config
PYTHONPATH=src python -m unittest discover -s tests
```

## First Milestone After Phase 0

Implemented: a read-only Kalshi market-data client:

1. List open sandbox markets.
2. Fetch one orderbook.
3. Normalize YES bid and YES ask.
4. Log the normalized result.

The next planned work at the end of Phase 0 was recording, replay, and a
written evaluation hypothesis. Authenticated execution came in a later phase.
