"""Dashboard projection tests using synthetic replay and settlement artifacts."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from apps.research.server import load_runs

try:
    import redis
except ImportError:
    redis = None
else:
    from apps.research.job_view import JobView


@unittest.skipIf(redis is None, 'Install the backend extra')
class DashboardJobViewTests(unittest.TestCase):
    def test_invalid_filters_do_not_contact_redis(self):
        view = JobView(Path('/example'), 'research', 6379)
        for query in ('state=all', 'cursor=-1', 'cursor=18446744073709551616',
                      'state=queued&state=failed', 'file=.env', 'cursor='):
            with self.subTest(query=query), patch('apps.research.job_view.Redis') as connection:
                self.assertEqual(view.page(query)[0], 400)
                connection.assert_not_called()

    def test_projects_jobs_without_changing_the_queue(self):
        with tempfile.TemporaryDirectory() as directory, patch('apps.research.job_view.Redis') as connection:
            root = Path(directory).resolve()
            client = connection.return_value.__enter__.return_value
            client.get.return_value = str(root)
            client.pipeline.return_value.__enter__.return_value.execute.return_value = [
                1, {'pending': 1}, 1,
            ]
            client.hscan.return_value = (91, {'synthetic': json.dumps({
                'id': 'synthetic', 'state': 'running', 'queued_at': '2026-12-13T02:00:00+00:00',
                'input_sha256': 'omit', 'capture': 'omit',
            })})
            view = JobView(root, 'research', 6379)
            status, page = view.page('state=running&cursor=7')
            self.assertEqual(status, 200)
            self.assertEqual(page['queue']['pending_deliveries'], 1)
            self.assertFalse(page['queue']['worker_lock_held'])
            self.assertEqual(page['next_cursor'], '91')
            self.assertEqual(page['jobs'][0]['id'], 'synthetic')
            self.assertNotIn('omit', json.dumps(page))
            client.hscan.assert_called_once_with('kq:research:jobs:v1:states', cursor=7, count=25)
            client.set.assert_not_called()

    def test_no_namespace_is_an_unavailable_read_and_leaves_redis_untouched(self):
        view = JobView(Path('/example'), 'research', 6379)
        client = Mock()
        client.get.return_value = None
        with patch('apps.research.job_view.Redis') as connection:
            connection.return_value.__enter__.return_value = client
            self.assertEqual(view.page('')[0], 503)
            client.set.assert_not_called()

    def test_redis_outage_keeps_saved_checkpoint_status_visible(self):
        with tempfile.TemporaryDirectory() as directory, patch('apps.research.job_view.Redis') as connection:
            root = Path(directory).resolve()
            receipt = {'state': 'success', 'started_at': '2000-01-01T00:00:00+00:00',
                       'finished_at': '2000-01-01T00:00:01+00:00'}
            (root / '.checkpoint-research.json').write_text(json.dumps({
                'schema_version': 1, 'archive': '/private/archive-path', 'interval_seconds': 3600,
                'last_attempt': receipt, 'last_success': receipt,
            }))
            client = connection.return_value.__enter__.return_value
            client.get.side_effect = redis.exceptions.ConnectionError('loopback unavailable')
            status, page = JobView(root, 'research', 6379).page('')
            self.assertEqual(status, 503)
            self.assertEqual(page['checkpoint']['state'], 'overdue')
            self.assertEqual(page['checkpoint']['last_success_at'], receipt['finished_at'])
            self.assertNotIn('archive-path', json.dumps(page))


class DashboardArtifactsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = self.root / 'dashboard.json'
        self.event = 'KXTESTGAME-TEAM1TEAM2'
        self.tickers = [self.event + suffix for suffix in ('-TEAM1', '-TEAM2')]
        self.entry = {'label': 'Synthetic game', 'summary': 'summary.json', 'score': 'score.json'}
        self.write('dashboard.json', {'runs': [self.entry]})
        self.summary = {
            'plan': {'event': self.event, 'started_at': '2026-12-12T23:00:00+00:00', 'private': 'omit me'},
            'implementation_sha256': 'a' * 64, 'complete': False, 'rounds': 3,
            'capture_quality': dict.fromkeys(self.tickers, {'complete': False, 'attempted': 3, 'failed': 1, 'missing': 1}),
            'prints_after_initial_round': 40, 'late_excluded': 0,
            'cases': [{
                'stress': 'base', 'mode': 'join', 'contracts': '2', 'fees': '0.02', 'absolute_contract_seconds': '2',
                'peak_exposure': '1', 'end_exposure': '0', 'worst_winner_pnl': '-0.06',
                'marked_contracts': '0', 'mean_markout_per_contract': None, 'counts': {'valid': 2},
            }],
        }
        digest = self.write('summary.json', self.summary)
        self.score = {
            'summary_sha256': digest, 'event': self.event, 'complete': False, 'winner': self.tickers[0],
            'outcome_sha256': 'b' * 64,
            'cases': [{
                'stress': 'base', 'mode': 'join', 'contracts': '2', 'fees': '0.02', 'settled_pnl': '-0.06',
                'net_cents_per_contract': '-3', 'break_even_credit_cents_per_contract': '3',
            }],
        }

    def write(self, name, data):
        raw = json.dumps({'schema_version': 1, **data}).encode()
        (self.root / name).write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def test_partial_results_remain_flagged_after_settlement(self):
        self.write('score.json', self.score)
        run, = load_runs(self.config)
        self.assertEqual(run['state'], 'partial')
        self.assertEqual(run['settlement'], 'verified')
        self.assertEqual(run['usable_pairs'], 2)
        self.assertEqual(run['cases'][0]['break_even_credit_cents_per_contract'], '3')
        self.assertNotIn('omit me', json.dumps(run))

    def test_pending_score_can_arrive_then_become_stale(self):
        self.assertEqual(load_runs(self.config)[0]['settlement'], 'pending')
        self.write('score.json', self.score)
        self.assertEqual(load_runs(self.config)[0]['settlement'], 'verified')
        self.write('summary.json', {**self.summary, 'prints_after_initial_round': 41})
        run = load_runs(self.config)[0]
        self.assertEqual(run['settlement'], 'mismatch')
        self.assertNotIn('settled_pnl', run['cases'][0])

    def test_pending_and_corrupt_replays_are_isolated(self):
        self.write('dashboard.json', {'runs': [
            self.entry, {'label': 'Later', 'summary': 'later.json'}, {'label': 'Broken', 'summary': 'broken.json'},
        ]})
        self.write('broken.json', {**self.summary, 'cases': [{**self.summary['cases'][0], 'counts': []}]})
        self.assertEqual([r['state'] for r in load_runs(self.config)], ['partial', 'pending', 'unavailable'])

    def test_paths_stay_inside_configuration_directory(self):
        (self.root / 'alias.json').symlink_to('/nonexistent/outside.json')
        for path in ('../outside.json', '/outside.json', 'alias.json'):
            self.write('dashboard.json', {'runs': [{**self.entry, 'summary': path}]})
            with self.subTest(path=path):
                self.assertEqual(load_runs(self.config)[0]['state'], 'unavailable')

    def test_matching_hash_cannot_supply_wrong_case(self):
        self.score['cases'][0]['contracts'] = '4'
        self.write('score.json', self.score)
        self.assertEqual(load_runs(self.config)[0]['settlement'], 'mismatch')
