"""Rehearse a cold restore using synthetic jobs and two disposable Redis instances."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from .checkpoint import create_checkpoint, read_checkpoint, restore_checkpoint, verify_files
from .worker import PROJECT, JobError, Queue, audit_report, run_job, worker_lock

SYNTHETIC = PROJECT / 'examples/maker-capture.jsonl'


@contextmanager
def disposable_redis(binary, folder):
    folder.mkdir()
    # Use a private Unix socket. A drill cannot connect to a configured TCP Redis instance.
    socket = folder / 'r.sock'
    with (folder / 'redis.log').open('wb') as log:
        process = subprocess.Popen(
            [binary, '--port', '0', '--unixsocket', str(socket), '--unixsocketperm', '700',
             '--dir', str(folder), '--save', '', '--appendonly', 'no', '--daemonize', 'no'],
            stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            with Redis(unix_socket_path=str(socket), socket_timeout=0.5, decode_responses=True,
                       retry=Retry(NoBackoff(), 0)) as redis:
                deadline = time.monotonic() + 5
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        if redis.ping():
                            break
                    except RedisError:
                        time.sleep(0.05)
                else:
                    raise JobError('Disposable Redis failed to open its private socket')
                yield redis
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def execute_next(queue):
    delivery = queue.next_job()
    if delivery is None:
        raise JobError('Expected a synthetic delivery in the drill')
    return run_job(queue, *delivery)


def run_drill(binary, workspace):
    source = workspace / 'original'
    archive = workspace / 'checkpoint'
    recovered = workspace / 'recovered'
    (source / 'inputs').mkdir(parents=True)
    shutil.copyfile(SYNTHETIC, source / 'inputs/example.jsonl')
    with disposable_redis(binary, workspace / 'source-redis') as redis:
        queue = Queue(redis, 'drill-source', source)
        with worker_lock(source):
            queue.start()
            queue.submit('example.jsonl', 'completed')
            completed = execute_next(queue)
            if completed['state'] != 'completed':
                raise JobError('Synthetic baseline did not complete')
            queue.submit('example.jsonl', 'interrupted')
            message = queue.next_job()
            if message is None or message[1]['id'] != 'interrupted':
                raise JobError('Could not claim the synthetic interrupted job')
            queue.save(dict(queue.status('interrupted'), state='running', attempts=1))
            (source / 'runs/interrupted/attempt-1-interrupted').mkdir(parents=True)
        checkpoint = create_checkpoint(redis, 'drill-source', source, archive)

    # Make the original artifact path inaccessible during restore.
    source.rename(workspace / 'offline-original')
    checksum = checkpoint['manifest_sha256']
    manifest, checkpoint_path, _ = read_checkpoint(archive, checksum)
    verify_files(manifest, checkpoint_path)
    with disposable_redis(binary, workspace / 'restore-redis') as redis:
        restore_checkpoint(redis, 'drill-restored', recovered, archive, checksum, require_resumable=True)
        queue = Queue(redis, 'drill-restored', recovered, bind=False)
        if queue.status('completed') != completed:
            raise JobError('Restored terminal status differs from the original')
        audit = audit_report(recovered, 'completed', completed['report_manifest_sha256'])
        if audit['status'] != 'verified' or not (recovered / 'runs/interrupted/attempt-1-interrupted').is_dir():
            raise JobError('Restored report or empty attempt did not verify')
        with worker_lock(recovered):
            queue.start()
            resumed = execute_next(queue)
        if (resumed['id'], resumed['attempts'], resumed['state']) != ('interrupted', 2, 'completed'):
            raise JobError('Restored delivery did not complete on its second attempt')
        health = queue.health()
        if health['pending_deliveries'] or health['queued_deliveries']:
            raise JobError('Queue still contains synthetic deliveries after the restore drill')
    return {'status': 'verified', 'completed_report_files': audit['files_checked'],
            'checkpoint_files': checkpoint['files'], 'resumed_attempts': resumed['attempts'],
            'resumed_cases': resumed['cases']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--redis-server', default='redis-server', help='Redis executable for disposable instances')
    args = parser.parse_args()
    binary = shutil.which(args.redis_server)
    if not binary:
        parser.error('Install Redis or set --redis-server to its executable')
    try:
        # A short directory name keeps the Unix socket within common OS path limits.
        with TemporaryDirectory(prefix='kq-drill-') as directory:
            print(json.dumps(run_drill(binary, Path(directory).resolve())))
    except (JobError, OSError, RedisError) as error:
        parser.exit(1, f'Recovery drill failed. {error if isinstance(error, JobError) else type(error).__name__}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
