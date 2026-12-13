# Development

Use Python 3.11 or newer on macOS or Linux. Demo execution uses POSIX permissions
and locks. Research has no runtime dependencies; setup also installs the optional
cryptography extra so signing tests run rather than skip.

```bash
git clone YOUR_REPOSITORY_URL
cd PredictionMarketBot
make setup
make check
make example
```

Setup never creates credentials or copies another person's configuration. No `.env`
is needed offline. An installed `kalshiquant` command is available after activating
`.venv`; the Makefile uses that environment directly. `make help` lists entry points.
Select a Python with `make setup PYTHON=python3.11`.

## Public market listings

`list-markets`, `snapshot`, and `record` default to demo. They read literal
`KEY=value` settings from `.env` in the working directory. Environment variables
take precedence. For keyless production listings or snapshots, use a separate
shell with these endpoint settings.

```bash
export KQ_ENV=production
export KALSHI_REST_BASE_URL=https://external-api.kalshi.com/trade-api/v2
export KALSHI_WS_BASE_URL=wss://external-api-ws.kalshi.com/trade-api/ws/v2
.venv/bin/python -m kalshiquant.cli list-markets --limit 5
```

Pass the returned cursor to `list-markets --cursor` for the next page. For
book and trade experiments, `make research` and `collect-live` use public
production directly. See [maker research](maker-research.md).

## Algorithm work

`market_maker.py` is the pure algorithm also used in demo. `research_quotes.py`
contains research controls; joining the best book is unavailable to demo execution.
`maker_backtest.py` handles assumed fills and accounting. `experiments.py` handles
discovery, saved settings, chronological comparisons and reports.

Change one hypothesis at a time in a copy of `experiments/maker.json`. Use unique
profile names and decimal strings. Unknown fields fail before network access. Compare
against cash, best-book joining and a fixed-spread rule. Inspect later periods and
stress cases before calling a change useful. Never tune on an evaluation period and
continue calling that same period an independent test.

```bash
make example CONFIG=experiments/maker.json
make compare CAPTURES='data/path1.jsonl data/path2.jsonl' OUTPUT=data/review-001
make check
```

The suite includes 300 seeded strategy/path combinations checking cash conservation,
inventory limits and settlement accounting through jumps and trade bursts. Targeted
tests cover losses, latency, queues, partial fills, corrupt data, offline isolation,
configuration validation and chronology. Synthetic tests verify behavior, not profit.

## Team workflow

Use [project status](status.md) for the current research and application handoff.
Update that page when a result, capability or blocker changes. Link to the
relevant guide or decision for the evidence and reproduction steps.

Keep code, tests, experiment settings and decisions in Git. Keep `.env`, keys and
captured data out. Each teammate can collect different periods and share selected
public-data captures through an agreed private channel, subject to venue data terms.
Never share the entire `data/` directory: it can contain private demo records. Compare
dataset hashes to confirm everyone evaluated the same input.

Assign primary owners for data quality, strategy research, and simulator/testing.
Review losing cases alongside favorable examples. A research report should state
the hypothesis, config, captures/hashes, evaluation period, fees, result and limits.

Use short imperative commit subjects: `Add strategy comparisons`, `Fix queue
accounting`, `Add CI tests`. Keep tests with the behavior they verify and separate
tooling when practical. Do not concatenate several subjects into one line. Suggested
messages are not automatic commits.

## Checks

GitHub Actions is configured to run offline tests, a synthetic maker comparison,
and a synthetic forecast evaluation on Linux/macOS and Python 3.11/3.14.
Actions use release commit pins and read-only permissions.
CI needs no account secrets, collects no live data and sends no orders. The matrix
is configured here; hosted success is unverified until actual Actions runs pass.

For public-read certificate errors, set a trusted `SSL_CERT_FILE` in the environment
or local `.env`. This Mac uses `/etc/ssl/cert.pem`. Keep TLS verification enabled.
Private-key setup is separate in [demo execution](demo-execution.md).
