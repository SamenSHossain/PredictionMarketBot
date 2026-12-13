"""Checkpoint verification and restore drills with synthetic research jobs."""

import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

try:
    from redis import Redis
except ImportError:
    Redis = None
else:
    from apps.backend.checkpoint import create_checkpoint, read_checkpoint, restore_checkpoint, verify_files
    from apps.backend.worker import JobError, Queue, audit_report, namespace_keys, run_job, worker_lock

EXAMPLE = Path(__file__).resolve().parents[1] / 'examples/maker-capture.jsonl'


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
