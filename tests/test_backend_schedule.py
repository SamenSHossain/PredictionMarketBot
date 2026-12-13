"""Checkpoint cadence, failure reporting and worker integration."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

try:
    from redis import Redis
except ImportError:
    Redis = None
else:
    from apps.backend.checkpoint import read_checkpoint, verify_files
    from apps.backend.scheduled_worker import Schedule, display_status, read_status
    from apps.backend.worker import Queue, namespace_keys, work

EXAMPLE = Path(__file__).resolve().parents[1] / 'examples/maker-capture.jsonl'


@unittest.skipIf(Redis is None, 'Install the backend extra')
class ScheduleTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.queue = Mock(root=self.base / 'worker')
        self.queue.root.mkdir()
        self.archive = self.base / 'archive'
        self.archive.mkdir()
        self.now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        self.log = Mock()
        self.result = {'jobs': 2, 'deliveries': 1, 'files': 63, 'manifest_sha256': 'a' * 64,
                       'omitted_inputs': []}

    def schedule(self):
        return Schedule(self.queue, 'research', self.archive, 120, clock=lambda: self.now, log=self.log)

    def test_runs_immediately_then_honors_cadence_across_restarts(self):
        with patch('apps.backend.scheduled_worker.create_locked_checkpoint', return_value=self.result) as create:
            first = self.schedule()
            first()
            self.assertEqual(read_status(first.path)['last_attempt']['state'], 'success')
            self.now += timedelta(seconds=119)
            self.schedule()()
            self.assertEqual(create.call_count, 1)
            self.now += timedelta(seconds=1)
            self.schedule()()
            self.assertEqual(create.call_count, 2)
            self.assertNotEqual(create.call_args_list[0].args[2], create.call_args_list[1].args[2])

    def test_failure_retains_previous_success_and_retries_when_archive_returns(self):
        with patch('apps.backend.scheduled_worker.create_locked_checkpoint', return_value=self.result) as create:
            schedule = self.schedule()
            schedule()
            previous = read_status(schedule.path)['last_success']
            self.archive.rmdir()
            self.now += timedelta(seconds=120)
            schedule()
            record = read_status(schedule.path)
            self.assertEqual(record['last_attempt']['state'], 'failed')
            self.assertEqual(record['last_success'], previous)
            self.assertEqual(display_status(self.queue.root, 'research', True, now=self.now)['state'], 'failed')
            self.archive.mkdir()
            self.now += timedelta(seconds=59)
            self.schedule()()
            self.assertEqual(create.call_count, 1)
            self.now += timedelta(seconds=1)
            self.schedule()()
            self.assertEqual(create.call_count, 2)
            self.assertEqual(read_status(schedule.path)['last_attempt']['state'], 'success')

    def test_interruption_is_visible_and_restart_attempts_again(self):
        first = self.schedule()

        def interrupt(*args):
            self.assertEqual(display_status(self.queue.root, 'research', True, now=self.now)['state'], 'running')
            raise KeyboardInterrupt

        with patch('apps.backend.scheduled_worker.create_locked_checkpoint', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                first()
        self.assertEqual(display_status(self.queue.root, 'research', False, now=self.now)['state'], 'interrupted')
        with patch('apps.backend.scheduled_worker.create_locked_checkpoint', return_value=self.result) as create:
            self.schedule()()
            create.assert_called_once()
        self.log.assert_any_call('interrupted', started_at=self.now.isoformat())
        self.now += timedelta(seconds=121)
        self.assertEqual(display_status(self.queue.root, 'research', False, now=self.now)['state'], 'overdue')

    def test_status_write_errors_are_logged_and_do_not_spin(self):
        with patch('apps.backend.scheduled_worker.create_locked_checkpoint', return_value=self.result) as create:
            with patch('apps.backend.scheduled_worker.publish_status', side_effect=PermissionError):
                schedule = self.schedule()
                schedule()
                schedule()
            create.assert_called_once()
            self.log.assert_any_call('status_unavailable', error='PermissionError')


@unittest.skipUnless(Redis is not None and os.environ.get('KQ_TEST_REDIS_PORT'), 'Local Redis integration is opt-in')
class RedisScheduleTests(unittest.TestCase):
    def test_checkpoint_can_snapshot_queued_work_before_worker_completes_it(self):
        with TemporaryDirectory() as directory, Redis(
                host='127.0.0.1', port=int(os.environ['KQ_TEST_REDIS_PORT']), decode_responses=True) as redis:
            base = Path(directory).resolve()
            root, archive = base / 'worker', base / 'archive'
            archive.mkdir()
            (root / 'inputs').mkdir(parents=True)
            shutil.copyfile(EXAMPLE, root / 'inputs/example.jsonl')
            namespace = f'schedule-test-{uuid4().hex}'
            queue = Queue(redis, namespace, root)
            try:
                queue.submit('example.jsonl', 'ready')
                schedule = Schedule(queue, namespace, archive, 120, log=Mock())
                with redirect_stdout(StringIO()):
                    self.assertEqual(work(queue, once=True, before_next=schedule), 0)
                self.assertEqual(queue.status('ready')['state'], 'completed')
                event = read_status(schedule.path)['last_success']
                manifest, source, _ = read_checkpoint(archive / event['name'], event['manifest_sha256'])
                verify_files(manifest, source)
                self.assertEqual(manifest['deliveries'], ['ready'])
            finally:
                redis.delete(*namespace_keys(namespace))
