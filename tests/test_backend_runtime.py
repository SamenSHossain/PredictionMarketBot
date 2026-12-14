"""Offline job tests and opt-in integration with a local disposable Redis."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from test_fees import fee_record

try:
    from redis import Redis
    from redis.exceptions import AuthenticationError, AuthorizationError, NoPermissionError
    from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
except ImportError:
    Redis = None
else:
    from apps.backend.worker import CONFIG, GROUP, MAX_CAPTURE_BYTES, JobError, Queue, digest
    from apps.backend.worker import audit_report, implementation_hash, run_job, serve_worker, sync_directory
    from apps.backend.worker import worker_active, worker_lock

PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipIf(Redis is None, 'Install the backend extra')
class WorkerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / 'inputs').mkdir()
        self.capture = self.root / 'inputs' / 'synthetic.jsonl'
        shutil.copyfile(PROJECT / 'examples/maker-capture.jsonl', self.capture)
        self.job = {'id': 'first', 'schema_version': 1, 'state': 'queued', 'capture': self.capture.name, 'attempts': 0,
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

    def test_sync_failure_before_result_marker_leaves_a_retryable_attempt(self):
        self.queue.save.side_effect = self.job.update

        def fail_at_report(path):
            if path.name == 'report':
                raise OSError('synthetic report sync failure')
            sync_directory(path)

        with patch('apps.backend.worker.sync_directory', side_effect=fail_at_report):
            with self.assertRaisesRegex(OSError, 'report sync failure'):
                run_job(self.queue, '1-0', {'id': 'first'})
        self.queue.finish.assert_not_called()
        self.assertFalse((self.root / 'runs/first/result.json').exists())
        result = run_job(self.queue, '1-0', {'id': 'first'})
        self.assertEqual((result['state'], result['attempts']), ('completed', 2))
        self.assertEqual(len(list((self.root / 'runs/first').glob('attempt-*'))), 2)

    def test_recovery_can_acknowledge_a_legacy_report_without_a_manifest(self):
        self.queue.finish.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            run_job(self.queue, '1-0', {'id': 'first'})
        marker = self.root / 'runs/first/result.json'
        legacy = json.loads(marker.read_bytes())
        legacy.pop('report_manifest_sha256')
        (self.root / legacy['artifacts'] / 'report-manifest.json').unlink()
        marker.write_text(json.dumps(legacy))
        self.queue.finish.side_effect = None
        self.assertEqual(run_job(self.queue, '1-0', {'id': 'first'}), legacy)
        self.assertEqual(self.queue.save.call_count, 1)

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
        self.assertFalse(worker_active(self.root))
        with worker_lock(self.root), self.assertRaisesRegex(JobError, 'already running'):
            self.assertTrue(worker_active(self.root))
            with worker_lock(self.root):
                self.fail('overlapping worker lock')

    def test_continuous_worker_reconnects_at_startup_and_during_processing(self):
        queues = [Mock(), Mock()]
        schedule_for = Mock(side_effect=['first', 'second'])
        log = StringIO()

        def assert_locked(seconds):
            self.assertTrue(worker_active(self.root))
            self.assertGreater(seconds, 0)

        with (
            patch('apps.backend.worker.Queue', side_effect=[RedisConnectionError, *queues]),
            patch('apps.backend.worker._process_jobs', side_effect=[RedisTimeoutError, 0]) as process,
            patch('apps.backend.worker.sleep', side_effect=assert_locked) as sleep,
            redirect_stderr(log),
        ):
            self.assertEqual(serve_worker(Mock(), 'test', self.root, schedule_for=schedule_for), 0)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual([call.args[0] for call in process.call_args_list], queues)
        self.assertEqual([call.kwargs['before_next'] for call in process.call_args_list], ['first', 'second'])
        self.assertEqual([json.loads(line)['event'] for line in log.getvalue().splitlines()],
                         ['worker_redis_unavailable', 'worker_redis_unavailable'])
        self.assertFalse(worker_active(self.root))

    def test_continuous_worker_leaves_permanent_redis_errors_visible(self):
        for error in (AuthenticationError, AuthorizationError, JobError):
            with (self.subTest(error=error.__name__), patch('apps.backend.worker.Queue', side_effect=error),
                  patch('apps.backend.worker.sleep') as sleep, self.assertRaises(error)):
                serve_worker(Mock(), 'test', self.root)
            sleep.assert_not_called()

    def test_aof_health_distinguishes_enabled_disabled_and_unavailable_status(self):
        redis = Mock()
        redis.get.return_value = str(self.root)
        queue = Queue(redis, 'test', self.root, bind=False)
        for enabled, last_write, expected in ((1, 'ok', 'ok'), (0, 'ok', 'disabled'),
                                              (1, 'err', 'write_error'), (1, None, 'unknown'),
                                              (None, 'ok', 'unknown')):
            with self.subTest(enabled=enabled, last_write=last_write):
                redis.info.return_value = {'aof_enabled': enabled, 'aof_last_write_status': last_write}
                self.assertEqual(queue.aof_status(), expected)
                redis.info.assert_called_with('persistence')
        redis.info.side_effect = NoPermissionError
        self.assertEqual(queue.aof_status(), 'unknown')
        self.assertFalse(worker_active(self.root))

    def fee_inputs(self):
        config = self.root / 'inputs' / 'recorded.json'
        values = json.loads(CONFIG.read_bytes())
        values['fees'] = {'mode': 'recorded', 'max_age_seconds': 86400}
        values['profiles'] = values['profiles'][:1]
        config.write_text(json.dumps(values))
        fees = self.root / 'inputs' / 'fees.json'
        fees.write_text(json.dumps({'schema_version': 1, 'records': [fee_record()]}))
        self.queue.path.side_effect = lambda name, suffix=None: self.root / 'inputs' / name
        self.job.update(config=config.name, config_sha256=digest(config, 100000), fees=fees.name,
                        fee_records_sha256=digest(fees, 5_000_000))
        return config, fees

    def test_custom_configuration_and_fee_hashes_match_saved_report(self):
        self.fee_inputs()
        result = run_job(self.queue, '1-0', {'id': 'first'})
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['cases'], 6)
        report = json.loads((self.root / result['report']).read_bytes())
        self.assertEqual(report['fee_records_sha256'], self.job['fee_records_sha256'])
        self.assertEqual(report['config']['fees']['mode'], 'recorded')

    def test_fee_change_after_queueing_preserves_terminal_failure(self):
        _, fees = self.fee_inputs()
        fees.write_text('changed')
        result = run_job(self.queue, '1-0', {'id': 'first'})
        self.assertEqual(result['state'], 'failed')
        self.assertIn('changed after submission', result['error'])

    def test_audit_verifies_completed_files_and_detects_report_changes(self):
        result = run_job(self.queue, '1-0', {'id': 'first'})
        manifest_hash = result['report_manifest_sha256']
        audit = audit_report(self.root, 'first', manifest_hash)
        self.assertEqual(audit['status'], 'verified')
        self.assertGreater(audit['files_checked'], result['cases'])
        self.assertEqual(audit_report(self.root, 'first', '0' * 64)['status'], 'mismatch')
        report = (self.root / result['report']).parent
        (report / 'config.json').write_text('{}')
        (report / 'summary.json').unlink()
        (report / 'unexpected.txt').write_text('extra')
        cache = report / 'source' / '__pycache__'
        cache.mkdir()
        (cache / 'ignore.pyc').write_bytes(b'cache')
        audit = audit_report(self.root, 'first')
        self.assertEqual(audit['status'], 'mismatch')
        self.assertEqual(audit['changed'], ['config.json'])
        self.assertEqual(audit['missing'], ['summary.json'])
        self.assertEqual(audit['unexpected'], ['unexpected.txt'])

    def test_legacy_results_and_manifest_substitution(self):
        result = run_job(self.queue, '1-0', {'id': 'first'})
        path = self.root / result['artifacts'] / 'report-manifest.json'
        path.write_text('{}')
        self.assertEqual(audit_report(self.root, 'first')['status'], 'mismatch')
        result.pop('report_manifest_sha256')
        (self.root / 'runs/first/result.json').write_text(json.dumps(result))
        self.assertEqual(audit_report(self.root, 'first')['status'], 'legacy')

    def test_verification_rejects_paths_that_escape_the_run(self):
        result = run_job(self.queue, '1-0', {'id': 'first'})
        report = (self.root / result['report']).parent
        (report / 'alias.txt').symlink_to(self.capture)
        with self.assertRaisesRegex(JobError, 'symbolic link'):
            audit_report(self.root, 'first')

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
    def test_recovery_retries_result_directory_sync_before_acknowledging(self):
        port = int(os.environ['KQ_TEST_REDIS_PORT'])
        namespace = 'test-' + uuid4().hex
        with TemporaryDirectory() as directory, Redis(host='127.0.0.1', port=port,
                                                        decode_responses=True) as redis:
            root = Path(directory).resolve()
            (root / 'inputs').mkdir()
            shutil.copyfile(PROJECT / 'examples/maker-capture.jsonl', root / 'inputs/example.jsonl')
            queue = Queue(redis, namespace, root)
            self.addCleanup(self.delete_namespace, port, queue.stream, queue.jobs)
            queue.submit('example.jsonl', 'one')
            queue.start()
            delivery = queue.next_job()
            marker = root / 'runs/one/result.json'

            def fail_at_result_parent(path):
                if path == marker.parent:
                    self.assertTrue(marker.is_file())
                    raise OSError('synthetic result directory sync failure')
                sync_directory(path)

            with patch('apps.backend.worker.sync_directory', side_effect=fail_at_result_parent):
                with self.assertRaisesRegex(OSError, 'result directory sync failure'):
                    run_job(queue, *delivery)
                self.assertEqual(queue.status('one')['state'], 'running')
                self.assertEqual(queue.health()['pending_deliveries'], 1)
                restarted = Queue(redis, namespace, root)
                self.assertEqual(restarted.next_job(), delivery)
                with self.assertRaisesRegex(OSError, 'result directory sync failure'):
                    run_job(restarted, *delivery)
            recorded = json.loads(marker.read_bytes())
            report = root / recorded['report']
            original = report.read_bytes()
            report.write_bytes(b'changed')
            with self.assertRaisesRegex(JobError, 'report did not verify'):
                run_job(restarted, *delivery)
            self.assertEqual(queue.health()['pending_deliveries'], 1)
            report.write_bytes(original)
            self.assertEqual(run_job(restarted, *delivery), recorded)
            self.assertEqual((recorded['state'], recorded['attempts']), ('completed', 1))
            self.assertEqual(queue.status('one'), recorded)
            self.assertEqual(queue.health()['pending_deliveries'], 0)

    def test_concurrent_submissions_share_one_delivery(self):
        port = int(os.environ['KQ_TEST_REDIS_PORT'])
        with TemporaryDirectory() as directory, Redis(host='127.0.0.1', port=port,
                                                        decode_responses=True) as redis:
            root = Path(directory)
            (root / 'inputs').mkdir()
            shutil.copyfile(PROJECT / 'examples/maker-capture.jsonl', root / 'inputs/example.jsonl')
            queue = Queue(redis, 'test-' + uuid4().hex, root)
            self.addCleanup(self.delete_namespace, port, queue.stream, queue.jobs)
            gate = Barrier(4, timeout=10)

            def submit(_):
                gate.wait()
                return queue.submit('example.jsonl', 'shared')

            with ThreadPoolExecutor(max_workers=4) as pool:
                receipts = list(pool.map(submit, range(4)))
            self.assertEqual(receipts, [queue.status('shared')] * 4)
            self.assertEqual(queue.health()['queued_deliveries'], 1)
            self.assertEqual(queue.health()['job_records'], 1)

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
            empty = queue.health()
            self.assertFalse(empty['consumer_group_ready'])
            self.assertEqual(empty['job_records'], 0)
            self.assertEqual(queue.submit(capture.name, 'one'), queue.submit(capture.name, 'one'))
            self.assertEqual(queue.health()['queued_deliveries'], 1)
            self.assertEqual(queue.jobs_page(0, 10, 'queued')['jobs'][0]['id'], 'one')
            queue.start()
            first = queue.next_job()
            self.assertEqual(queue.health()['pending_deliveries'], 1)
            # A fresh queue object resumes the fixed consumer's pending delivery.
            again = Queue(redis, namespace, root)
            self.assertEqual(again.next_job(), first)
            finished = run_job(again, *first)
            self.assertEqual(finished['state'], 'completed')
            self.assertEqual(queue.status('one'), finished)
            self.assertEqual(queue.jobs_page(0, 10, 'queued')['jobs'], [])
            self.assertEqual(queue.jobs_page(0, 10, 'completed')['jobs'], [finished])
            self.assertEqual(redis.xpending(queue.stream, GROUP)['pending'], 0)
            self.assertEqual(redis.xlen(queue.stream), 0)
            capture.write_text('changed')
            with self.assertRaisesRegex(JobError, 'different inputs'):
                queue.submit(capture.name, 'one')

    def test_named_config_is_bound_to_the_job_id_and_validates_fee_mode(self):
        port = int(os.environ['KQ_TEST_REDIS_PORT'])
        with TemporaryDirectory() as directory, Redis(host='127.0.0.1', port=port,
                                                        decode_responses=True) as redis:
            root = Path(directory)
            inputs = root / 'inputs'
            inputs.mkdir()
            shutil.copy(PROJECT / 'examples/maker-capture.jsonl', inputs)
            shutil.copy(CONFIG, inputs)
            shutil.copy(PROJECT / 'experiments/recorded-fees.json', inputs)
            queue = Queue(redis, 'test-' + uuid4().hex, root)
            self.addCleanup(self.delete_namespace, port, queue.stream, queue.jobs)
            with self.assertRaisesRegex(JobError, 'Supply --fees'):
                queue.submit('maker-capture.jsonl', 'custom', config_name='recorded-fees.json')
            self.assertEqual(queue.health()['job_records'], 0)
            result = queue.submit('maker-capture.jsonl', 'custom', config_name='maker.json')
            self.assertEqual(result['config'], 'maker.json')
            self.assertEqual(queue.submit('maker-capture.jsonl', 'custom', config_name='maker.json'), result)
            with self.assertRaisesRegex(JobError, 'different inputs'):
                queue.submit('maker-capture.jsonl', 'custom')

    @staticmethod
    def delete_namespace(port, stream, jobs):
        with Redis(host='127.0.0.1', port=port) as redis:
            redis.delete(stream, jobs, stream + ':root')
