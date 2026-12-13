"""Create, verify and restore one local research queue checkpoint."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from redis import Redis
from redis.exceptions import RedisError, WatchError

from .worker import (CONFIG, IDENTIFIER, JOB_INPUTS, JOB_STATES, MAX_CONFIG_BYTES, SHA256, JobError,
                     Queue, digest, implementation_hash, namespace_keys, now, open_input,
                     read_job_record, worker_lock)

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


def sync_file(handle):
    handle.flush()
    os.fsync(handle.fileno())


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def copy_hash(source, destination=None, *, reserve=None):
    checksum = hashlib.sha256()
    with open_input(source, None) as handle:
        if destination is None:
            return hashlib.file_digest(handle, 'sha256').hexdigest()
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open('xb') as output:
            while block := handle.read(1024 * 1024):
                if reserve is not None:
                    reserve(len(block))
                output.write(block)
                checksum.update(block)
            sync_file(output)
    return checksum.hexdigest()


def fresh_directory(path):
    path = path.parent.resolve() / path.name
    if path.exists() or path.is_symlink():
        raise JobError('Destination directory already exists')
    return path


def prepare_destination_parent(path):
    """Persist the entries for destination parents created by this operation."""
    missing = []
    ancestor = path
    while not ancestor.exists():
        missing.append(ancestor)
        ancestor = ancestor.parent
    path.mkdir(parents=True, exist_ok=True)
    for directory in missing:
        sync_directory(directory.parent)


def publish(stage, destination):
    def scan_failed(error):
        raise error

    for directory, _, _ in os.walk(stage, topdown=False, onerror=scan_failed):
        sync_directory(directory)
    # Reserve the name exclusively and flush the destination directory entry after rename.
    destination.mkdir(mode=0o700)
    stage.rename(destination)
    sync_directory(destination.parent)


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


def copy_runs(root, stage, jobs, reserve):
    files, attempts = {}, []
    for job_id in jobs:
        run = inside(root, Path('runs') / job_id)
        for path in sorted(run.rglob('*')):
            relative_path = path.relative_to(root)
            if '__pycache__' in relative_path.parts:
                continue
            path = inside(root, relative_path)
            if path.is_dir():
                if len(relative_path.parts) == 3 and path.name.startswith('attempt-'):
                    attempts.append(relative_path.as_posix())
                    if stage is not None:
                        (stage / relative_path).mkdir(parents=True, exist_ok=True)
            else:
                destination = None if stage is None else stage / relative_path
                files[relative_path.as_posix()] = copy_hash(path, destination, reserve=reserve)
    return files, sorted(attempts)


def copy_inputs(root, stage, jobs, published, reserve):
    files, omissions = {}, []
    for job_id, job in sorted(jobs.items()):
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
                    if stage is not None and copy_hash(source, stage / name, reserve=reserve) != expected:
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


def queue_snapshot(queue):
    with queue.redis.pipeline() as tx:
        tx.hgetall(queue.jobs)
        tx.xrange(queue.stream)
        records, stream = tx.execute()
    jobs = {job_id: json.loads(raw) for job_id, raw in records.items()}
    deliveries = [fields['id'] for _, fields in stream]
    validate_jobs(jobs, deliveries)
    return {'jobs': jobs, 'deliveries': deliveries}


def checkpoint_contents(root, stage, snapshot, *, reserve=None):
    jobs = snapshot['jobs']
    files, attempts = copy_runs(root, stage, jobs, reserve)
    published = terminal_records(root if stage is None else stage, jobs, files)
    inputs, omissions = copy_inputs(root, stage, jobs, published, reserve)
    files.update(inputs)
    return {'files': files, 'omitted_inputs': omissions, 'attempt_dirs': attempts}


def reuse_checkpoint(queue, snapshot, archive, receipt):
    name, expected = receipt.get('name'), receipt.get('manifest_sha256')
    if (not isinstance(name, str) or Path(name).parts != (name,) or name == '..'
            or not isinstance(expected, str) or not SHA256.fullmatch(expected)):
        return None
    try:
        manifest, source, checksum = read_checkpoint(inside(archive, Path(name)), expected)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    if any(manifest.get(key) != value for key, value in snapshot.items()):
        return None
    contents = checkpoint_contents(queue.root, None, snapshot)
    if (manifest['files'] != contents['files']
            or manifest.get('attempt_dirs', []) != contents['attempt_dirs']
            or sorted(manifest['omitted_inputs'], key=lambda item: json.dumps(item, sort_keys=True))
            != sorted(contents['omitted_inputs'], key=lambda item: json.dumps(item, sort_keys=True))):
        return None
    try:
        verify_files(manifest, source)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    return {**describe(manifest, checksum), 'reused': name}


def archive_space_budget(directory, reserve_bytes):
    available = shutil.disk_usage(directory).free - reserve_bytes

    def consume(size):
        nonlocal available
        available -= size
        if available < 0:
            raise JobError('Checkpoint copy would cross the configured free-space reserve')

    consume(0)
    return consume


def create_locked_checkpoint(queue, namespace, destination, *, previous=None, reserve_bytes=0):
    """Create a checkpoint while the caller holds the worker lock."""
    destination = fresh_directory(destination)
    if destination.is_relative_to(queue.root):
        raise JobError('Place the checkpoint outside the active artifact directory')
    snapshot = {**queue_snapshot(queue), 'namespace': namespace}
    if previous is not None:
        reused = reuse_checkpoint(queue, snapshot, destination.parent, previous)
        if reused is not None:
            return reused
    prepare_destination_parent(destination.parent)
    reserve = archive_space_budget(destination.parent, reserve_bytes) if reserve_bytes else None
    with TemporaryDirectory(dir=destination.parent, prefix='.checkpoint-') as scratch:
        stage = Path(scratch).resolve() / 'snapshot'
        stage.mkdir(mode=0o700)
        manifest = {'schema_version': 1, 'created_at': now(), **snapshot,
                    **checkpoint_contents(queue.root, stage, snapshot, reserve=reserve)}
        raw = (json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
        if len(raw) > MAX_MANIFEST_BYTES:
            raise JobError('Checkpoint manifest exceeds 16 MiB')
        if reserve is not None:
            reserve(len(raw))
        with (stage / MANIFEST).open('xb') as handle:
            handle.write(raw)
            sync_file(handle)
        if reserve is not None and shutil.disk_usage(destination.parent).free < reserve_bytes:
            raise JobError('Archive free space fell below the reserve before checkpoint publication')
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
    attempts = manifest.get('attempt_dirs', [])
    if (not isinstance(attempts, list) or any(not isinstance(name, str) for name in attempts)
            or len(attempts) != len(set(attempts))):
        raise JobError('Invalid attempt directory list')
    for name in attempts:
        path = relative(name)
        if (len(path.parts) != 3 or path.parts[0] != 'runs' or path.parts[1] not in manifest['jobs']
                or not path.name.startswith('attempt-')):
            raise JobError('Unexpected attempt directory in checkpoint')
    inputs = {name for job in manifest['jobs'].values() for name, _ in job_inputs(job)}
    for name, value in manifest['files'].items():
        path = relative(name)
        run_file = len(path.parts) >= 3 and path.parts[0] == 'runs' and path.parts[1] in manifest['jobs']
        if (name not in inputs and not run_file) or not isinstance(value, str) or not SHA256.fullmatch(value):
            raise JobError('Unexpected file in checkpoint manifest')
    return manifest, source, checksum


def verify_files(manifest, source, stage=None):
    jobs, files = manifest['jobs'], manifest['files']
    for name in manifest.get('attempt_dirs', []):
        path = relative(name)
        if not inside(source, path).is_dir():
            raise JobError(f'Checkpoint attempt directory is missing for {name}')
        if stage is not None:
            (stage / path).mkdir(parents=True, exist_ok=True)
    for name, expected in files.items():
        path = relative(name)
        if copy_hash(inside(source, path), None if stage is None else stage / path) != expected:
            raise JobError(f'Checkpoint file hash did not match for {name}')
    published = terminal_records(source if stage is None else stage, jobs, files)
    for job_id in manifest['deliveries']:
        if job_id not in published and any(files.get(name) != value for name, value in job_inputs(jobs[job_id])):
            raise JobError(f'Checkpoint lacks original inputs for unfinished job {job_id}')
    return published


def resume_readiness(manifest, published):
    deliveries = manifest['deliveries']
    unfinished = [manifest['jobs'][job_id] for job_id in deliveries if job_id not in published]
    current_code = implementation_hash() if unfinished else None
    default_config = None
    if any('config' not in job for job in unfinished):
        try:
            default_config = digest(CONFIG, MAX_CONFIG_BYTES)
        except (OSError, JobError):
            pass
    incompatible = []
    for job in unfinished:
        reasons = []
        if job['implementation_sha256'] != current_code:
            reasons.append('implementation_mismatch')
        if 'config' not in job:
            if default_config is None:
                reasons.append('default_config_unavailable')
            elif job['config_sha256'] != default_config:
                reasons.append('default_config_mismatch')
        if reasons:
            incompatible.append({'id': job['id'], 'reasons': reasons})
    return {'runnable': len(unfinished) - len(incompatible),
            'published_to_acknowledge': len(deliveries) - len(unfinished), 'incompatible': incompatible}


def restore_checkpoint(redis, namespace, destination, source, expected=None, *, require_resumable=False):
    stream, states, binding = namespace_keys(namespace)
    destination = fresh_directory(destination)
    manifest, source, checksum = read_checkpoint(source, expected)
    if destination.is_relative_to(source):
        raise JobError('Restore outside the checkpoint directory')
    if redis.exists(stream, states, binding):
        raise JobError('Choose a new Redis namespace for restore')
    prepare_destination_parent(destination.parent)
    with TemporaryDirectory(dir=destination.parent, prefix='.restore-') as scratch:
        stage = Path(scratch).resolve() / 'artifacts'
        stage.mkdir(mode=0o700)
        published = verify_files(manifest, source, stage)
        if require_resumable and resume_readiness(manifest, published)['incompatible']:
            raise JobError('Unfinished jobs need a different checkout. Inspect with verify --check-resume.')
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
        if action == 'verify':
            command.add_argument('--check-resume', action='store_true',
                                 help='Also check whether this checkout can run unfinished jobs')
        elif action == 'restore':
            command.add_argument('--require-resumable', action='store_true',
                                 help='Refuse publication if unfinished jobs need another checkout')
    args = parser.parse_args()
    expected = getattr(args, 'expected_sha256', None)
    if expected is not None and not SHA256.fullmatch(expected):
        parser.error('Use a lowercase SHA-256 digest')
    try:
        if args.operation == 'verify':
            manifest, source, checksum = read_checkpoint(args.checkpoint, expected)
            published = verify_files(manifest, source)
            result = describe(manifest, checksum)
            if args.check_resume:
                result['resume'] = resume_readiness(manifest, published)
        else:
            if not 1 <= args.redis_port <= 65535:
                parser.error('Redis port must be between 1 and 65535')
            with Redis(host='127.0.0.1', port=args.redis_port, decode_responses=True, socket_timeout=5) as redis:
                if args.operation == 'create':
                    result = create_checkpoint(redis, args.namespace, args.root, args.checkpoint)
                else:
                    result = restore_checkpoint(redis, args.namespace, args.root, args.checkpoint, expected,
                                                require_resumable=args.require_resumable)
    except (OSError, ValueError, RedisError, KeyError, TypeError, RecursionError) as error:
        parser.exit(1, f'Checkpoint failed. {error if isinstance(error, JobError) else type(error).__name__}\n')
    print(json.dumps(result))
    return int(bool(result.get('resume', {}).get('incompatible')))


if __name__ == '__main__':
    raise SystemExit(main())
