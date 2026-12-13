"""Inventory local queue checkpoints and propose read-only retention candidates."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat

from .checkpoint import MANIFEST, MAX_MANIFEST_BYTES, inside, read_checkpoint, relative, verify_files
from .worker import IDENTIFIER, JOB_INPUTS, JobError

SCHEDULED_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}-\d{8}T\d{6}Z-[0-9a-f]{8}')
CHECKPOINT_ERRORS = (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError)


def listed_file_size(root, name):
    try:
        metadata = inside(root, relative(name)).stat(follow_symlinks=False)
    except FileNotFoundError:
        raise JobError(f'Missing listed file {name}') from None
    if not stat.S_ISREG(metadata.st_mode):
        raise JobError('Expected a regular file in the checkpoint')
    return metadata.st_size


def unlisted_entries(root, names):
    listed = {MANIFEST, *names}
    count = 0

    def scan_failed(error):
        raise error

    for parent, directories, files in os.walk(root, onerror=scan_failed, followlinks=False):
        directory = Path(parent)
        count += sum((directory / name).relative_to(root).as_posix() not in listed for name in files)
        count += sum((directory / name).is_symlink() for name in directories)
    return count


def read_entry(directory, *, verify):
    manifest, root, checksum = read_checkpoint(directory, None)
    namespace = manifest.get('namespace')
    if not isinstance(namespace, str) or not IDENTIFIER.fullmatch(namespace):
        raise JobError('Invalid checkpoint namespace')
    created = datetime.fromisoformat(manifest['created_at'])
    if created.tzinfo is None:
        raise JobError('Checkpoint creation time must be timezone aware')
    manifest_bytes = listed_file_size(root, MANIFEST)
    size = manifest_bytes + sum(listed_file_size(root, name) for name in manifest['files'])
    if verify:
        verify_files(manifest, root)
    view = {
        'name': directory.name,
        'namespace': namespace,
        'created_at': created.astimezone(timezone.utc).isoformat(),
        'state': 'verified' if verify else 'present',
        'jobs': len(manifest['jobs']),
        'deliveries': len(manifest['deliveries']),
        'omitted_inputs': len(manifest['omitted_inputs']),
        'listed_bytes': size,
        'manifest_bytes': manifest_bytes,
        'manifest_sha256': checksum,
    }
    if verify:
        view['unlisted_entries'] = unlisted_entries(root, manifest['files'])
    return created, view, manifest


def covers(newer, older):
    if not (older['jobs'].keys() <= newer['jobs'].keys() and older['files'].items() <= newer['files'].items()):
        return False
    if not set(older.get('attempt_dirs', [])) <= set(newer.get('attempt_dirs', [])):
        return False
    return all(job.get(field) == newer['jobs'][job_id].get(field)
               for job_id, job in older['jobs'].items() for field in (*JOB_INPUTS, 'queued_at'))


def retention_plan(entries, keep_last):
    retained = {}
    candidates = []
    # Compare only with newer checkpoints that the plan itself keeps.
    for created, view, manifest in entries:
        kept = retained.setdefault(view['namespace'], [])
        newer = None
        within_count = len(kept) < keep_last
        if not within_count and not view['unlisted_entries']:
            newer = next((name for stamp, name, snapshot in kept
                          if stamp > created and covers(snapshot, manifest)), None)
        if newer is None:
            view['retention'] = 'keep'
            if within_count:
                view['reason'] = 'newest_verified'
            else:
                view['reason'] = 'unlisted_entries' if view['unlisted_entries'] else 'unique_files_or_jobs'
            kept.append((created, view['name'], manifest))
        else:
            view['retention'] = 'candidate'
            view['covered_by'] = newer
            candidates.append(view)
    return candidates


def inventory(archive, *, verify=False, keep_last=None):
    if keep_last is not None and (type(keep_last) is not int or keep_last < 1):
        raise JobError('Keep at least one verified checkpoint')
    archive = archive.resolve()
    verify = verify or keep_last is not None
    entries, invalid = [], []
    ignored = 0
    for path in sorted(archive.iterdir()):
        if path.name.startswith('.'):
            continue
        is_scheduled = SCHEDULED_NAME.fullmatch(path.name)
        if path.is_symlink():
            if is_scheduled:
                invalid.append({'name': path.name, 'state': 'invalid', 'error': 'Checkpoint is a symbolic link'})
            else:
                ignored += 1
            continue
        if not path.is_dir():
            ignored += 1
            continue
        manifest = path / MANIFEST
        if not is_scheduled and not (manifest.exists() or manifest.is_symlink()):
            ignored += 1
            continue
        try:
            created, view, manifest = read_entry(path, verify=verify)
            entries.append((created, view, manifest if keep_last is not None else None))
        except CHECKPOINT_ERRORS as error:
            invalid.append({'name': path.name, 'state': 'invalid',
                            'error': str(error) if isinstance(error, JobError) else type(error).__name__})

    entries.sort(key=lambda entry: (entry[0], entry[1]['name']), reverse=True)
    result = {'verified_contents': verify, 'checkpoints': [view for _, view, _ in entries],
              'invalid': invalid, 'ignored_entries': ignored, 'archive_free_bytes': shutil.disk_usage(archive).free,
              'manifest_limit_bytes': MAX_MANIFEST_BYTES,
              'listed_bytes': sum(view['listed_bytes'] for _, view, _ in entries)}
    if keep_last is not None:
        candidates = retention_plan(entries, keep_last)
        result['retention'] = {'keep_last': keep_last, 'candidates': len(candidates),
                               'candidate_bytes': sum(view['listed_bytes'] for view in candidates)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--verify', action='store_true', help='Read and verify every archived file')
    parser.add_argument('--keep-last', type=int, metavar='N',
                        help='Verify and plan retention while keeping at least N newer checkpoints per namespace')
    args = parser.parse_args()
    try:
        result = inventory(args.archive, verify=args.verify, keep_last=args.keep_last)
    except (OSError, JobError) as error:
        parser.exit(1, f'Archive inventory failed. {error if isinstance(error, JobError) else type(error).__name__}\n')
    print(json.dumps(result, indent=2))
    return int(bool(result['invalid']))


if __name__ == '__main__':
    raise SystemExit(main())
