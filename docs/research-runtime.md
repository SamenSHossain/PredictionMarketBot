# Research runtime and venue scope

## Local first

Use Python for collection, normalization, deterministic matching and offline
replay. Measure end-to-end delays before optimizing. A fast calculation on a
stale book still produces a stale decision.

[PM2](https://pm2.keymetrics.io/docs/usage/application-declaration/) is an
optional process supervisor. The checked-in ecosystem file runs one offline
Python report in fork mode. File watching and automatic restarts are disabled.
A failed study should keep its evidence and stop. PM2 startup success alone
does not establish that the Python report succeeded.

With the virtual environment, PM2 and the [saved study](cross-venue-windows.md)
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

## When additional infrastructure helps

- Introduce [Redis Streams](https://redis.io/docs/latest/develop/data-types/streams/)
  when independent consumers need the same live events. Each strategy needing
  every event needs its own consumer group. Keep raw captures and timestamps
  on disk. Record sequence gaps, deduplicate redelivery, and reject stale books
  after reconnect. Keep the existing execution journal and single-writer lock.
- Before [EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/using-regions-availability-zones.html)
  deployment, measure p50/p95/p99 feed delay, request time, processing time,
  disconnect rate and disk growth by venue from candidate locations. Compare
  them to quote expiry and observed edge decay. A single host adds a failure
  point. Test recovery from a stopped process before considering longer runs.
- Redis and EC2 remain unconfigured. The current research workload needs
  neither. No cloud resources were created.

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
