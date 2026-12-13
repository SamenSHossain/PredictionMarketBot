"""Serve a local, read-only dashboard for paired game replay artifacts."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import stat

MAX_BYTES = 1024 * 1024
ASSETS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/jobs': ('jobs.html', 'text/html; charset=utf-8'),
    '/dashboard.css': ('dashboard.css', 'text/css; charset=utf-8'),
    '/dashboard.js': ('dashboard.js', 'text/javascript; charset=utf-8'),
    '/jobs.js': ('jobs.js', 'text/javascript; charset=utf-8'),
}
HERE = Path(__file__).resolve().parent
HASH = re.compile(r'[a-f0-9]{64}')
KEY = re.compile(r'[a-z][a-z0-9_]{0,31}')
ARTIFACT_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError)


def read_json(path):
    # Check the opened file so replacing a report with a pipe cannot block a request.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('Expected a regular JSON file')
        raw = handle.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('JSON file exceeds 1 MiB')
    value = json.loads(raw)
    if not isinstance(value, dict) or type(value.get('schema_version')) is not int or value['schema_version'] != 1:
        raise ValueError('Unsupported artifact format')
    return value, hashlib.sha256(raw).hexdigest()


def artifact(root, name):
    path = Path(name)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('Use paths relative to the dashboard configuration')
    path = (root / path).resolve()
    if not path.is_relative_to(root) or path.suffix != '.json':
        raise ValueError('Expected a JSON file inside the configured directory')
    return path


def as_count(value):
    if type(value) is not int or value < 0:
        raise ValueError('Invalid observation count')
    return value


def as_decimal(value, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('Expected a decimal string')
    result = Decimal(value)
    if not result.is_finite() or abs(result) > 10**12:
        raise ValueError('Invalid decimal')
    return value


def case_key(row):
    key = row['stress'], row['mode']
    if not all(isinstance(value, str) and KEY.fullmatch(value) for value in key):
        raise ValueError('Invalid case key')
    return key


def replay_view(report):
    event = report['plan']['event']
    start = datetime.fromisoformat(report['plan']['started_at'])
    fingerprint = report['implementation_sha256']
    if not (isinstance(event, str) and re.fullmatch(r'[A-Z0-9-]{1,100}', event)
            and start.tzinfo is not None and HASH.fullmatch(fingerprint)
            and type(report['complete']) is bool and len(report['capture_quality']) == 2
            and 0 < len(report['cases']) <= 100):
        raise ValueError('Invalid paired replay')
    quality = []
    for ticker, counts in sorted(report['capture_quality'].items()):
        if not re.fullmatch(re.escape(event) + r'-[A-Z0-9]+', ticker) or type(counts['complete']) is not bool:
            raise ValueError('Invalid capture quality')
        quality.append({'ticker': ticker, 'complete': counts['complete'],
                        **{key: as_count(counts[key]) for key in ('attempted', 'failed', 'missing')}})
    if report['complete'] != all(row['complete'] for row in quality):
        raise ValueError('Inconsistent capture status')
    cases = {}
    for row in report['cases']:
        stress, mode = case_key(row)
        if (stress, mode) in cases:
            raise ValueError('Duplicate replay case')
        cases[stress, mode] = {
            'stress': stress, 'mode': mode,
            **{key: as_decimal(row[key]) for key in ('contracts', 'fees', 'absolute_contract_seconds',
                                                    'peak_exposure', 'end_exposure', 'worst_winner_pnl',
                                                    'marked_contracts')},
            'markout': as_decimal(row['mean_markout_per_contract'], optional=True),
        }
    # Reference paired book availability is shared by the policies.
    valid = as_count(report['cases'][0]['counts'].get('valid', 0))
    rounds = as_count(report['rounds'])
    if valid > rounds:
        raise ValueError('Invalid usable pair count')
    return {'event': event, 'started_at': start.astimezone(timezone.utc).isoformat(),
            'complete': report['complete'], 'quality': quality,
            'rounds': rounds, 'usable_pairs': valid, 'prints': as_count(report['prints_after_initial_round']),
            'late_excluded': as_count(report['late_excluded']), 'fingerprint': fingerprint}, cases


def settlement_view(score, replay, digest, cases):
    if (score['summary_sha256'] != digest or score['event'] != replay['event']
            or score['complete'] is not replay['complete']
            or score['winner'] not in {row['ticker'] for row in replay['quality']}
            or not HASH.fullmatch(score['outcome_sha256']) or len(score['cases']) != len(cases)):
        raise ValueError('Score does not match the replay')
    settled = {}
    for row in score['cases']:
        key = case_key(row)
        if key in settled or any(Decimal(row[k]) != Decimal(cases[key][k]) for k in ('contracts', 'fees')):
            raise ValueError('Score case does not match the replay')
        settled[key] = {k: as_decimal(row[k], optional=(k != 'settled_pnl')) for k in
                        ('settled_pnl', 'net_cents_per_contract', 'break_even_credit_cents_per_contract')}
    return settled


def load_runs(config):
    manifest, _ = read_json(config)
    entries = manifest['runs']
    if not isinstance(entries, list) or len(entries) > 24:
        raise ValueError('Expected up to 24 runs')
    labels = set()
    runs = []
    for entry in entries:
        label = entry['label']
        if not isinstance(label, str) or not label.strip() or len(label) > 60 or label in labels:
            raise ValueError('Run labels must be unique and 1–60 characters')
        labels.add(label)
        status = {'label': label}
        try:
            report, digest = read_json(artifact(config.parent, entry['summary']))
            replay, cases = replay_view(report)
        except FileNotFoundError:
            runs.append({**status, 'state': 'pending'})
            continue
        except ARTIFACT_ERRORS:
            runs.append({**status, 'state': 'unavailable'})
            continue
        status.update(replay, state='ready' if replay['complete'] else 'partial', settlement='unscored')
        if entry.get('score') is not None:
            try:
                score, _ = read_json(artifact(config.parent, entry['score']))
                settled = settlement_view(score, replay, digest, cases)
            except FileNotFoundError:
                status['settlement'] = 'pending'
            except ARTIFACT_ERRORS:
                status['settlement'] = 'mismatch'
            else:
                status.update(settlement='verified', winner=score['winner'], outcome_sha256=score['outcome_sha256'])
                for key, row in cases.items():
                    row.update(settled[key])
        runs.append({**status, 'cases': list(cases.values())})
    return runs


class DashboardServer(HTTPServer):
    def __init__(self, port, config, job_view=None):
        self.config = config.resolve()
        self.job_view = job_view
        super().__init__(('127.0.0.1', port), DashboardHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = 'ResearchDashboard'

    def log_message(self, format, *args):
        # Request lines can contain arbitrary input. PM2 records startup and exit.
        pass

    def respond(self, status, content_type, payload):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def json_response(self, status, value):
        self.respond(status, 'application/json; charset=utf-8', json.dumps(value, allow_nan=False).encode())

    def do_GET(self):
        port = self.server.server_port
        hosts = [f'127.0.0.1:{port}', f'localhost:{port}']
        host_headers = self.headers.get_all('Host', [])
        path, _, query = self.path.partition('?')
        if (len(host_headers) != 1 or host_headers[0] not in hosts
                or self.headers.get('Sec-Fetch-Site') == 'cross-site'
                or self.headers.get('Origin') not in (None, *(f'http://{host}' for host in hosts))):
            self.json_response(403, {'error': 'Local browser access only'})
        elif self.path == '/healthz':
            self.json_response(200, {'status': 'ok'})
        elif path == '/api/jobs':
            if self.server.job_view is None:
                self.json_response(503, {'error': 'Job view disabled. Start the dashboard with KQ_DASHBOARD_BACKEND=1.'})
            else:
                self.json_response(*self.server.job_view.page(query))
        elif self.path == '/api/runs':
            try:
                runs = load_runs(self.server.config)
            except FileNotFoundError:
                self.json_response(503, {'error': 'Dashboard configuration is missing'})
            except ARTIFACT_ERRORS:
                self.json_response(503, {'error': 'Dashboard configuration is invalid'})
            else:
                self.json_response(200, {'runs': runs})
        elif self.path in ASSETS:
            name, content_type = ASSETS[self.path]
            self.respond(200, content_type, (HERE / name).read_bytes())
        else:
            self.json_response(404, {'error': 'Route not found'})

    do_HEAD = do_GET


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('data/research-dashboard.json'))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--jobs', action='store_true', default=os.environ.get('KQ_DASHBOARD_BACKEND') == '1',
                        help='Enable the read-only Redis job view')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('Port must be between 0 and 65535')
    view = None
    if args.jobs:
        try:
            from apps.research.job_view import JobView
        except ImportError:
            parser.error('Job view needs the backend extra and the repository on PYTHONPATH')
        try:
            redis_port = int(os.environ.get('KQ_BACKEND_REDIS_PORT', '6379'))
            if not 1 <= redis_port <= 65535:
                raise ValueError
        except ValueError:
            parser.error('Redis port must be between 1 and 65535')
        view = JobView(Path(os.environ.get('KQ_BACKEND_ROOT', 'data/backend')),
                       os.environ.get('KQ_BACKEND_NAMESPACE', 'research'), redis_port)
    try:
        with DashboardServer(args.port, args.config, view) as server:
            print(f'Research dashboard at http://127.0.0.1:{server.server_port}', flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except OSError as error:
        parser.exit(1, f'Dashboard could not start: {error.strerror}\n')


if __name__ == '__main__':
    raise SystemExit(main())
