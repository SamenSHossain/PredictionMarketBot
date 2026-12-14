# Development and local operations

[Setup](#setup) · [Public data](#public-market-listings) · [Dashboard](#paired-replay-dashboard) · [Redis worker](#redis-replay-worker) · [Venues](#venue-list-from-the-team) · [Checks](#checks)

## Setup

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
production directly. See [maker research](experiments.md#capture-and-replay-one-market).

For public-read certificate errors, set a trusted `SSL_CERT_FILE` in the environment
or local `.env`. This Mac uses `/etc/ssl/cert.pem`. Keep TLS verification enabled.
Private-key setup is separate in [demo execution](demo-execution.md).

## Paired replay dashboard

Use the dashboard to compare policies across the paired-game replay and
settlement reports. It shows attempted and usable rounds separately,
and keeps the partial capture label after settlement. These numbers come
from simulated fills. The workflow for generating inputs is in the
[paired game study](event-replay.md).

Save a run list as `data/research-dashboard.json`. Each path is relative
to the run list, and each label must be unique. The example uses the local
files from the Pittsburgh–Tampa Bay study. Substitute paths for your own
runs. Omit `score` for an unscored replay. A configured summary that has
yet to appear is shown as awaiting replay.

```json
{
  "schema_version": 1,
  "runs": [
    {
      "label": "PIT vs TB · Repeat",
      "summary": "event-pittb-analysis-repeat-20261212/summary.json",
      "score": "event-pittb-repeat-score.json"
    }
  ]
}
```

```bash
make dashboard
```

Open `http://127.0.0.1:8765/`. Select a recording and change the replay
assumptions to inspect the stress cases. Use **Refresh data** after editing
the run list or completing a replay. The application reads the files on
request. A missing or incompatible score leaves settlement metrics blank.
The viewer accepts up to 24 entries and 1 MiB per JSON input.

When running under PM2, start the separate dashboard configuration. Its
port and config path can be set with `KQ_DASHBOARD_PORT` and
`KQ_DASHBOARD_CONFIG` before startup.

```bash
pm2 start ecosystem.dashboard.config.js
pm2 describe kq-research-dashboard
curl --fail http://127.0.0.1:8765/healthz
curl --fail http://127.0.0.1:8765/api/runs
pm2 stop kq-research-dashboard
```

Use the health endpoint to check the Python process and the runs endpoint
to check artifact access. A missing or invalid run list returns 503 from
the runs endpoint. A missing or invalid replay has a per-run status there.
The service binds to IPv4 loopback and serves a fixed set of read-only
routes. It reads projection fields from the listed summary and score files.
It has no market-data calls, account access or job controls.

## Offline BTC report under PM2

[PM2](https://pm2.keymetrics.io/docs/usage/application-declaration/) is an
optional process supervisor. `ecosystem.config.js` runs one offline
Python report in fork mode. File watching and automatic restarts are disabled.
A failed study should keep its evidence and stop. PM2 startup success alone
does not establish that the Python report succeeded.

With the virtual environment, PM2 and the [saved study](results/cross-venue-windows.md)
available, run from the project root in a shell without account credentials.

```bash
KQ_BASIS_WEEK=20261212 pm2 start ecosystem.config.js
pm2 logs kq-btc-basis-20261212 --nostream
pm2 describe kq-btc-basis-20261212
pm2 delete kq-btc-basis-20261212
```

The date is the UTC week boundary, default 20261212. An isolated local test
with PM2 6.0.14 returned the same 664 pairs and four disagreements as the
direct Python command and exited zero. There is no background collector,
credential loader or order route in this configuration.

## Redis replay worker

The backend queues offline maker comparisons of saved captures. It runs the
existing simulator and defaults to `experiments/maker.json`. Redis holds the queue and
job status. The worker saves reports and attempt history locally. Install the
optional Python dependency and start a dedicated loopback Redis instance.

```bash
.venv/bin/python -m pip install -e '.[backend]'
mkdir -p data/backend/redis data/backend/inputs
redis-server --bind 127.0.0.1 --protected-mode yes --port 6379 \
  --appendonly yes --appendfsync everysec --dir "$PWD/data/backend/redis"
```

In another terminal at the repository root:

```bash
export PYTHONPATH=src
cp examples/maker-capture.jsonl data/backend/inputs/synthetic.jsonl
.venv/bin/python apps/backend/worker.py health
.venv/bin/python apps/backend/worker.py submit synthetic.jsonl --job-id synthetic-01
.venv/bin/python apps/backend/worker.py worker --once
.venv/bin/python apps/backend/worker.py status synthetic-01
```

The sample creates 30 comparison cases. Use the `report` path from completed
status to open its summary under `data/backend/`. Status is one of `queued`,
`running`, `completed`, or `failed`. A failed job retains an artifact path.
Reusing a job ID returns its existing status when all input and implementation
hashes match. Use a fresh ID for an intentional rerun. Keep input files
immutable after submission. The worker accepts one JSONL capture up to 128 MiB.

Queue a different experiment by copying its JSON into `data/backend/inputs/`.
For a configuration in recorded-fee mode, put the matching saved fee file
there too and supply `--fees FEE_FILE.json`. The worker checks that the
configuration, capture and fee hashes match the submission, and the existing
simulator validates the fee metadata against the capture.

```bash
cp experiments/maker.json data/backend/inputs/comparison.json
.venv/bin/python apps/backend/worker.py submit synthetic.jsonl \
  --config comparison.json --job-id comparison-01
.venv/bin/python apps/backend/worker.py jobs --state queued
.venv/bin/python apps/backend/worker.py health
```

`jobs` scans one Redis page and sorts that page by submission time. Pass the
returned `next_cursor` to `--cursor` until it is null. A filter can return an
empty page with a cursor. Redis scans can return duplicates while jobs are
changing, so match rows by ID. `--count` is a Redis scan hint.

`health` reports queued deliveries, pending deliveries, saved job records
and whether a worker holds the local lock. A pending delivery with the lock
free indicates interrupted work. A held lock confirms the worker is running.
It does not measure progress within an individual comparison.

For an existing queue, run `health --check-persistence` to read Redis's
append-only file status alongside queue health. The command exits nonzero if
Redis reports AOF disabled, its last AOF write failed, or the server does
not expose the fields. An `ok` status reports the last write. The server's
[AOF sync policy](https://redis.io/docs/latest/management/persistence/) still
sets when Redis flushes its own writes to disk.

To process jobs continuously, run `worker` without `--once`, or use PM2:

```bash
pm2 start ecosystem.backend.config.js
pm2 logs kq-research-worker --nostream
pm2 stop kq-research-worker
```

The CLI and PM2 share `KQ_BACKEND_ROOT`, `KQ_BACKEND_NAMESPACE`, and
`KQ_BACKEND_REDIS_PORT`. Set the port if your dedicated Redis instance uses
a different one. Use a distinct artifact directory and namespace for an
isolated test. One worker can hold the artifact-directory lock at a time.
An interrupted delivery resumes before new jobs. A finished report is
reused if the process stopped immediately before acknowledging it. An
unfinished attempt stays on disk and gets a new attempt directory.
The worker flushes each attempt and its published result before acknowledging
the delivery. If flushing fails, the delivery remains pending. On restart,
the worker verifies a published report with a manifest and retries the flush
before acknowledging it. A damaged published report leaves the delivery
pending for inspection. Use `jobs --state running` to locate that job and
`verify JOB_ID` to check the files before restarting the worker.

Continuous workers keep their local lock through Redis connection failures
and retry every five seconds after a failed connection attempt. Look for
`worker_redis_unavailable` in PM2 logs and use `health` once Redis is back.
Pending jobs resume before new work after reconnecting. `worker --once`
returns an error on a connection failure.

Keep the Redis instance and job directory local to one host. Retain both
the AOF and artifact directory across restarts. The tested recovery covers
worker process interruptions and Redis restarts with persisted state.
Use a [queue checkpoint](#back-up-and-restore-a-queue) for portable recovery.
An optional [local schedule](#schedule-checkpoints) automates creation.
Retention stays operator-managed.

### Jobs in the dashboard

After initializing the queue with `worker.py health` or starting the worker,
launch the dashboard with the same backend environment:

```bash
KQ_DASHBOARD_BACKEND=1 make dashboard
# Or start the supervised viewer
KQ_DASHBOARD_BACKEND=1 pm2 start ecosystem.dashboard.config.js
```

Open `http://127.0.0.1:8765/jobs`. The Jobs view displays queue health, state
filters, pending deliveries and the relative path of a finished report.
Refresh to read a new snapshot. Queues remain CLI-managed. The optional
view reads Redis without creating a namespace and only serves status
fields. The paired replay page still uses its own local run list.

To run the Redis integration test against a dedicated test instance:

```bash
KQ_TEST_REDIS_PORT=6379 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_backend*.py' -v
```

### Verify a saved report

New completed jobs include a report manifest. Verify one with the same
artifact root used by the worker:

```bash
PYTHONPATH=src .venv/bin/python apps/backend/worker.py verify synthetic-01
```

Verification reads the published result and report directory on disk, so
Redis can be stopped. It checks each report file and lists missing,
modified or unexpected files. Python bytecode caches from replays are
ignored. Save the `report_manifest_sha256` from `status` at completion and
pass it with `--expected-sha256` when checking a transferred report.
Older jobs with no manifest return `legacy` and exit nonzero. A match
establishes file integrity against the manifest. Keep the original capture
and fee records separately when preserving a reproducible dataset.

### Back up and restore a queue

Stop the worker for this artifact root. Leave Redis up to create the
checkpoint. Submissions made after the queue snapshot stay in the original
queue. The destination must be a new directory outside the active runtime root.

```bash
export PYTHONPATH=src
pm2 stop kq-research-worker
.venv/bin/python -m apps.backend.checkpoint create data/checkpoints/research-20261213
.venv/bin/python -m apps.backend.checkpoint verify data/checkpoints/research-20261213
```

The checkpoint contains job status, queued and pending deliveries, referenced
inputs and run artifacts. It verifies existing completed report manifests,
reports unavailable inputs for jobs with a published result, and requires
original inputs for unfinished work. Keep the directory private because it
contains capture data. Store a copy on independent storage when planning for
disk loss. Save the returned `manifest_sha256` separately and use
`--expected-sha256` when verifying or restoring a transferred checkpoint.

Point to an available dedicated Redis instance when restoring. Use a new
namespace and directory. This example uses the existing local Redis server
to verify recovery in isolation:

```bash
.venv/bin/python -m apps.backend.checkpoint --namespace research-drill \
  --root data/backend-drill restore data/checkpoints/research-20261213
.venv/bin/python apps/backend/worker.py --namespace research-drill --root data/backend-drill health
.venv/bin/python apps/backend/worker.py --namespace research-drill --root data/backend-drill worker --once
```

Restore requeues outstanding deliveries in saved order and preserves all
attempt artifacts. A job with a published result can reuse that result.
Use the same implementation and default experiment configuration as the
snapshot before starting unfinished jobs. Add `--check-resume` to
`checkpoint verify` to list queued jobs that need another checkout.
Add `--require-resumable` to `checkpoint restore` to stop before publication
when any unfinished job would fail those checks. A job with a published
result can be acknowledged without rerunning its original implementation.
Historical report paths inside
saved summaries remain as originally recorded. Report locations in job
status stay relative to the new root. If Redis changes during publication,
the command fails, preserves the existing queue, and leaves the copied tree
for inspection. Checkpoint creation and restore flush the staged files,
directories, and any newly created destination ancestors. A filesystem sync
error stops publication of restored Redis state.
These checks do not replace an off-host copy or test physical power loss.
Checkpoint verification itself runs without Redis.

### Schedule checkpoints

Choose an existing archive directory outside the worker root. Use independent
storage for recovery from disk loss. The PM2 worker checks the schedule between
comparisons and during idle polling. It holds the worker lock during the copy,
so a large checkpoint can delay the next job. The first launch attempts a
checkpoint. Restarts resume the saved schedule. Later attempts are due one
hour after the previous success by default. A failed
attempt is logged and retried within the configured interval or 60 seconds,
whichever is shorter. The worker continues running jobs in the meantime.
When there are no changes, the worker verifies and reuses its last checkpoint.
That avoids another full write and still reads both the current files and
the backed-up files while holding the worker lock. The Jobs page shows the
verification time separately from the last full copy.

```bash
export KQ_BACKEND_CHECKPOINT_DIR="$PWD/data/checkpoints/scheduled"
export KQ_BACKEND_CHECKPOINT_INTERVAL_SECONDS=3600
export KQ_BACKEND_CHECKPOINT_RESERVE_MIB=1024
mkdir -p "$KQ_BACKEND_CHECKPOINT_DIR"
pm2 start ecosystem.backend.config.js
PYTHONPATH=src .venv/bin/python -m apps.backend.scheduled_worker --status
```

When enabling or disabling scheduling on an existing PM2 registration, use
`pm2 delete kq-research-worker` and start the ecosystem again with the desired
environment. For an interval change within scheduled mode, use
`pm2 restart ecosystem.backend.config.js --update-env`. Keep the existing
Redis port, queue namespace, and worker root when changing the schedule.
The reserve is optional and defaults to zero. A new copy stops before its
writes cross the configured allowance. Reusing an existing copy needs no
new archive space. The check leaves headroom for the worker to keep running,
but cannot reserve space against other writers.

The Jobs page shows the last successful checkpoint time and reports failed,
interrupted, or overdue attempts separately from queue health. The page
still shows saved checkpoint status during a Redis outage. The `--status`
command reads the full receipt without Redis. Successful checkpoints use
the same format and verification command as manual ones.

### Inspect the archive and plan retention

The inventory reports checkpoint ages, logical bytes listed in the manifests,
and free disk space. Compare each `manifest_bytes` with `manifest_limit_bytes`
to track how much metadata the checkpoint can still hold. The 16 MiB limit
covers job records and file hashes. A checkpoint over that limit fails before
publication, and the worker continues processing the queue. Inventory reads
metadata by default. Use `--verify` to read all listed files and check their
contents.

```bash
PYTHONPATH=src .venv/bin/python -m apps.backend.archive "$KQ_BACKEND_CHECKPOINT_DIR"
PYTHONPATH=src .venv/bin/python -m apps.backend.archive "$KQ_BACKEND_CHECKPOINT_DIR" --keep-last 3
```

`--keep-last` verifies the archive and prepares a dry-run plan. Keep an
archive directory dedicated to one runtime. The plan keeps at least the
requested number of recent verified checkpoints per namespace. It only
marks an older checkpoint as a candidate if a newer retained checkpoint
contains every listed file with the same bytes and the same job submissions.
It preserves checkpoints with unique inputs, extra files, or failed
verification. Invalid checkpoints are listed separately and cause a nonzero
exit. The command changes no files. Review the candidate list, recovery
dates and your off-host copies before managing retention.

### Rehearse a cold restore

Run the drill from the repository root after installing the backend extra
and Redis. If necessary, set `REDIS_SERVER` to the path to the executable.

```bash
make recovery-drill
```

The drill starts disposable Redis instances over private temporary Unix
sockets and uses the synthetic maker capture. It stops the source instance
and moves the original artifact directory before restoring. It verifies the
completed report, checks that an empty interrupted attempt survived, and
completes the outstanding job on its second attempt. Production services and
credentials are outside the drill's scope.

## Future infrastructure

- For live distribution with [Redis Streams](https://redis.io/docs/latest/develop/data-types/streams/),
  each strategy needing
  every event needs its own consumer group. Keep raw captures and timestamps
  on disk. Record sequence gaps, deduplicate redelivery, and reject stale books
  after reconnect. Keep the existing execution journal and single-writer lock.
- Before [EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/using-regions-availability-zones.html)
  deployment, measure p50/p95/p99 feed delay, request time, processing time,
  disconnect rate and disk growth by venue from candidate locations. Compare
  them to quote expiry and observed edge decay. A single host adds a failure
  point. Test recovery from a stopped process before considering longer runs.
- EC2 deployment remains deferred.

## Venue list from the team

| Venue | Current research status | Next evidence needed |
| --- | --- | --- |
| Kalshi | Public books, prints, settlements and demo-only execution | Receipt-timed BRTI for within-window forecasting |
| Polymarket | Public international Gamma metadata and BTC settlements | Synchronized books, fills, fee tiers and reward eligibility |
| Polymarket US | Separate LB Trading financial history | Its own API, contract and incentive rules |
| Novig and ProphetX | LB Trading financial histories only | Market identifiers, commissions, payout and void rules for each |
| Juke and Lean | Team-reported beta access in progress | Confirm exact products, API documentation and permitted data for each |

Keep each venue's identity and payout conventions separate. A listing on a
venue does not establish an API entitlement. For future access, use local
configuration paths and per-person credentials. The execution adapter remains
restricted to Kalshi demo. No new account access is required for this study.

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

Use a focused branch (`git switch -c feat/research-report`). Keep tests with
the behavior they verify and use a short imperative commit subject with
supporting detail in the body. Run `git status --short` and `make check`
before committing. Follow [the repository working instructions](../AGENTS.md)
for commit authorization.

## Checks

GitHub Actions is configured to run offline tests, a synthetic maker comparison,
and a synthetic forecast evaluation on Linux/macOS and Python 3.11/3.14.
It also runs the backend integration test against a disposable Redis service on Linux.
Actions use release commit pins and read-only permissions.
CI needs no account secrets, collects no live data and sends no orders. The matrix
is configured here; hosted success is unverified until actual Actions runs pass.
