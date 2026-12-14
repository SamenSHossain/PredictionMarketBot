"""Run offline maker comparisons through a local Redis Streams queue."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from time import sleep
from uuid import uuid4

from redis import Redis
from redis.exceptions import (AuthenticationError, AuthorizationError, NoPermissionError, RedisError,
                              ResponseError, WatchError)
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

from kalshiquant.experiments import compare_captures, implementation_hash, validate_config

PROJECT = Path(__file__).resolve().parents[2]
CONFIG = PROJECT / 'experiments/maker.json'
GROUP = 'comparisons'
CONSUMER = 'local-worker'
MAX_CAPTURE_BYTES = 128 * 1024 * 1024
MAX_CONFIG_BYTES = 100_000
MAX_FEE_BYTES = 5_000_000
MAX_MANIFEST_BYTES = 1_000_000
RECONNECT_SECONDS = 5
IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
SHA256 = re.compile(r'[0-9a-f]{64}')
JOB_STATES = ('queued', 'running', 'completed', 'failed')
JOB_INPUTS = ('schema_version', 'id', 'kind', 'capture', 'input_sha256', 'config', 'config_sha256',
              'fees', 'fee_records_sha256', 'implementation_sha256')


class JobError(ValueError):
    """An operator-visible configuration or replay input problem."""


def namespace_keys(namespace):
    if not IDENTIFIER.fullmatch(namespace):
        raise JobError('Invalid queue namespace')
    stream = f'kq:{namespace}:jobs:v1'
    return stream, f'{stream}:states', f'{stream}:root'


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def open_input(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise JobError('Expected a regular input file')
        if limit is not None and metadata.st_size > limit:
            raise JobError('Input file exceeds the job size limit')
        yield source


def sync_file(handle):
    handle.flush()
    os.fsync(handle.fileno())


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def digest(path, limit):
    with open_input(path, limit) as source:
        if limit is None:
            return hashlib.file_digest(source, 'sha256').hexdigest()
        checksum = hashlib.sha256()
        remaining = limit
        while chunk := source.read(min(65536, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise JobError('Input file exceeds the job size limit')
            checksum.update(chunk)
        return checksum.hexdigest()


def read_configuration(path):
    with open_input(path, MAX_CONFIG_BYTES) as source:
        raw = source.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise JobError('Experiment configuration exceeds 100 KB')
    try:
        config = validate_config(json.loads(raw))
    except ValueError as error:
        raise JobError('Invalid experiment configuration') from error
    return config, hashlib.sha256(raw).hexdigest()


class Queue:
    def __init__(self, redis, namespace, root, *, bind=True):
        self.redis = redis
        self.root = root.resolve()
        self.stream, self.jobs, root_key = namespace_keys(namespace)
        if bind:
            redis.set(root_key, str(self.root), nx=True)
        current_root = redis.get(root_key)
        if current_root is None:
            raise JobError('The queue namespace has not been initialized')
        if current_root != str(self.root):
            raise JobError('Queue namespace is bound to another local artifact directory')

    def path(self, name, suffix='.jsonl'):
        relative = Path(name)
        path = (self.root / 'inputs' / relative).resolve()
        if (relative.is_absolute() or '..' in relative.parts
                or not path.is_relative_to(self.root / 'inputs')
                or path.suffix != suffix or not path.is_file()):
            raise JobError(f'Use a {suffix} file inside the runtime inputs directory')
        return path

    def relative_input(self, path):
        return path.relative_to(self.root / 'inputs').as_posix()

    def submit(self, capture, job_id, *, config_name=None, fees_name=None):
        if not IDENTIFIER.fullmatch(job_id):
            raise JobError('Invalid job ID')
        path = self.path(capture)
        config_path = CONFIG if config_name is None else self.path(config_name, '.json')
        config, config_hash = read_configuration(config_path)
        recorded = config.get('fees', {}).get('mode') == 'recorded'
        if recorded != (fees_name is not None):
            raise JobError('Supply --fees only with a configuration that uses recorded fees')
        spec = {'schema_version': 1, 'id': job_id, 'kind': 'maker-comparison',
                'capture': self.relative_input(path),
                'input_sha256': digest(path, MAX_CAPTURE_BYTES),
                'config_sha256': config_hash,
                'implementation_sha256': implementation_hash()}
        if config_name is not None:
            spec['config'] = self.relative_input(config_path)
        if fees_name is not None:
            fees = self.path(fees_name, '.json')
            spec.update(fees=self.relative_input(fees), fee_records_sha256=digest(fees, MAX_FEE_BYTES))
        queued = {**spec, 'state': 'queued', 'queued_at': now(), 'attempts': 0}
        while True:
            try:
                with self.redis.pipeline() as tx:
                    tx.watch(self.jobs)
                    existing = tx.hget(self.jobs, job_id)
                    if existing:
                        previous = json.loads(existing)
                        if any(previous.get(key) != spec.get(key) for key in JOB_INPUTS):
                            raise JobError('Job ID already names different inputs')
                        return previous
                    tx.multi()
                    tx.hset(self.jobs, job_id, json.dumps(queued))
                    tx.xadd(self.stream, {'id': job_id})
                    tx.execute()
                    return queued
            except WatchError:
                continue

    def status(self, job_id):
        if not IDENTIFIER.fullmatch(job_id):
            raise JobError('Invalid job ID')
        raw = self.redis.hget(self.jobs, job_id)
        if raw is None:
            raise JobError('Job ID was not found')
        return json.loads(raw)

    def jobs_page(self, cursor, count, state):
        cursor, values = self.redis.hscan(self.jobs, cursor=cursor, count=count)
        jobs = [json.loads(raw) for raw in values.values()]
        # Keep this a single Redis scan page. Sorting applies only within this response.
        selected = [job for job in jobs if state is None or job['state'] == state]
        selected.sort(key=lambda job: (job['queued_at'], job['id']), reverse=True)
        return {'jobs': selected, 'next_cursor': str(cursor) if cursor else None, 'scanned': len(jobs)}

    def health(self):
        with self.redis.pipeline() as tx:
            tx.xlen(self.stream)
            tx.xpending(self.stream, GROUP)
            tx.hlen(self.jobs)
            entries, pending, records = tx.execute(raise_on_error=False)
        if isinstance(entries, ResponseError):
            raise entries
        if isinstance(records, ResponseError):
            raise records
        group_ready = not isinstance(pending, ResponseError)
        if not group_ready and not str(pending).startswith('NOGROUP'):
            raise pending
        in_flight = pending['pending'] if group_ready else 0
        if in_flight > entries:
            raise JobError('Queue stream was trimmed while deliveries were pending')
        return {'status': 'ok', 'worker_lock_held': worker_active(self.root),
                'consumer_group_ready': group_ready, 'queued_deliveries': entries - in_flight,
                'pending_deliveries': in_flight, 'job_records': records}

    def aof_status(self):
        try:
            persistence = self.redis.info('persistence')
        except NoPermissionError:
            return 'unknown'
        enabled = persistence.get('aof_enabled')
        if enabled == 0:
            return 'disabled'
        if enabled == 1:
            write_status = persistence.get('aof_last_write_status')
            if write_status in ('ok', 'err'):
                return 'ok' if write_status == 'ok' else 'write_error'
        return 'unknown'

    def start(self):
        try:
            self.redis.xgroup_create(self.stream, GROUP, id='0', mkstream=True)
        except ResponseError as exc:
            if not str(exc).startswith('BUSYGROUP'):
                raise

    def next_job(self):
        # Only one worker owns this consumer. Its unacknowledged work comes first.
        for position, timeout in [('0', None), ('>', 1000)]:
            for _, messages in self.redis.xreadgroup(GROUP, CONSUMER, {self.stream: position},
                                                    count=1, block=timeout):
                if messages:
                    return messages[0]
        return None

    def save(self, job):
        self.redis.hset(self.jobs, job['id'], json.dumps(job))

    def finish(self, message, job):
        with self.redis.pipeline() as tx:
            tx.hset(self.jobs, job['id'], json.dumps(job))
            tx.xack(self.stream, GROUP, message)
            tx.xdel(self.stream, message)
            tx.execute()


@contextmanager
def worker_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.worker.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JobError('A worker is already running for this directory') from None
        yield


def worker_active(root):
    try:
        with (root / '.worker.lock').open('rb') as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def report_files(report):
    files = {}
    for path in sorted(report.rglob('*')):
        relative = path.relative_to(report)
        if '__pycache__' in relative.parts:
            continue
        if path.is_symlink():
            raise JobError('Report contains a symbolic link')
        if not path.is_dir():
            files[relative.as_posix()] = digest(path, None)
    return files


def write_report_manifest(attempt, report):
    files = report_files(report)
    if 'summary.json' not in files:
        raise JobError('The report summary is missing')
    manifest = {'schema_version': 1, 'files': files}
    raw = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode()
    if len(raw) > MAX_MANIFEST_BYTES:
        raise JobError('Report manifest exceeds 1 MB')
    (attempt / 'report-manifest.json').write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def read_job_record(path):
    if path.resolve() != path:
        raise JobError('Job record paths must stay in the run directory')
    with open_input(path, MAX_MANIFEST_BYTES) as handle:
        raw = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise JobError('Job record exceeds 1 MB')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise JobError('Invalid job record')
    return value, hashlib.sha256(raw).hexdigest()


def result_attempt(root, job_id, job):
    relative = Path(job['artifacts'])
    if len(relative.parts) != 3 or relative.parts[:2] != ('runs', job_id) or not relative.name.startswith('attempt-'):
        raise JobError('Result paths do not match the published attempt')
    attempt = root / relative
    if attempt.resolve() != attempt or not attempt.is_dir():
        raise JobError('Published attempt directory is missing or has moved')
    return attempt


def audit_report(root, job_id, expected=None):
    if not IDENTIFIER.fullmatch(job_id):
        raise JobError('Invalid job ID')
    directory = root.resolve() / 'runs' / job_id
    job, _ = read_job_record(directory / 'result.json')
    if job.get('id') != job_id or type(job.get('schema_version')) is not int or job['schema_version'] != 1:
        raise JobError('Result does not identify this job')
    if job.get('state') != 'completed':
        raise JobError('Only completed comparison reports can be verified')
    fingerprint = job.get('report_manifest_sha256')
    if fingerprint is None:
        return {'id': job_id, 'status': 'legacy', 'reason': 'No report manifest was recorded'}
    root = root.resolve()
    attempt = result_attempt(root, job_id, job)
    if job.get('report') != (attempt / 'report/summary.json').relative_to(root).as_posix():
        raise JobError('Report paths do not match the published attempt')
    manifest, actual = read_job_record(attempt / 'report-manifest.json')
    if actual != fingerprint or (expected is not None and actual != expected):
        return {'id': job_id, 'status': 'mismatch', 'reason': 'Manifest hash differs from the expected hash'}
    if (type(manifest.get('schema_version')) is not int or manifest['schema_version'] != 1
            or not isinstance(manifest.get('files'), dict) or 'summary.json' not in manifest['files']
            or not all(isinstance(value, str) and SHA256.fullmatch(value) for value in manifest['files'].values())):
        raise JobError('Invalid report manifest')
    report = attempt / 'report'
    if report.resolve() != report:
        raise JobError('Report path must stay in the run directory')
    saved = manifest['files']
    observed = report_files(report)
    missing = sorted(saved.keys() - observed.keys())
    unexpected = sorted(observed.keys() - saved.keys())
    changed = sorted(name for name in saved.keys() & observed.keys() if saved[name] != observed[name])
    return {'id': job_id, 'status': 'mismatch' if missing or unexpected or changed else 'verified',
            'manifest_sha256': actual, 'files_checked': len(observed),
            'missing': missing, 'unexpected': unexpected, 'changed': changed}


def sync_attempt(attempt):
    def scan_failed(error):
        raise error

    for directory, subdirs, files in os.walk(attempt, topdown=False, onerror=scan_failed):
        folder = Path(directory)
        if any((folder / name).is_symlink() for name in subdirs):
            raise JobError('Attempt contains a symbolic link')
        for name in files:
            with open_input(folder / name, None) as handle:
                sync_file(handle)
        sync_directory(folder)


def acknowledge_result(queue, message, job, parent):
    for directory in (parent, parent.parent, queue.root):
        sync_directory(directory)
    queue.finish(message, job)
    return job


def run_job(queue, message, fields):
    job = queue.status(fields['id'])
    if job['state'] in ('completed', 'failed'):
        queue.finish(message, job)
        return job
    parent = queue.root / 'runs' / job['id']
    parent.mkdir(parents=True, exist_ok=True)
    marker = parent / 'result.json'
    if marker.exists():
        # A previous attempt published the marker before Redis acknowledged the delivery.
        recovered, _ = read_job_record(marker)
        if (recovered.get('state') not in ('completed', 'failed')
                or any(recovered.get(key) != job.get(key) for key in (*JOB_INPUTS, 'queued_at'))):
            raise JobError('Existing job result belongs to a different submission')
        attempt = result_attempt(queue.root, job['id'], recovered)
        if recovered['state'] == 'completed':
            audit = audit_report(queue.root, job['id'])
            if audit['status'] == 'mismatch':
                raise JobError(f'Pending job report did not verify for {job["id"]}')
            if audit['status'] == 'legacy' and not (attempt / 'report/summary.json').is_file():
                raise JobError(f'Pending legacy job report is missing for {job["id"]}')
        sync_attempt(attempt)
        with open_input(marker, None) as handle:
            sync_file(handle)
        return acknowledge_result(queue, message, recovered, parent)
    job.update(state='running', attempts=job['attempts'] + 1, started_at=now())
    queue.save(job)
    attempt = parent / f"attempt-{job['attempts']}-{uuid4().hex[:8]}"
    attempt.mkdir()
    report = attempt / 'report'
    try:
        capture = queue.path(job['capture'])
        config_path = queue.path(job['config'], '.json') if 'config' in job else CONFIG
        config, config_hash = read_configuration(config_path)
        fees = queue.path(job['fees'], '.json') if 'fees' in job else None
        fees_hash = digest(fees, MAX_FEE_BYTES) if fees is not None else None
        if (digest(capture, MAX_CAPTURE_BYTES) != job['input_sha256']
                or config_hash != job['config_sha256']
                or fees_hash != job.get('fee_records_sha256')
                or implementation_hash() != job['implementation_sha256']):
            raise JobError('Capture, configuration, fees or implementation changed after submission')
        summary = compare_captures([capture], config, report, fee_records=fees)
        detail = json.loads((report / 'summary.json').read_bytes())
        if ([item['sha256'] for item in detail['datasets']] != [job['input_sha256']]
                or detail['implementation_sha256'] != job['implementation_sha256']
                or detail['fee_records_sha256'] != fees_hash):
            raise JobError('Comparison consumed different inputs than the queued job')
        if not summary['cases']:
            raise JobError('The capture did not produce any comparison cases')
        job.update(state='completed', report=str((report / 'summary.json').relative_to(queue.root)),
                   cases=summary['cases'], report_manifest_sha256=write_report_manifest(attempt, report))
    except (ValueError, OSError, ArithmeticError) as error:
        job.update(state='failed', error=str(error) if isinstance(error, JobError) else type(error).__name__)
    job.update(finished_at=now(), artifacts=str(attempt.relative_to(queue.root)))
    staged = attempt / 'result.json'
    staged.write_text(json.dumps(job, indent=2) + '\n', encoding='utf-8')
    sync_attempt(attempt)
    staged.replace(marker)
    sync_directory(attempt)
    return acknowledge_result(queue, message, job, parent)


def _process_jobs(queue, *, once=False, before_next=None):
    queue.start()
    while True:
        if before_next is not None:
            before_next()
        message = queue.next_job()
        result = run_job(queue, *message) if message else None
        if result:
            print(json.dumps(result), flush=True)
        if once:
            return int(result is not None and result['state'] == 'failed')


def work(queue, *, once=False, before_next=None):
    with worker_lock(queue.root):
        return _process_jobs(queue, once=once, before_next=before_next)


def serve_worker(redis, namespace, root, *, schedule_for=None):
    """Keep the local worker lock while waiting for a transient Redis failure."""
    namespace_keys(namespace)
    root = root.resolve()
    with worker_lock(root):
        while True:
            try:
                queue = Queue(redis, namespace, root)
                schedule = schedule_for(queue) if schedule_for is not None else None
                return _process_jobs(queue, before_next=schedule)
            except (AuthenticationError, AuthorizationError):
                raise
            except (RedisConnectionError, RedisTimeoutError) as error:
                print(json.dumps({'event': 'worker_redis_unavailable', 'error': type(error).__name__}),
                      file=sys.stderr, flush=True)
                sleep(RECONNECT_SECONDS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=os.environ.get('KQ_BACKEND_ROOT', 'data/backend'))
    parser.add_argument('--namespace', default=os.environ.get('KQ_BACKEND_NAMESPACE', 'research'))
    parser.add_argument('--redis-port', type=int, default=os.environ.get('KQ_BACKEND_REDIS_PORT', '6379'))
    commands = parser.add_subparsers(dest='command', required=True)
    submit = commands.add_parser('submit', help='Queue a saved capture from the runtime inputs directory')
    submit.add_argument('capture')
    submit.add_argument('--job-id')
    submit.add_argument('--config', help='Experiment JSON relative to the runtime inputs directory')
    submit.add_argument('--fees', help='Recorded fee JSON relative to the runtime inputs directory')
    status = commands.add_parser('status', help='Show job status and artifact paths')
    status.add_argument('job_id')
    verify = commands.add_parser('verify', help='Verify a completed report on disk without Redis')
    verify.add_argument('job_id')
    verify.add_argument('--expected-sha256', help='Previously saved manifest SHA-256')
    jobs = commands.add_parser('jobs', help='Scan the job history one Redis page at a time')
    jobs.add_argument('--cursor', default=0, type=int)
    jobs.add_argument('--count', default=25, type=int, help='Redis scan size hint')
    jobs.add_argument('--state', choices=JOB_STATES)
    worker = commands.add_parser('worker', help='Process queued jobs')
    worker.add_argument('--once', action='store_true', help='Process at most one job then exit')
    health = commands.add_parser('health', help='Check the Redis connection and directory binding')
    health.add_argument('--check-persistence', action='store_true',
                        help='Check that the existing queue has Redis AOF enabled with a healthy write status')
    args = parser.parse_args()
    if not 1 <= args.redis_port <= 65535:
        parser.error('Redis port must be between 1 and 65535')
    if args.command == 'jobs' and (not 0 <= args.cursor < 2**64 or not 1 <= args.count <= 100):
        jobs.error('Use an unsigned 64-bit cursor and a count from 1 to 100')
    if args.command == 'verify':
        if args.expected_sha256 is not None and not SHA256.fullmatch(args.expected_sha256):
            verify.error('Use a lowercase SHA-256 digest')
        try:
            result = audit_report(args.root, args.job_id, args.expected_sha256)
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            parser.exit(1, f'Verification failed. {error if isinstance(error, JobError) else type(error).__name__}\n')
        print(json.dumps(result))
        return int(result['status'] != 'verified')
    try:
        with Redis(host='127.0.0.1', port=args.redis_port, decode_responses=True, socket_timeout=5) as redis:
            if args.command == 'worker' and not args.once:
                return serve_worker(redis, args.namespace, args.root)
            check_persistence = args.command == 'health' and args.check_persistence
            queue = Queue(redis, args.namespace, args.root, bind=not check_persistence)
            if args.command == 'submit':
                print(json.dumps(queue.submit(args.capture, args.job_id or uuid4().hex,
                                              config_name=args.config, fees_name=args.fees)))
            elif args.command == 'status':
                print(json.dumps(queue.status(args.job_id)))
            elif args.command == 'jobs':
                print(json.dumps(queue.jobs_page(args.cursor, args.count, args.state)))
            elif args.command == 'health':
                result = queue.health()
                if check_persistence:
                    result['redis_aof'] = queue.aof_status()
                print(json.dumps(result))
                return int(check_persistence and result['redis_aof'] != 'ok')
            else:
                return work(queue, once=args.once)
    except KeyboardInterrupt:
        return 130
    except (RedisError, JobError, OSError) as error:
        parser.exit(1, f'Backend error. {error if isinstance(error, JobError) else type(error).__name__}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
