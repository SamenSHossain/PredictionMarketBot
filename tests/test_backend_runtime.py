"""Offline job tests and opt-in integration with a local disposable Redis."""

import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

try:
    from redis import Redis
except ImportError:
    Redis = None
else:
    from apps.backend.worker import CONFIG, GROUP, MAX_CAPTURE_BYTES, JobError, Queue, digest
    from apps.backend.worker import implementation_hash, run_job, worker_lock

PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipIf(Redis is None, 'Install the backend extra')
class WorkerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'inputs').mkdir()
        self.capture = self.root / 'inputs' / 'synthetic.jsonl'
        shutil.copyfile(PROJECT / 'examples/maker-capture.jsonl', self.capture)
        self.job = {'id': 'first', 'state': 'queued', 'capture': self.capture.name, 'attempts': 0,
                    'queued_at': '2026-12-12T23:00:00Z', 'input_sha256': digest(self.capture, MAX_CAPTURE_BYTES),
                    'config_sha256': digest(CONFIG, 100000), 'implementation_sha256': implementation_hash()}
        self.queue = Mock(root=self.root)
        self.queue.status.side_effect = lambda _: self.job.copy()
        self.queue.path.return_value = self.capture

    def test_offline_report_recovers_when_redis_acknowledgement_fails(self):
        self.queue.finish.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            run_job(self.queue, '1-0', {'id': 'first'})
        self.queue.finish.side_effect = None
        result = run_job(self.queue, '1-0', {'id': 'first'})
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['cases'], 30)
        self.assertTrue((self.root / result['report']).is_file())
        self.assertEqual(self.queue.save.call_count, 1)
        self.assertEqual(len(list((self.root / 'runs/first').glob('attempt-*'))), 1)

    def test_input_change_is_recorded_as_failure(self):
        self.capture.write_text('changed')
        result = run_job(self.queue, '1-0', {'id': 'first'})
        self.assertEqual(result['state'], 'failed')
        self.assertIn('changed after submission', result['error'])
        marker = self.root / 'runs/first/result.json'
        self.assertEqual(result, json.loads(marker.read_bytes()))

    def test_interrupted_attempt_retains_previous_artifacts(self):
        attempt = self.root / 'runs/first/attempt-1-interrupted'
        attempt.mkdir(parents=True)
        (attempt / 'partial.txt').write_text('old evidence')
        self.job.update(state='running', attempts=1)
        result = run_job(self.queue, '1-0', {'id': 'first'})
        self.assertEqual(result['attempts'], 2)
        self.assertEqual((attempt / 'partial.txt').read_text(), 'old evidence')

    def test_one_local_worker_per_directory(self):
        with worker_lock(self.root), self.assertRaisesRegex(JobError, 'already running'):
            with worker_lock(self.root):
                self.fail('overlapping worker lock')

    def test_capture_path_cannot_escape_inputs(self):
        redis = Mock()
        redis.get.return_value = str(self.root.resolve())
        queue = Queue(redis, 'test', self.root)
        other = self.root / 'outside.jsonl'
        shutil.copyfile(self.capture, other)
        (self.root / 'inputs' / 'alias.jsonl').symlink_to(other)
        for name in ('../outside.jsonl', str(other), 'alias.jsonl'):
            with self.subTest(name=name), self.assertRaises(JobError):
                queue.path(name)


@unittest.skipUnless(Redis is not None and os.environ.get('KQ_TEST_REDIS_PORT'), 'Local Redis integration is opt-in')
class RedisWorkerTests(unittest.TestCase):
    def test_idempotent_submission_pending_recovery_and_terminal_ack(self):
        port = int(os.environ['KQ_TEST_REDIS_PORT'])
        namespace = 'test-' + uuid4().hex
        with TemporaryDirectory() as directory, Redis(host='127.0.0.1', port=port,
                                                        decode_responses=True) as redis:
            root = Path(directory)
            (root / 'inputs').mkdir()
            capture = root / 'inputs' / 'synthetic.jsonl'
            shutil.copyfile(PROJECT / 'examples/maker-capture.jsonl', capture)
            queue = Queue(redis, namespace, root)
            self.addCleanup(self.delete_namespace, port, queue.stream, queue.jobs)
            self.assertEqual(queue.submit(capture.name, 'one'), queue.submit(capture.name, 'one'))
            self.assertEqual(redis.xlen(queue.stream), 1)
            queue.start()
            first = queue.next_job()
            # A fresh queue object resumes the fixed consumer's pending delivery.
            again = Queue(redis, namespace, root)
            self.assertEqual(again.next_job(), first)
            finished = run_job(again, *first)
            self.assertEqual(finished['state'], 'completed')
            self.assertEqual(queue.status('one'), finished)
            self.assertEqual(redis.xpending(queue.stream, GROUP)['pending'], 0)
            self.assertEqual(redis.xlen(queue.stream), 0)
            capture.write_text('changed')
            with self.assertRaisesRegex(JobError, 'different inputs'):
                queue.submit(capture.name, 'one')

    @staticmethod
    def delete_namespace(port, stream, jobs):
        with Redis(host='127.0.0.1', port=port) as redis:
            redis.delete(stream, jobs, stream + ':root')
