# Architecture and operation

Last updated: 2026-12-08. Working implementation, not a production trading system.
See [decisions](decisions.md) for the reasons behind these choices.
Repository [working instructions](../AGENTS.md) require these records and the usage
examples to stay aligned with future code changes.

## Module boundaries

| Module | Responsibility |
| --- | --- |
| `config.py` | Literal local environment loading and settings validation |
| `logging.py` | JSON process logs with explicit structured context |
| `market_data.py` | Kalshi public GET requests, metadata verification, exact decimal quote normalization, single-snapshot storage |
| `research.py` | Bounded recording, versioned event files, offline replay and observation-quality summaries |
| `cli.py` | Arguments, settings, command dispatch, JSON output, exit status |

Online path: CLI -> configuration -> public market-data adapter -> normalization -> local storage.
Offline path: CLI -> replay -> recorded raw order books -> normalization -> JSON report.
Replay bypasses environment loading and never constructs a network client.

No orders, balances, transfers, private-key signing, pricing model, fee model, or
profit simulator are implemented. A future strategy should consume normalized
observations; exchange connectivity and order placement should remain separate.
The current research module uses the Kalshi snapshot format directly. A second
venue should motivate an explicit shared observation schema, rather than pretending
the current binary-contract schema already works for stocks or all other venues.

## Commands

Run from the repository root with Python 3.11+:

```bash
PYTHONPATH=src python3 -m kalshiquant.cli check-config
PYTHONPATH=src python3 -m kalshiquant.cli list-markets --limit 5
PYTHONPATH=src python3 -m kalshiquant.cli snapshot REPLACE_WITH_TICKER
PYTHONPATH=src python3 -m kalshiquant.cli record REPLACE_WITH_TICKER --samples 10 --interval 5
PYTHONPATH=src python3 -m kalshiquant.cli replay data/recordings/REPLACE_WITH_RUN_ID.jsonl
```

The first four commands use `.env` from the current working directory; existing
environment variables win. Defaults select demo. See the [README](../README.md)
for explicit real-market public-data endpoint overrides. API keys are not used.

Recorder limits: 1–10,000 attempts; a finite pause of 1–3,600 seconds between
attempts. Default: 10 attempts and a 5-second pause. The pause starts after each
attempt; request duration adds to elapsed time. Each sample performs up to two GET
requests: metadata, then order book. There are no hidden retries. Failed attempts
consume the configured sample count and produce error events. Ctrl-C returns a
summary and exit 130. A completed run with any failed samples returns exit 1;
an error-free run returns 0. Replay returns 0 when the file is readable and valid,
including a valid partial run: inspect its `complete` and `failed` fields.

## Storage contract

- `data/snapshots/<uuid>.json`: one metadata response, raw book, and normalized quotes.
- `data/recordings/<uuid>.jsonl`: one JSON event per line, flushed after each event.
- Both live below `KQ_DATA_DIR`; the default `data/` directory is ignored by Git.
- UUID filenames keep user-supplied tickers out of filesystem paths.
- Prices and quantities are decimal strings; timings and sampling intervals are floats.
- Flushing protects completed lines from a normal process interruption, but is not
  an `fsync` durability guarantee against power loss or storage failure.

Recording events all carry `schema_version: 1`, `type`, and a UTC `recorded_at`:

| Type | Additional fields |
| --- | --- |
| `run_start` | ticker, requested sample count, interval, REST endpoint |
| `snapshot` | consecutive attempt sequence, attempt start time, monotonic duration, full snapshot |
| `sample_error` | consecutive attempt sequence, attempt start time, duration, error description |
| `run_end` | successful/failed counts and whether Ctrl-C interrupted the run |

The snapshot includes its own schema version, source, ticker, endpoint, local
`observed_at`, market metadata, raw order-book response, and normalized quotes.
`observed_at` is after HTTP reads, not an exchange event timestamp. Metadata and
book reads are separate; the record is not an atomic exchange state.

Replay validates schema, sequence, ticker identity, timezone-aware observation
times, and footer counts. It recomputes quotes from raw books and flags differences
from stored normalized values. It reports missing quote sides, crossed books,
largest successful-observation gap, and mean observed spread. Empty sides stay null.
A missing footer produces `complete: false`; malformed/truncated JSON is rejected
with a line number. Recorder and replay share a 12 MB per-event limit; oversized
observations are recorded as failed attempts. Unsupported schemas fail explicitly.

## Interpretation limits

REST polling misses changes between samples. Recorded quotes do not establish
queue priority, executable volume, fills, trade direction, or realized returns.
Negative spreads are flagged observations, not claims of arbitrage profits.
Repeated quotes may reflect an unchanged market; they do not prove stale data.
No fee, settlement, or P&L assumptions are silently added by replay.

Tests use synthetic data and mocked HTTP responses; live exchange connectivity
has not yet been verified. Run all current checks with:

```bash
PYTHONPATH=src python3 -W error::ResourceWarning -m unittest discover -s tests -v
git diff --check
```

## Next implementation boundaries

1. Select one market family, document resolution rules, and define a hypothesis.
2. Add model inputs with their observation times and provenance.
3. Evaluate probability calibration on a separate time period.
4. Add an explicit fee/fill/inventory model before claiming trading returns.
5. Use a streaming adapter if the hypothesis requires event-level order-book data.

The user owns local legal and religious review. Those decisions should be recorded
when supplied, without being inferred from successful tests or apparent returns.
