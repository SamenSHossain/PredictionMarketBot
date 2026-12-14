"""Tests for read-only inventory and conservative checkpoint retention planning."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

try:
    import redis
except ImportError:
    redis = None
else:
    from apps.backend.archive import inventory
    from apps.backend.worker import JobError

PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipIf(redis is None, 'Install the backend extra')
class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.archive = Path(temp.name).resolve()
        self.scope = 'research'

    def add(self, name, day, inputs, *, namespace=None, queued_at=None):
        checkpoint = self.archive / name
        (checkpoint / 'inputs').mkdir(parents=True)
        jobs, files = {}, {}
        stamp = datetime(2026, 12, day, tzinfo=timezone.utc).isoformat()
        for capture, data in inputs.items():
            path = Path('inputs') / f'{capture}.jsonl'
            raw = data.encode()
            checksum = hashlib.sha256(raw).hexdigest()
            (checkpoint / path).write_bytes(raw)
            files[path.as_posix()] = checksum
            jobs[capture] = {'schema_version': 1, 'id': capture, 'kind': 'maker-comparison', 'state': 'queued',
                             'attempts': 0, 'queued_at': queued_at or '2026-12-01T00:00:00Z',
                             'capture': path.name, 'input_sha256': checksum, 'config_sha256': 'a' * 64,
                             'implementation_sha256': 'b' * 64}
        manifest = {'schema_version': 1, 'created_at': stamp, 'namespace': namespace or self.scope,
                    'jobs': jobs, 'deliveries': sorted(jobs), 'files': files, 'omitted_inputs': []}
        (checkpoint / 'checkpoint.json').write_text(json.dumps(manifest))
        return checkpoint

    def test_inventory_counts_listed_bytes_and_distinguishes_presence_from_verification(self):
        checkpoint = self.add('one', 13, {'first': 'original'})
        size = sum(file.stat().st_size for file in checkpoint.rglob('*') if file.is_file())
        report = inventory(self.archive)
        self.assertEqual(report['listed_bytes'], size)
        self.assertEqual(report['manifest_limit_bytes'], 16 * 1024 * 1024)
        self.assertEqual(report['checkpoints'][0]['manifest_bytes'], (checkpoint / 'checkpoint.json').stat().st_size)
        self.assertEqual(report['checkpoints'][0]['state'], 'present')
        (checkpoint / 'inputs' / 'first.jsonl').write_text('modified')
        self.assertEqual(inventory(self.archive)['checkpoints'][0]['state'], 'present')
        verified = inventory(self.archive, verify=True)
        self.assertEqual(verified['checkpoints'], [])
        self.assertEqual(verified['invalid'][0]['name'], 'one')

    def test_retention_keeps_older_unique_inputs_even_with_same_filename(self):
        self.add('older', 10, {'one': 'replaced'})
        self.add('duplicate', 11, {'one': 'current'})
        self.add('newest', 12, {'one': 'current', 'two': 'new job'})
        result = inventory(self.archive, keep_last=1)
        plan = {item['name']: item for item in result['checkpoints']}
        self.assertEqual(plan['newest']['retention'], 'keep')
        self.assertEqual(plan['older']['reason'], 'unique_files_or_jobs')
        self.assertEqual(plan['duplicate']['retention'], 'candidate')
        self.assertEqual(plan['duplicate']['covered_by'], 'newest')
        self.assertEqual(result['retention']['candidate_bytes'], plan['duplicate']['listed_bytes'])
        self.assertTrue((self.archive / 'duplicate').is_dir())

    def test_keeps_a_newer_verified_checkpoint_per_namespace_and_preserves_corruption(self):
        broken = self.add('broken', 13, {'one': 'payload'})
        (broken / 'inputs' / 'one.jsonl').unlink()
        self.add('research', 12, {'one': 'payload'})
        self.add('other', 11, {'one': 'payload'}, namespace='other')
        plan = inventory(self.archive, keep_last=1)
        self.assertEqual(plan['retention']['candidates'], 0)
        self.assertEqual([item['reason'] for item in plan['checkpoints']], ['newest_verified'] * 2)
        self.assertEqual(plan['invalid'][0]['name'], 'broken')
        self.assertTrue(broken.is_dir())

    def test_identical_bytes_do_not_cover_a_different_job_submission_or_timestamp_tie(self):
        self.add('newest-z', 13, {'one': 'payload'})
        self.add('tie', 13, {'one': 'payload'})
        self.add('another-submission', 12, {'one': 'payload'}, queued_at='2026-12-02T00:00:00Z')
        self.assertEqual(inventory(self.archive, keep_last=1)['retention']['candidates'], 0)

    def test_retention_protects_unlisted_notes_and_links(self):
        older = self.add('old', 12, {'one': 'payload'})
        self.add('new', 13, {'one': 'payload'})
        (older / 'notes.txt').write_text('research notes')
        (older / 'link').symlink_to(self.archive, target_is_directory=True)
        result = inventory(self.archive, keep_last=1)
        self.assertEqual(result['retention']['candidates'], 0)
        self.assertEqual(result['checkpoints'][1]['reason'], 'unlisted_entries')
        self.assertEqual(result['checkpoints'][1]['unlisted_entries'], 2)

    def test_retention_protects_an_empty_attempt_missing_from_newer_copy(self):
        older = self.add('old', 12, {'one': 'payload'})
        self.add('new', 13, {'one': 'payload'})
        attempt = 'runs/one/attempt-1-interrupted'
        (older / attempt).mkdir(parents=True)
        manifest = older / 'checkpoint.json'
        saved = json.loads(manifest.read_bytes())
        manifest.write_text(json.dumps({**saved, 'attempt_dirs': [attempt]}))
        result = inventory(self.archive, keep_last=1)
        self.assertEqual(result['retention']['candidates'], 0)
        self.assertEqual(result['checkpoints'][1]['reason'], 'unique_files_or_jobs')

    def test_does_not_follow_symlinks_and_flags_unpublished_scheduled_directory(self):
        verified = self.add('example', 13, {'one': 'payload'})
        (self.archive / 'research-20261213T123456Z-aabbccdd').symlink_to(verified, target_is_directory=True)
        (self.archive / 'research-20261213T123457Z-aabbccdd').mkdir()
        (self.archive / '.checkpoint-temporary').mkdir()
        report = inventory(self.archive, verify=True)
        self.assertEqual([item['name'] for item in report['checkpoints']], ['example'])
        self.assertEqual(len(report['invalid']), 2)
        self.assertEqual(report['ignored_entries'], 0)

    def test_keep_last_rejects_zero_and_cli_flags_invalid_files_without_redis(self):
        with self.assertRaisesRegex(JobError, 'at least one'):
            inventory(self.archive, keep_last=0)
        broken = self.add('broken', 13, {'one': 'payload'})
        (broken / 'inputs' / 'one.jsonl').write_text('changed')
        run = subprocess.run([sys.executable, '-m', 'apps.backend.archive', str(self.archive), '--keep-last', '1'],
                             cwd=PROJECT, env={**os.environ, 'PYTHONPATH': str(PROJECT / 'src'),
                                               'KQ_BACKEND_REDIS_PORT': 'unused'},
                             capture_output=True, text=True, check=False)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(json.loads(run.stdout)['invalid'][0]['name'], 'broken')
