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

from kalshiquant.experiments import compare_captures, implementation_hash, load_experiment

PROJECT = Path(__file__).resolve().parents[2]
CONFIG = PROJECT / 'experiments/maker.json'
GROUP = 'comparisons'
CONSUMER = 'local-worker'
MAX_CAPTURE_BYTES = 128 * 1024 * 1024
IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')


class JobError(ValueError):
    """An operator-visible configuration or replay input problem."""


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise JobError('Expected a regular input file')
        if metadata.st_size > limit:
            raise JobError('Input file exceeds the job size limit')
        checksum = hashlib.sha256()
        remaining = limit
        while chunk := source.read(min(65536, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise JobError('Input file exceeds the job size limit')
            checksum.update(chunk)
        return checksum.hexdigest()


class Queue:
    def __init__(self, redis, namespace, root):
        if not IDENTIFIER.fullmatch(namespace):
            raise JobError('Invalid queue namespace')
        self.redis = redis
        self.root = root.resolve()
        self.stream = f'kq:{namespace}:jobs:v1'
        self.jobs = f'{self.stream}:states'
        root_key = f'{self.stream}:root'
        redis.set(root_key, str(self.root), nx=True)
        if redis.get(root_key) != str(self.root):
            raise JobError('Queue namespace is bound to another local artifact directory')

    def path(self, name):
        relative = Path(name)
        path = (self.root / 'inputs' / relative).resolve()
        if (relative.is_absolute() or '..' in relative.parts
                or not path.is_relative_to(self.root / 'inputs')
                or path.suffix != '.jsonl' or not path.is_file()):
            raise JobError('Use a saved JSONL capture in the runtime inputs directory')
        return path

    def submit(self, capture, job_id):
        if not IDENTIFIER.fullmatch(job_id):
            raise JobError('Invalid job ID')
        path = self.path(capture)
        spec = {'schema_version': 1, 'id': job_id, 'kind': 'maker-comparison',
                'capture': path.relative_to(self.root / 'inputs').as_posix(),
                'input_sha256': digest(path, MAX_CAPTURE_BYTES),
                'config_sha256': digest(CONFIG, 100000),
                'implementation_sha256': implementation_hash()}
        queued = {**spec, 'state': 'queued', 'queued_at': now(), 'attempts': 0}
        while True:
            try:
                with self.redis.pipeline() as tx:
                    tx.watch(self.jobs)
                    existing = tx.hget(self.jobs, job_id)
                    if existing:
                        previous = json.loads(existing)
                        if any(previous.get(key) != value for key, value in spec.items()):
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
        if any(recovered[key] != job[key] for key in ('id', 'input_sha256', 'config_sha256',
                                                       'implementation_sha256', 'queued_at')):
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
        if (digest(capture, MAX_CAPTURE_BYTES) != job['input_sha256']
                or digest(CONFIG, 100000) != job['config_sha256']
                or implementation_hash() != job['implementation_sha256']):
            raise JobError('Capture, configuration or implementation changed after submission')
        config = load_experiment(CONFIG)
        if digest(CONFIG, 100000) != job['config_sha256']:
            raise JobError('Configuration changed while loading')
        summary = compare_captures([capture], config, report)
        if digest(capture, MAX_CAPTURE_BYTES) != job['input_sha256']:
            raise JobError('Capture changed during comparison')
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
    status = commands.add_parser('status', help='Show job status and artifact paths')
    status.add_argument('job_id')
    worker = commands.add_parser('worker', help='Process queued jobs')
    worker.add_argument('--once', action='store_true', help='Process at most one job then exit')
    commands.add_parser('health', help='Check the Redis connection and directory binding')
    args = parser.parse_args()
    if not 1 <= args.redis_port <= 65535:
        parser.error('Redis port must be between 1 and 65535')
    try:
        with Redis(host='127.0.0.1', port=args.redis_port, decode_responses=True, socket_timeout=5) as redis:
            queue = Queue(redis, args.namespace, args.root)
            if args.command == 'submit':
                print(json.dumps(queue.submit(args.capture, args.job_id or uuid4().hex)))
            elif args.command == 'status':
                print(json.dumps(queue.status(args.job_id)))
            elif args.command == 'health':
                print(json.dumps({'status': 'ok' if redis.ping() else 'unavailable'}))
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
