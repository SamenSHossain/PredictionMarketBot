"""Run the research worker with opt-in checkpoints between jobs."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError

from .checkpoint import create_locked_checkpoint
from .worker import JobError, namespace_keys, read_job_record, serve_worker, sync_directory, sync_file

DEFAULT_INTERVAL = 3600
MAX_INTERVAL = 31_536_000
MIB = 1024 * 1024
CHECKPOINT_ERRORS = (OSError, RedisError, ValueError, KeyError, TypeError, RecursionError)
EVENT_STATES = ('running', 'success', 'unchanged', 'failed')


def utc_now():
    return datetime.now(timezone.utc)


def status_file(root, namespace):
    namespace_keys(namespace)
    return root.resolve() / f'.checkpoint-{namespace}.json'


def read_status(path):
    try:
        record, _ = read_job_record(path)
    except FileNotFoundError:
        return None
    if (type(record.get('schema_version')) is not int or record['schema_version'] != 1
            or type(record.get('interval_seconds')) is not int or not 1 <= record['interval_seconds'] <= MAX_INTERVAL
            or not isinstance(record.get('archive'), str) or 'last_success' not in record):
        raise JobError('Invalid checkpoint status')
    for key in ('last_attempt', 'last_success'):
        entry = record.get(key)
        if entry is None and key == 'last_success':
            continue
        if not isinstance(entry, dict) or entry.get('state') not in EVENT_STATES:
            raise JobError('Invalid checkpoint attempt')
        if key == 'last_success' and entry['state'] != 'success':
            raise JobError('Invalid checkpoint success record')
        stamp = datetime.fromisoformat(entry['started_at'])
        finished = entry.get('finished_at')
        if stamp.tzinfo is None or (finished is not None and datetime.fromisoformat(finished).tzinfo is None):
            raise JobError('Checkpoint status timestamps must be timezone aware')
        if entry['state'] != 'running' and finished is None:
            raise JobError('Missing checkpoint completion time')
    if record['last_attempt']['state'] == 'success' and record['last_attempt'] != record['last_success']:
        raise JobError('Latest successful attempt does not match the success record')
    if record['last_attempt']['state'] == 'unchanged':
        if record['last_success'] is None or any(record['last_attempt'][key] != record['last_success'][key]
                                                  for key in ('name', 'manifest_sha256')):
            raise JobError('Reused checkpoint does not match the success record')
    return record


def publish_status(path, record):
    staged = None
    try:
        with NamedTemporaryFile('w', prefix='.checkpoint-status-', dir=path.parent,
                                encoding='utf-8', delete=False) as handle:
            staged = Path(handle.name)
            json.dump(record, handle, allow_nan=False)
            handle.write('\n')
            sync_file(handle)
        staged.replace(path)
        sync_directory(path.parent)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def display_status(root, namespace, worker_running, *, now=None):
    try:
        record = read_status(status_file(root, namespace))
    except CHECKPOINT_ERRORS:
        return {'state': 'unavailable'}
    if record is None:
        return {'state': 'unrecorded'}
    now = utc_now() if now is None else now
    success = record['last_success']
    attempt = record['last_attempt']
    state = attempt['state']
    if state == 'running' and worker_running is False:
        state = 'interrupted'
    if state in ('success', 'unchanged') and now > datetime.fromisoformat(attempt['finished_at']) + timedelta(
            seconds=record['interval_seconds']):
        state = 'overdue'
    return {'state': state, 'last_attempt_at': attempt['started_at'],
            'last_success_at': success['finished_at'] if success else None,
            **({'last_verified_at': attempt['finished_at']} if attempt['state'] == 'unchanged' else {})}


def log_event(state, **details):
    print(json.dumps({'event': 'checkpoint', 'state': state, **details}), flush=True)


class Schedule:
    def __init__(self, queue, namespace, archive, interval, *, reserve_mib=0, clock=utc_now, log=log_event):
        self.queue = queue
        self.namespace = namespace
        self.archive = archive.resolve()
        if self.archive.is_relative_to(queue.root):
            raise JobError('Scheduled checkpoints require a directory outside the worker root')
        self.interval = interval
        self.reserve_mib = reserve_mib
        self.clock = clock
        self.log = log
        self.path = status_file(queue.root, namespace)
        self.record = {'schema_version': 1, 'archive': str(self.archive),
                       'interval_seconds': interval, 'reserve_mib': reserve_mib,
                       'last_attempt': None, 'last_success': None}
        self.loaded = False
        self.next_due = None

    def load(self, now):
        self.loaded = True
        try:
            stored = read_status(self.path)
        except CHECKPOINT_ERRORS as exc:
            self.log('status_unavailable', error=type(exc).__name__)
            return
        if stored is None or stored['archive'] != str(self.archive):
            return
        self.record.update(last_attempt=stored['last_attempt'], last_success=stored['last_success'])
        if stored['interval_seconds'] != self.interval or stored.get('reserve_mib', 0) != self.reserve_mib:
            self.save()
        attempt = stored['last_attempt']
        if attempt['state'] == 'running':
            self.log('interrupted', started_at=attempt['started_at'])
            return
        finished = datetime.fromisoformat(attempt['finished_at'])
        if finished <= now:
            self.next_due = finished + self.delay(attempt['state'])

    def delay(self, state):
        return timedelta(seconds=min(self.interval, 60) if state == 'failed' else self.interval)

    def save(self):
        try:
            publish_status(self.path, self.record)
        except OSError as exc:
            self.log('status_unavailable', error=type(exc).__name__)

    def __call__(self):
        now = self.clock()
        if not self.loaded:
            self.load(now)
        if self.next_due is not None and now < self.next_due:
            return
        name = f'{self.namespace}-{now:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}'
        attempt = {'state': 'running', 'started_at': now.isoformat(), 'name': name}
        self.record['last_attempt'] = attempt
        self.save()
        try:
            if not self.archive.is_dir():
                raise JobError('Checkpoint archive is not available')
            result = create_locked_checkpoint(self.queue, self.namespace, self.archive / name,
                                              previous=self.record['last_success'],
                                              reserve_bytes=self.reserve_mib * MIB)
            attempt.update({key: result[key] for key in ('jobs', 'deliveries', 'files', 'manifest_sha256')},
                           omitted_inputs=len(result['omitted_inputs']), state='success')
            if 'reused' in result:
                attempt.update(state='unchanged', name=result['reused'])
        except CHECKPOINT_ERRORS as exc:
            attempt.update(state='failed', error=str(exc) if type(exc) is JobError else type(exc).__name__)
        finished = self.clock()
        attempt['finished_at'] = finished.isoformat()
        self.next_due = finished + self.delay(attempt['state'])
        if attempt['state'] == 'success':
            self.record['last_success'] = attempt
        self.save()
        self.log(**attempt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=os.environ.get('KQ_BACKEND_ROOT', 'data/backend'))
    parser.add_argument('--namespace', default=os.environ.get('KQ_BACKEND_NAMESPACE', 'research'))
    parser.add_argument('--redis-port', type=int, default=os.environ.get('KQ_BACKEND_REDIS_PORT', '6379'))
    parser.add_argument('--archive', type=Path, default=os.environ.get('KQ_BACKEND_CHECKPOINT_DIR'))
    parser.add_argument('--interval', type=int, default=os.environ.get(
        'KQ_BACKEND_CHECKPOINT_INTERVAL_SECONDS', str(DEFAULT_INTERVAL)))
    parser.add_argument('--reserve-mib', type=int, default=os.environ.get('KQ_BACKEND_CHECKPOINT_RESERVE_MIB', '0'),
                        help='Leave this much free space when writing a new checkpoint')
    parser.add_argument('--status', action='store_true', help='Read the last recorded schedule without Redis')
    args = parser.parse_args()
    try:
        if args.status:
            print(json.dumps(read_status(status_file(args.root, args.namespace))))
            return 0
        if args.archive is None or not 1 <= args.interval <= MAX_INTERVAL or not 1 <= args.redis_port <= 65535:
            parser.error('Set an archive directory, a positive interval up to one year, and a valid Redis port')
        if args.reserve_mib < 0:
            parser.error('Checkpoint reserve must be nonnegative MiB')
        with Redis(host='127.0.0.1', port=args.redis_port, decode_responses=True, socket_timeout=5) as redis:
            def schedule_for(queue):
                return Schedule(queue, args.namespace, args.archive, args.interval, reserve_mib=args.reserve_mib)

            return serve_worker(redis, args.namespace, args.root, schedule_for=schedule_for)
    except KeyboardInterrupt:
        return 130
    except CHECKPOINT_ERRORS as exc:
        parser.exit(1, f'Scheduled worker failed. {exc if type(exc) is JobError else type(exc).__name__}\n')


if __name__ == '__main__':
    raise SystemExit(main())
