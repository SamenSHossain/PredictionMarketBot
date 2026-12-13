"""Create, verify and restore one local research queue checkpoint."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from redis import Redis
from redis.exceptions import RedisError, WatchError

from .worker import (IDENTIFIER, JOB_INPUTS, JOB_STATES, SHA256, JobError, Queue, namespace_keys,
                     now, open_input, read_job_record, worker_lock)

MANIFEST = 'checkpoint.json'
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
ACTIVE = ('queued', 'running')
INPUTS = {'capture': 'input_sha256', 'config': 'config_sha256', 'fees': 'fee_records_sha256'}


def relative(name):
    path = Path(name)
    if not path.parts or path.is_absolute() or '..' in path.parts or path.as_posix() != name:
        raise JobError('Checkpoint contains an invalid relative path')
    return path


def inside(root, path):
    candidate = root / path
    if candidate.resolve() != candidate:
        raise JobError('Checkpoint paths must be regular files under their directory')
    return candidate


def copy_hash(source, destination=None):
    checksum = hashlib.sha256()
    with open_input(source, None) as handle:
        if destination is None:
            return hashlib.file_digest(handle, 'sha256').hexdigest()
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open('xb') as output:
            while block := handle.read(1024 * 1024):
                output.write(block)
                checksum.update(block)
    return checksum.hexdigest()


def fresh_directory(path):
    path = path.parent.resolve() / path.name
    if path.exists() or path.is_symlink():
        raise JobError('Destination directory already exists')
    return path


def publish(stage, destination):
    # Reserve the name exclusively. rename publishes the staged files on the same filesystem.
    destination.mkdir(mode=0o700)
    stage.rename(destination)


def validate_jobs(jobs, deliveries):
    if not isinstance(jobs, dict) or not isinstance(deliveries, list):
        raise JobError('Invalid checkpoint queue records')
    active = set()
    for job_id, job in jobs.items():
        if (not IDENTIFIER.fullmatch(job_id) or not isinstance(job, dict)
                or type(job.get('schema_version')) is not int or job['schema_version'] != 1
                or job.get('id') != job_id or job.get('kind') != 'maker-comparison'
                or job.get('state') not in JOB_STATES or type(job.get('attempts')) is not int
                or job['attempts'] < 0 or not isinstance(job.get('queued_at'), str)
                or not isinstance(job.get('capture'), str)):
            raise JobError('Invalid checkpoint job')
        for field in ('input_sha256', 'config_sha256', 'implementation_sha256'):
            if not isinstance(job.get(field), str) or not SHA256.fullmatch(job[field]):
                raise JobError('Invalid checkpoint job input hash')
        if job['state'] in ACTIVE:
            active.add(job_id)
    if (any(not isinstance(item, str) for item in deliveries)
            or len(deliveries) != len(active) or set(deliveries) != active):
        raise JobError('Queue deliveries do not match active jobs')


def job_inputs(job):
    for field, hash_field in INPUTS.items():
        if field in job:
            checksum = job.get(hash_field)
            if not isinstance(checksum, str) or not SHA256.fullmatch(checksum):
                raise JobError('Missing checkpoint input hash')
            yield (Path('inputs') / relative(job[field])).as_posix(), checksum


def terminal_records(root, jobs, files):
    published = {}
    for job_id, job in jobs.items():
        marker = f'runs/{job_id}/result.json'
        if marker not in files:
            if job['state'] not in ACTIVE:
                raise JobError(f'Terminal result missing for {job_id}')
            continue
        saved, _ = read_job_record(inside(root, Path(marker)))
        if (saved.get('state') not in ('completed', 'failed')
                or any(saved.get(field) != job.get(field) for field in (*JOB_INPUTS, 'queued_at'))
                or (job['state'] not in ACTIVE and saved != job)):
            raise JobError(f'Disk result disagrees with queue status for {job_id}')
        if saved['state'] == 'completed':
            verify_published_report(root, job_id, saved, files)
        published[job_id] = saved
    return published


def verify_published_report(root, job_id, saved, files):
    attempt = relative(saved['artifacts'])
    report = attempt / 'report'
    if (len(attempt.parts) != 3 or attempt.parts[:2] != ('runs', job_id)
            or saved.get('report') != (report / 'summary.json').as_posix()
            or saved['report'] not in files):
        raise JobError(f'Published report is missing or misplaced for {job_id}')
    expected = saved.get('report_manifest_sha256')
    if expected is None:
        return
    manifest, actual = read_job_record(inside(root, attempt / 'report-manifest.json'))
    prefix = report.as_posix() + '/'
    archived = {name[len(prefix):]: value for name, value in files.items() if name.startswith(prefix)}
    if actual != expected or manifest.get('schema_version') != 1 or manifest.get('files') != archived:
        raise JobError(f'Published report files disagree with their manifest for {job_id}')


def copy_runs(root, stage, jobs):
    files = {}
    for job_id in jobs:
        run = inside(root, Path('runs') / job_id)
        for path in sorted(run.rglob('*')):
            relative_path = path.relative_to(root)
            if '__pycache__' in relative_path.parts:
                continue
            path = inside(root, relative_path)
            if not path.is_dir():
                files[relative_path.as_posix()] = copy_hash(path, stage / relative_path)
    return files


def copy_inputs(root, stage, jobs, published):
    files, omissions = {}, []
    for job_id, job in jobs.items():
        needs_inputs = job['state'] in ACTIVE and job_id not in published
        for name, expected in job_inputs(job):
            actual = files.get(name)
            if name not in files:
                source = inside(root, relative(name))
                try:
                    actual = copy_hash(source)
                except FileNotFoundError:
                    actual = None
                if actual == expected:
                    actual = copy_hash(source, stage / name)
                    if actual != expected:
                        raise JobError(f'Input changed while copying for {job_id}')
                    files[name] = actual
            if files.get(name) != expected:
                if needs_inputs:
                    raise JobError(f'Unfinished job {job_id} lacks its original input {name}')
                omissions.append({'id': job_id, 'path': name, 'reason': 'missing' if actual is None else 'hash_mismatch'})
    return files, omissions


def create_checkpoint(redis, namespace, root, destination):
    queue = Queue(redis, namespace, root, bind=False)
    with worker_lock(queue.root):
        return create_locked_checkpoint(queue, namespace, destination)


def create_locked_checkpoint(queue, namespace, destination):
    """Create a checkpoint while the caller holds the worker lock."""
    destination = fresh_directory(destination)
    if destination.is_relative_to(queue.root):
        raise JobError('Place the checkpoint outside the active artifact directory')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix='.checkpoint-') as scratch:
        stage = Path(scratch).resolve() / 'snapshot'
        stage.mkdir(mode=0o700)
        with queue.redis.pipeline() as tx:
            tx.hgetall(queue.jobs)
            tx.xrange(queue.stream)
            records, stream = tx.execute()
        jobs = {job_id: json.loads(raw) for job_id, raw in records.items()}
        deliveries = [fields['id'] for _, fields in stream]
        validate_jobs(jobs, deliveries)
        files = copy_runs(queue.root, stage, jobs)
        published = terminal_records(stage, jobs, files)
        inputs, omissions = copy_inputs(queue.root, stage, jobs, published)
        files.update(inputs)
        manifest = {'schema_version': 1, 'created_at': now(), 'namespace': namespace,
                    'jobs': jobs, 'deliveries': deliveries, 'files': files, 'omitted_inputs': omissions}
        raw = (json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
        if len(raw) > MAX_MANIFEST_BYTES:
            raise JobError('Checkpoint manifest exceeds 16 MiB')
        (stage / MANIFEST).write_bytes(raw)
        publish(stage, destination)
    return describe(manifest, hashlib.sha256(raw).hexdigest())


def describe(manifest, checksum):
    return {'jobs': len(manifest['jobs']), 'deliveries': len(manifest['deliveries']),
            'files': len(manifest['files']), 'omitted_inputs': manifest['omitted_inputs'],
            'manifest_sha256': checksum}


def read_checkpoint(source, expected):
    source = source.resolve()
    with open_input(inside(source, Path(MANIFEST)), MAX_MANIFEST_BYTES) as handle:
        raw = handle.read(MAX_MANIFEST_BYTES + 1)
    checksum = hashlib.sha256(raw).hexdigest()
    if len(raw) > MAX_MANIFEST_BYTES or (expected is not None and checksum != expected):
        raise JobError('Checkpoint manifest length or SHA-256 did not match')
    manifest = json.loads(raw)
    if (not isinstance(manifest, dict) or type(manifest.get('schema_version')) is not int
            or manifest['schema_version'] != 1 or not isinstance(manifest.get('files'), dict)
            or not isinstance(manifest.get('omitted_inputs'), list)):
        raise JobError('Invalid checkpoint manifest')
    validate_jobs(manifest.get('jobs'), manifest.get('deliveries'))
    inputs = {name for job in manifest['jobs'].values() for name, _ in job_inputs(job)}
    for name, value in manifest['files'].items():
        path = relative(name)
        run_file = len(path.parts) >= 3 and path.parts[0] == 'runs' and path.parts[1] in manifest['jobs']
        if (name not in inputs and not run_file) or not isinstance(value, str) or not SHA256.fullmatch(value):
            raise JobError('Unexpected file in checkpoint manifest')
    return manifest, source, checksum


def verify_files(manifest, source, stage=None):
    jobs, files = manifest['jobs'], manifest['files']
    for name, expected in files.items():
        path = relative(name)
        if copy_hash(inside(source, path), None if stage is None else stage / path) != expected:
            raise JobError(f'Checkpoint file hash did not match for {name}')
    published = terminal_records(source if stage is None else stage, jobs, files)
    for job_id in manifest['deliveries']:
        if job_id not in published and any(files.get(name) != value for name, value in job_inputs(jobs[job_id])):
            raise JobError(f'Checkpoint lacks original inputs for unfinished job {job_id}')


def restore_checkpoint(redis, namespace, destination, source, expected=None):
    stream, states, binding = namespace_keys(namespace)
    destination = fresh_directory(destination)
    manifest, source, checksum = read_checkpoint(source, expected)
    if destination.is_relative_to(source):
        raise JobError('Restore outside the checkpoint directory')
    if redis.exists(stream, states, binding):
        raise JobError('Choose a new Redis namespace for restore')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix='.restore-') as scratch:
        stage = Path(scratch).resolve() / 'artifacts'
        stage.mkdir(mode=0o700)
        verify_files(manifest, source, stage)
        jobs = {job_id: {**job, 'state': 'queued'} if job['state'] == 'running' else job
                for job_id, job in manifest['jobs'].items()}
        with redis.pipeline() as tx:
            tx.watch(stream, states, binding)
            if tx.exists(stream, states, binding):
                raise JobError('Restore namespace was initialized by another process')
            publish(stage, destination)
            tx.multi()
            if jobs:
                tx.hset(states, mapping={job_id: json.dumps(job) for job_id, job in jobs.items()})
            for job_id in manifest['deliveries']:
                tx.xadd(stream, {'id': job_id})
            tx.set(binding, str(destination))
            try:
                tx.execute()
            except WatchError:
                raise JobError('Restore namespace changed. Copied files are preserved at the requested root.') from None
    return describe(manifest, checksum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=os.environ.get('KQ_BACKEND_ROOT', 'data/backend'))
    parser.add_argument('--namespace', default=os.environ.get('KQ_BACKEND_NAMESPACE', 'research'))
    parser.add_argument('--redis-port', type=int, default=os.environ.get('KQ_BACKEND_REDIS_PORT', '6379'))
    operations = parser.add_subparsers(dest='operation', required=True)
    for action in ('create', 'verify', 'restore'):
        command = operations.add_parser(action)
        command.add_argument('checkpoint', type=Path)
        if action != 'create':
            command.add_argument('--expected-sha256')
    args = parser.parse_args()
    expected = getattr(args, 'expected_sha256', None)
    if expected is not None and not SHA256.fullmatch(expected):
        parser.error('Use a lowercase SHA-256 digest')
    try:
        if args.operation == 'verify':
            manifest, source, checksum = read_checkpoint(args.checkpoint, expected)
            verify_files(manifest, source)
            result = describe(manifest, checksum)
        else:
            if not 1 <= args.redis_port <= 65535:
                parser.error('Redis port must be between 1 and 65535')
            with Redis(host='127.0.0.1', port=args.redis_port, decode_responses=True, socket_timeout=5) as redis:
                if args.operation == 'create':
                    result = create_checkpoint(redis, args.namespace, args.root, args.checkpoint)
                else:
                    result = restore_checkpoint(redis, args.namespace, args.root, args.checkpoint, expected)
    except (OSError, ValueError, RedisError, KeyError, TypeError, RecursionError) as error:
        parser.exit(1, f'Checkpoint failed. {error if isinstance(error, JobError) else type(error).__name__}\n')
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
