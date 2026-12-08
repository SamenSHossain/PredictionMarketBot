from contextlib import redirect_stdout
from decimal import Decimal as D
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from kalshiquant.cli import main
from kalshiquant.models import ModelError
from kalshiquant.paper import evaluate_recording
from kalshiquant.strategy import ResearchPolicy


ROOT = Path(__file__).resolve().parents[1]


class PaperTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'recording.jsonl'
        self.forecasts = Path(self.directory.name) / 'forecasts.json'
        self.events = [json.loads(line) for line in (ROOT / 'examples/threshold-recording.jsonl').read_text().splitlines()]
        self.model = json.loads((ROOT / 'examples/threshold-forecasts.json').read_text())

    def run_report(self, **policy):
        self.path.write_text(''.join(json.dumps(event) + '\n' for event in self.events))
        self.forecasts.write_text(json.dumps(self.model))
        return evaluate_recording(self.path, self.forecasts, ResearchPolicy(**policy))

    def test_next_sample_fill_and_conserved_cash_scenarios(self):
        report = self.run_report()
        fill = report['position']
        self.assertEqual(fill['signal_sequence'], 1)
        self.assertEqual(fill['fill_sequence'], 2)
        self.assertEqual(fill['price'], '0.45')
        self.assertEqual(fill['fee'], '0.18')
        self.assertEqual(fill['quantity'], 10)
        self.assertEqual(report['cash_remaining'], '95.32')
        self.assertEqual(report['model_expected_pnl'], '0.32')
        self.assertEqual(report['settlement_scenarios']['yes']['net_pnl'], '5.32')
        self.assertEqual(report['settlement_scenarios']['no']['net_pnl'], '-4.68')
        self.assertEqual(len(report['inputs']['recording_sha256']), 64)

    def test_displayed_fractional_size_limits_whole_contract_fill(self):
        self.events[2]['snapshot']['orderbook_response']['orderbook_fp']['no_dollars'][0][1] = '2.50'
        report = self.run_report()
        self.assertEqual(report['position']['quantity'], 2)
        self.assertEqual(report['position']['fee'], '0.04')

    def test_cash_limit_and_fee_rounding_are_rechecked_for_smaller_quantity(self):
        report = self.run_report(bankroll=D('1'))
        self.assertEqual(report['position']['quantity'], 2)
        self.assertEqual(report['cash_remaining'], '0.06')
        report = self.run_report(bankroll=D('0.01'))
        self.assertIsNone(report['position'])
        self.assertIn('insufficient_cash', report['no_trade_or_no_fill_reasons'])

    def test_price_movement_cancels_unfillable_orders(self):
        report = self.run_report(slippage=D('0'))
        self.assertIsNone(report['position'])
        self.assertIn('price_moved_beyond_limit', report['no_trade_or_no_fill_reasons'])

    def test_execution_gap_and_forecast_expiration_prevent_fills(self):
        report = self.run_report(max_execution_gap_seconds=4)
        self.assertIsNone(report['position'])
        self.assertIn('execution_observation_gap', report['no_trade_or_no_fill_reasons'])
        report = self.run_report(max_forecast_age_seconds=2)
        self.assertIsNone(report['position'])
        self.assertIn('forecast_expired_before_execution', report['no_trade_or_no_fill_reasons'])

    def test_unsupported_contract_notional_prevents_trades(self):
        for event in self.events[1:4]:
            event['snapshot']['market']['notional_value_dollars'] = 'invalid'
        report = self.run_report()
        self.assertIsNone(report['position'])
        self.assertEqual(report['no_trade_or_no_fill_reasons']['unsupported_contract_notional'], 3)

    def test_no_side_entry_uses_yes_bid_liquidity(self):
        self.model['forecasts'][0]['model'] = {'type': 'probability', 'probability_yes': '0.1'}
        self.events[2]['snapshot']['orderbook_response']['orderbook_fp']['yes_dollars'][0][1] = '3.00'
        report = self.run_report()
        self.assertEqual(report['position']['side'], 'no')
        self.assertEqual(report['position']['price'], '0.57')
        self.assertEqual(report['position']['quantity'], 3)
        self.assertLess(D(report['settlement_scenarios']['yes']['net_pnl']), 0)

    def test_unavailable_future_and_stale_forecasts_produce_no_position(self):
        for at in ['2026-12-08T13:00:00Z', '2026-12-08T10:00:00Z']:
            self.model['forecasts'][0]['as_of'] = at
            report = self.run_report()
            self.assertIsNone(report['position'])
            self.assertEqual(report['no_trade_or_no_fill_reasons']['no_available_fresh_forecast'], 3)

    def test_closed_market_cannot_fill(self):
        for event in self.events[1:4]:
            event['snapshot']['market']['status'] = 'closed'
        report = self.run_report()
        self.assertIsNone(report['position'])
        self.assertEqual(report['no_trade_or_no_fill_reasons']['market_not_active'], 3)

    def test_gap_in_attempts_cannot_be_used_as_next_observation_fill(self):
        self.events[2] = {'schema_version': 1, 'type': 'sample_error', 'recorded_at': '2026-12-08T12:00:05Z',
                          'sequence': 2, 'error': 'synthetic outage'}
        self.events[-1].update(succeeded=2, failed=1)
        report = self.run_report()
        self.assertIsNone(report['position'])
        self.assertEqual(report['no_trade_or_no_fill_reasons']['execution_observation_gap'], 1)

    def test_ticker_mismatch_is_rejected(self):
        self.model['ticker'] = 'OTHER'
        with self.assertRaises(ModelError):
            self.run_report()

    def test_offline_cli_writes_report_and_refuses_overwrite(self):
        self.run_report()
        output = Path(self.directory.name) / 'report.json'
        args = ['kalshiquant', 'evaluate', str(self.path), '--forecasts', str(self.forecasts), '--output', str(output)]
        with patch('sys.argv', args), redirect_stdout(StringIO()):
            with patch('kalshiquant.cli.load_env_file') as env, patch('kalshiquant.market_data.urlopen') as network:
                self.assertEqual(main(), 0)
            env.assert_not_called()
            network.assert_not_called()
        saved = output.read_text()
        self.assertEqual(json.loads(saved)['position']['quantity'], 10)
        with patch('sys.argv', args), self.assertRaises(SystemExit):
            main()
        self.assertEqual(output.read_text(), saved)
