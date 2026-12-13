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
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError, ResponseError, WatchError

from kalshiquant.experiments import compare_captures, implementation_hash, validate_config

PROJECT = Path(__file__).resolve().parents[2]
CONFIG = PROJECT / 'experiments/maker.json'
GROUP = 'comparisons'
CONSUMER = 'local-worker'
MAX_CAPTURE_BYTES = 128 * 1024 * 1024
MAX_CONFIG_BYTES = 100_000
MAX_FEE_BYTES = 5_000_000
IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
JOB_STATES = ('queued', 'running', 'completed', 'failed')
JOB_INPUTS = ('schema_version', 'id', 'kind', 'capture', 'input_sha256', 'config', 'config_sha256',
              'fees', 'fee_records_sha256', 'implementation_sha256')


class JobError(ValueError):
    """An operator-visible configuration or replay input problem."""


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def open_input(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise JobError('Expected a regular input file')
        if metadata.st_size > limit:
            raise JobError('Input file exceeds the job size limit')
        yield source


def digest(path, limit):
    with open_input(path, limit) as source:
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
        if not IDENTIFIER.fullmatch(namespace):
            raise JobError('Invalid queue namespace')
        self.redis = redis
        self.root = root.resolve()
        self.stream = f'kq:{namespace}:jobs:v1'
        self.jobs = f'{self.stream}:states'
        root_key = f'{self.stream}:root'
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


def run_job(queue, message, fields):
    job = queue.status(fields['id'])
    if job['state'] in ('completed', 'failed'):
        queue.finish(message, job)
        return job
    parent = queue.root / 'runs' / job['id']
    parent.mkdir(parents=True, exist_ok=True)
    marker = parent / 'result.json'
    if marker.exists():
        # The filesystem publish completed before Redis acknowledged this delivery.
        recovered = json.loads(marker.read_text(encoding='utf-8'))
        if any(recovered.get(key) != job.get(key) for key in (*JOB_INPUTS, 'queued_at')):
            raise JobError('Existing job result belongs to a different submission')
        queue.finish(message, recovered)
        return recovered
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
                   cases=summary['cases'])
    except (ValueError, OSError, ArithmeticError) as error:
        job.update(state='failed', error=str(error) if isinstance(error, JobError) else type(error).__name__)
    job.update(finished_at=now(), artifacts=str(attempt.relative_to(queue.root)))
    staged = attempt / 'result.json'
    staged.write_text(json.dumps(job, indent=2) + '\n', encoding='utf-8')
    staged.replace(marker)
    queue.finish(message, job)
    return job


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
    jobs = commands.add_parser('jobs', help='Scan the job history one Redis page at a time')
    jobs.add_argument('--cursor', default=0, type=int)
    jobs.add_argument('--count', default=25, type=int, help='Redis scan size hint')
    jobs.add_argument('--state', choices=JOB_STATES)
    worker = commands.add_parser('worker', help='Process queued jobs')
    worker.add_argument('--once', action='store_true', help='Process at most one job then exit')
    commands.add_parser('health', help='Check the Redis connection and directory binding')
    args = parser.parse_args()
    if not 1 <= args.redis_port <= 65535:
        parser.error('Redis port must be between 1 and 65535')
    if args.command == 'jobs' and (not 0 <= args.cursor < 2**64 or not 1 <= args.count <= 100):
        jobs.error('Use an unsigned 64-bit cursor and a count from 1 to 100')
    try:
        with Redis(host='127.0.0.1', port=args.redis_port, decode_responses=True, socket_timeout=5) as redis:
            queue = Queue(redis, args.namespace, args.root)
            if args.command == 'submit':
                print(json.dumps(queue.submit(args.capture, args.job_id or uuid4().hex,
                                              config_name=args.config, fees_name=args.fees)))
            elif args.command == 'status':
                print(json.dumps(queue.status(args.job_id)))
            elif args.command == 'jobs':
                print(json.dumps(queue.jobs_page(args.cursor, args.count, args.state)))
            elif args.command == 'health':
                print(json.dumps(queue.health()))
            else:
                with worker_lock(queue.root):
                    queue.start()
                    while True:
                        message = queue.next_job()
                        result = run_job(queue, *message) if message else None
                        if result:
                            print(json.dumps(result), flush=True)
                        if args.once:
                            return int(result is not None and result['state'] == 'failed')
    except KeyboardInterrupt:
        return 130
    except (RedisError, JobError, OSError) as error:
        parser.exit(1, f'Backend error. {error if isinstance(error, JobError) else type(error).__name__}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
