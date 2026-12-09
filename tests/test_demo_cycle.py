from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.cli import main
from kalshiquant.demo_cycle import run_demo_cycle
from kalshiquant.demo_api import ExecutionError


class DemoCycleTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'forecasts.json'
        self.now = datetime.now(timezone.utc)
        self.payload = {'schema_version': 1, 'ticker': 'TEST', 'forecasts': [
            {'as_of': (self.now - timedelta(seconds=1)).isoformat(), 'source': 'synthetic-test',
             'model': {'type': 'probability', 'probability_yes': '0.8'}}]}
        self.snapshot = {'observed_at': self.now.isoformat(), 'normalized': {'yes_bid': '0.4', 'yes_ask': '0.42'}}
        self.executor = Mock()
        self.executor.client.base_url = 'https://external-api.demo.kalshi.co/trade-api/v2'
        self.executor.place.return_value = {'order_id': 'test-order', 'demo': True}

    def run_cycle(self):
        self.path.write_text(json.dumps(self.payload))
        with patch('kalshiquant.demo_cycle.MarketDataClient.snapshot', return_value=self.snapshot):
            return run_demo_cycle(self.executor, 'TEST', self.path)

    def test_fresh_forecast_submits_at_most_one_ioc_order_with_a_deadline(self):
        result = self.run_cycle()
        self.executor.place.assert_called_once()
        self.assertEqual(result['action'], 'buy_yes')
        self.assertFalse(self.executor.place.call_args.kwargs['post_only'])
        self.assertLessEqual(self.executor.place.call_args.kwargs['valid_until'], self.now.timestamp() + 5)

    def test_future_forecast_cannot_generate_an_order(self):
        self.payload['forecasts'][0]['as_of'] = (self.now + timedelta(seconds=1)).isoformat()
        result = self.run_cycle()
        self.assertEqual(result['reason'], 'no_available_fresh_forecast')
        self.executor.place.assert_not_called()

    def test_stale_book_cannot_generate_an_order(self):
        self.snapshot['observed_at'] = (self.now - timedelta(seconds=30)).isoformat()
        with self.assertRaises(ExecutionError):
            self.run_cycle()
        self.executor.place.assert_not_called()

    def test_cli_stop_does_not_load_keys_or_contact_exchange(self):
        state_dir = Path(self.directory.name) / 'demo'
        with patch('sys.argv', ['kalshiquant', 'demo-stop', '--state-dir', str(state_dir)]):
            with patch('kalshiquant.cli.load_env_file'), redirect_stdout(StringIO()):
                with patch('kalshiquant.cli.DemoExecutor.from_settings') as factory:
                    self.assertEqual(main(), 0)
        factory.assert_not_called()
        self.assertTrue((state_dir / 'STOP').is_file())

    def test_cli_dispatches_only_through_demo_executor(self):
        fake = Mock()
        fake.place.return_value = {'order_id': 'test-order', 'demo': True}
        env = {'KQ_ENV': 'sandbox', 'KALSHI_API_KEY_ID': 'test-key', 'KALSHI_PRIVATE_KEY_PATH': '/local/key.pem'}
        with patch.dict(os.environ, env, clear=True), patch('kalshiquant.cli.load_env_file'):
            with patch('sys.argv', ['kalshiquant', 'demo-place', 'TEST', '--side', 'yes', '--price', '0.4']):
                with patch('kalshiquant.cli.DemoExecutor.from_settings', return_value=fake), redirect_stdout(StringIO()):
                    self.assertEqual(main(), 0)
        fake.place.assert_called_once()
