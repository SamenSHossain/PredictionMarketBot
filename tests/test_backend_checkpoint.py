"""Checkpoint verification and restore drills with synthetic research jobs."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

try:
    from redis import Redis
except ImportError:
    Redis = None
else:
    from apps.backend.checkpoint import copy_runs, create_checkpoint, create_locked_checkpoint, read_checkpoint, restore_checkpoint
    from apps.backend.checkpoint import publish, resume_readiness, sync_directory, verify_files
    from apps.backend.worker import JobError, Queue, audit_report, namespace_keys, run_job, worker_lock

PROJECT = Path(__file__).resolve().parents[1]
EXAMPLE = PROJECT / 'examples/maker-capture.jsonl'


@unittest.skipIf(Redis is None, 'Install the backend extra')
class CheckpointValidationTests(unittest.TestCase):
    def test_manifest_cannot_reference_unrelated_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = {'schema_version': 1, 'jobs': {}, 'deliveries': [], 'omitted_inputs': []}
            for name in ('../secret', '/abs/file', 'inputs/unrelated.jsonl', 'runs/unknown/history.txt'):
                with self.subTest(name=name), self.assertRaises(JobError):
                    (root / 'checkpoint.json').write_text(json.dumps({**manifest, 'files': {name: 'a' * 64}}))
                    read_checkpoint(root, None)

    def test_resume_preflight_checks_code_and_default_config_but_exempts_published_jobs(self):
        manifest = {'deliveries': ['first', 'named', 'done'], 'jobs': {
            'first': {'id': 'first', 'implementation_sha256': 'a' * 64, 'config_sha256': 'b' * 64},
            'named': {'id': 'named', 'config': 'custom.json', 'implementation_sha256': 'c' * 64},
            'done': {'id': 'done', 'implementation_sha256': 'a' * 64},
        }}
        with (
            patch('apps.backend.checkpoint.implementation_hash', return_value='c' * 64),
            patch('apps.backend.checkpoint.digest', return_value='d' * 64),
        ):
            result = resume_readiness(manifest, {'done': {}})
        self.assertEqual(result, {'runnable': 1, 'published_to_acknowledge': 1, 'incompatible': [
            {'id': 'first', 'reasons': ['implementation_mismatch', 'default_config_mismatch']},
        ]})


@unittest.skipUnless(Redis is not None and os.environ.get('KQ_TEST_REDIS_PORT'), 'Local Redis integration is opt-in')
class RedisCheckpointTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.root = self.base / 'source'
        (self.root / 'inputs').mkdir(parents=True)
        self.capture = self.root / 'inputs/synthetic.jsonl'
        shutil.copyfile(EXAMPLE, self.capture)
        self.snapshot = self.base / 'checkpoint'
        self.destination = self.base / 'restored'
        self.redis = Redis(host='127.0.0.1', port=int(os.environ['KQ_TEST_REDIS_PORT']), decode_responses=True)
        self.addCleanup(self.redis.close)
        self.namespace = self.new_namespace()
        self.target = self.new_namespace()
        self.queue = Queue(self.redis, self.namespace, self.root)
        self.queue.start()

    def new_namespace(self):
        namespace = f'checkpoint-test-{uuid4().hex}'
        self.addCleanup(self.redis.delete, *namespace_keys(namespace))
        return namespace

    def create(self):
        return create_checkpoint(self.redis, self.namespace, self.root, self.snapshot)

    def restore(self, expected=None):
        return restore_checkpoint(self.redis, self.target, self.destination, self.snapshot, expected)

    def test_round_trip_keeps_reports_and_requeues_interrupted_and_queued_jobs(self):
        self.queue.submit(self.capture.name, 'completed')
        completed = run_job(self.queue, *self.queue.next_job())
        (self.root / 'inputs/broken.jsonl').write_text('invalid synthetic capture')
        self.queue.submit('broken.jsonl', 'failed')
        failed = run_job(self.queue, *self.queue.next_job())
        self.assertEqual(failed['state'], 'failed')
        self.queue.submit(self.capture.name, 'interrupted')
        self.queue.next_job()
        former = dict(self.queue.status('interrupted'), state='running', attempts=1)
        self.queue.save(former)
        attempt = self.root / 'runs/interrupted/attempt-1-abandoned'
        attempt.mkdir(parents=True)
        (attempt / 'partial.txt').write_text('preserved attempt')
        self.queue.submit(self.capture.name, 'queued')
        created = self.create()
        self.assertEqual(created['jobs'], 4)
        self.assertEqual(created['deliveries'], 2)
        self.assertEqual(self.restore(created['manifest_sha256']), created)
        restored = Queue(self.redis, self.target, self.destination, bind=False)
        self.assertEqual(restored.status('completed'), completed)
        self.assertEqual(restored.status('failed'), failed)
        self.assertTrue((self.destination / failed['artifacts']).is_dir())
        self.assertEqual(audit_report(self.destination, 'completed')['status'], 'verified')
        self.assertEqual(restored.status('interrupted')['state'], 'queued')
        self.assertEqual(restored.health()['queued_deliveries'], 2)
        self.assertEqual(self.queue.health()['pending_deliveries'], 1)
        restored.start()
        resumed = run_job(restored, *restored.next_job())
        self.assertEqual((resumed['id'], resumed['attempts'], resumed['state']), ('interrupted', 2, 'completed'))
        self.assertEqual((self.destination / attempt.relative_to(self.root) / 'partial.txt').read_text(),
                         'preserved attempt')
        self.assertEqual(run_job(restored, *restored.next_job())['id'], 'queued')
        self.assertEqual(restored.health()['queued_deliveries'], 0)

    def test_reuses_a_result_published_before_redis_ack_even_without_capture(self):
        self.queue.submit(self.capture.name, 'published')
        with patch.object(self.queue, 'finish', side_effect=ConnectionError), self.assertRaises(ConnectionError):
            run_job(self.queue, *self.queue.next_job())
        self.capture.unlink()
        created = self.create()
        self.assertEqual(created['omitted_inputs'], [
            {'id': 'published', 'path': 'inputs/synthetic.jsonl', 'reason': 'missing'},
        ])
        self.restore()
        restored = Queue(self.redis, self.target, self.destination, bind=False)
        restored.start()
        job = run_job(restored, *restored.next_job())
        self.assertEqual((job['state'], job['attempts']), ('completed', 1))

    def test_refuses_snapshot_with_worker_lock_held_or_missing_input(self):
        with worker_lock(self.root), self.assertRaisesRegex(JobError, 'already running'):
            self.create()
        self.queue.submit(self.capture.name, 'queued')
        self.capture.unlink()
        with self.assertRaisesRegex(JobError, 'lacks its original input'):
            self.create()
        self.assertFalse(self.snapshot.exists())

    def test_tampering_refuses_restore_without_touching_destination(self):
        self.queue.submit(self.capture.name, 'queued')
        result = self.create()
        (self.snapshot / 'inputs' / self.capture.name).write_text('changed')
        manifest, root, _ = read_checkpoint(self.snapshot, result['manifest_sha256'])
        with self.assertRaisesRegex(JobError, 'file hash'):
            verify_files(manifest, root)
        with self.assertRaisesRegex(JobError, 'file hash'):
            self.restore(result['manifest_sha256'])
        self.assertEqual(self.redis.exists(*namespace_keys(self.target)), 0)
        self.assertFalse(self.destination.exists())

    def test_backup_does_not_seal_a_preexisting_report_mismatch(self):
        self.queue.submit(self.capture.name, 'completed')
        job = run_job(self.queue, *self.queue.next_job())
        (self.root / job['report']).write_text('changed')
        with self.assertRaisesRegex(JobError, 'disagree with their manifest'):
            self.create()
        self.assertFalse(self.snapshot.exists())

    def test_checkpoint_retains_empty_attempt_directories_after_early_failure(self):
        self.queue.submit(self.capture.name, 'before-report')
        self.capture.write_text('changed since submission')
        job = run_job(self.queue, *self.queue.next_job())
        self.assertEqual(job['state'], 'failed')
        relative = job['artifacts']
        self.assertEqual(list((self.root / relative).iterdir()), [])
        created = self.create()
        manifest, _, _ = read_checkpoint(self.snapshot, created['manifest_sha256'])
        self.assertEqual(manifest['attempt_dirs'], [relative])
        self.restore()
        self.assertEqual(list((self.destination / relative).iterdir()), [])
        self.assertEqual(Queue(self.redis, self.target, self.destination, bind=False).status('before-report'), job)

    def test_space_reserve_blocks_publication_and_leaves_queue_usable(self):
        self.queue.submit(self.capture.name, 'queued')
        baseline = self.create()
        target = self.base / 'new-copy'
        with worker_lock(self.root), patch('apps.backend.checkpoint.shutil.disk_usage', return_value=Mock(free=128)):
            reused = create_locked_checkpoint(self.queue, self.namespace, target, reserve_bytes=128,
                                              previous={**baseline, 'name': self.snapshot.name})
            self.assertEqual(reused['reused'], self.snapshot.name)
            with self.assertRaisesRegex(JobError, 'free-space reserve'):
                create_locked_checkpoint(self.queue, self.namespace, target, reserve_bytes=120)
        self.assertFalse(target.exists())
        self.assertFalse(list(self.base.glob('.checkpoint-*')))
        self.assertTrue(self.snapshot.is_dir())
        self.assertEqual(run_job(self.queue, *self.queue.next_job())['state'], 'completed')

    def test_restore_does_not_publish_redis_state_when_directory_sync_fails(self):
        self.queue.submit(self.capture.name, 'queued')
        self.create()

        def fail_at_destination_parent(path):
            if path == self.destination.parent:
                raise OSError('synthetic directory sync failure')

        with patch('apps.backend.checkpoint.sync_directory', side_effect=fail_at_destination_parent):
            with self.assertRaisesRegex(OSError, 'sync failure'):
                self.restore()
        self.assertTrue(self.destination.is_dir())
        self.assertEqual(self.redis.exists(*namespace_keys(self.target)), 0)

    def test_new_destination_ancestors_are_synced_before_publication(self):
        self.queue.submit(self.capture.name, 'queued')
        self.create()

        def fail_at_existing_ancestor(path):
            if path == self.base:
                raise OSError('synthetic ancestor sync failure')
            sync_directory(path)

        archive = self.base / 'new-archive' / 'nested' / 'backup'
        recovery = self.base / 'new-recovery' / 'nested' / 'artifacts'
        with patch('apps.backend.checkpoint.sync_directory', side_effect=fail_at_existing_ancestor):
            with self.assertRaisesRegex(OSError, 'ancestor sync failure'):
                create_checkpoint(self.redis, self.namespace, self.root, archive)
            with self.assertRaisesRegex(OSError, 'ancestor sync failure'):
                restore_checkpoint(self.redis, self.target, recovery, self.snapshot)
        self.assertFalse(archive.exists())
        self.assertFalse(recovery.exists())
        self.assertEqual(self.redis.exists(*namespace_keys(self.target)), 0)
        restore_checkpoint(self.redis, self.target, recovery, self.snapshot, require_resumable=True)
        self.assertEqual(Queue(self.redis, self.target, recovery, bind=False).health()['queued_deliveries'], 1)

    def test_restore_preserves_a_live_queue_initialized_during_publication(self):
        self.queue.submit(self.capture.name, 'archived')
        self.create()
        live_root = self.base / 'live'
        (live_root / 'inputs').mkdir(parents=True)
        shutil.copyfile(EXAMPLE, live_root / 'inputs/synthetic.jsonl')

        def publish_with_competing_submission(stage, destination):
            publish(stage, destination)
            live_queue = Queue(self.redis, self.target, live_root)
            live_queue.submit(self.capture.name, 'live')

        with patch('apps.backend.checkpoint.publish', side_effect=publish_with_competing_submission):
            with self.assertRaisesRegex(JobError, 'namespace changed'):
                self.restore()
        self.assertTrue((self.destination / 'inputs' / self.capture.name).is_file())
        live_queue = Queue(self.redis, self.target, live_root, bind=False)
        self.assertEqual(live_queue.health()['job_records'], 1)
        self.assertEqual(live_queue.health()['queued_deliveries'], 1)
        live_queue.start()
        completed = run_job(live_queue, *live_queue.next_job())
        self.assertEqual((completed['id'], completed['state']), ('live', 'completed'))

    def test_strict_restore_refuses_code_mismatch_and_preserves_archival_restore(self):
        job = self.queue.submit(self.capture.name, 'queued')
        self.queue.save({**job, 'implementation_sha256': '0' * 64})
        expected = self.create()['manifest_sha256']
        run = subprocess.run([sys.executable, '-m', 'apps.backend.checkpoint', 'verify',
                              str(self.snapshot), '--expected-sha256', expected, '--check-resume'],
                             cwd=PROJECT, env={**os.environ, 'PYTHONPATH': str(PROJECT / 'src')},
                             capture_output=True, text=True, check=False)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(json.loads(run.stdout)['resume']['incompatible'], [
            {'id': 'queued', 'reasons': ['implementation_mismatch']},
        ])
        with self.assertRaisesRegex(JobError, 'different checkout'):
            restore_checkpoint(self.redis, self.target, self.destination, self.snapshot,
                               require_resumable=True)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.redis.exists(*namespace_keys(self.target)), 0)
        self.restore(expected)
        self.assertEqual(Queue(self.redis, self.target, self.destination, bind=False).status('queued')['state'],
                         'queued')

    def test_new_submission_during_copy_stays_outside_the_checkpoint_cutoff(self):
        self.queue.submit(self.capture.name, 'before')
        copying = Event()
        release = Event()

        def pause_copy(*args):
            copying.set()
            if not release.wait(5):
                raise TimeoutError('Synthetic submit did not release checkpoint copy')
            return copy_runs(*args)

        with ThreadPoolExecutor(max_workers=1) as pool, patch(
                'apps.backend.checkpoint.copy_runs', side_effect=pause_copy):
            future = pool.submit(self.create)
            try:
                self.assertTrue(copying.wait(5))
                self.queue.submit(self.capture.name, 'during')
            finally:
                release.set()
            checkpoint = future.result(timeout=5)
        self.assertEqual(checkpoint['jobs'], 1)
        manifest, source, _ = read_checkpoint(self.snapshot, checkpoint['manifest_sha256'])
        verify_files(manifest, source)
        self.assertEqual(manifest['deliveries'], ['before'])
        self.assertEqual(self.queue.health()['queued_deliveries'], 2)

    def test_restore_refuses_an_existing_directory_or_namespace(self):
        self.create()
        self.destination.mkdir()
        with self.assertRaisesRegex(JobError, 'Destination directory already exists'):
            self.restore()
        other_root = self.base / 'other'
        Queue(self.redis, self.target, other_root)
        with self.assertRaisesRegex(JobError, 'new Redis namespace'):
            restore_checkpoint(self.redis, self.target, self.base / 'unclaimed', self.snapshot)
        self.assertFalse((self.base / 'unclaimed').exists())
