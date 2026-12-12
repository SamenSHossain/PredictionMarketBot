from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.demo_api import ExecutionError
from kalshiquant.execution import DemoExecutor, stop_execution
from kalshiquant.maker_runner import run_market_maker
from test_execution import FakeExchange, NOW


class MakerRunnerTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.exchange = FakeExchange()
        self.executor = DemoExecutor(self.exchange, Path(self.directory.name) / 'demo')
        self.now = float(NOW)
        self.frames = 0
        self.external_bid = D('.45')
        self.addCleanup(patch.stopall)
        patch('kalshiquant.maker_runner.time.time', side_effect=lambda: self.now).start()
        patch('kalshiquant.maker_runner.time.monotonic', side_effect=lambda: self.now).start()
        self.reader = Mock()
        self.reader.snapshot.side_effect = self.snapshot
        patch('kalshiquant.maker_runner.MarketDataClient', return_value=self.reader).start()

    def wait(self, seconds):
        self.now += seconds

    def snapshot(self, ticker):
        self.frames += 1
        book = {'yes_dollars': [[str(self.external_bid), '100']], 'no_dollars': [[str(1 - (self.external_bid + D('.10'))), '100']]}
        for order in self.exchange.orders(status='resting'):
            if order['ticker'] != ticker:
                continue
            side = 'yes_dollars' if order['book_side'] == 'bid' else 'no_dollars'
            price = D(order['yes_price_dollars']) if order['book_side'] == 'bid' else 1 - D(order['yes_price_dollars'])
            book[side].append([str(price), order['remaining_count_fp']])
        return {'schema_version': 1, 'source': 'kalshi', 'ticker': ticker,
                'observed_at': datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                'market': self.exchange.market(ticker), 'orderbook_response': {'orderbook_fp': book}}

    def run_maker(self, **kwargs):
        return run_market_maker(self.executor, 'TEST', wait=self.wait, **kwargs)

    def test_exit_floor_is_refused_before_any_request(self):
        from kalshiquant.market_maker import QuotePolicy
        with self.assertRaisesRegex(ExecutionError, "offline maker"):
            self.run_maker(policy=QuotePolicy(exit_floor=D('0.01')))
        self.assertEqual((self.frames, self.exchange.orders()), (0, []))

    def test_quotes_both_sides_keeps_unchanged_quotes_and_cleans_up(self):
        result = self.run_maker(cycles=3)
        self.assertEqual(result['reason'], 'completed')
        self.assertEqual(result['orders_submitted'], 2)
        self.assertEqual(result['cycles_completed'], 3)
        self.assertTrue(result['cleanup_complete'])
        self.assertTrue(result['inventory_reconciled'])
        self.assertTrue(result['fills_reconciled'])
        self.assertEqual(result['fees_paid'], '0')
        self.assertEqual(self.exchange.orders(status='resting'), [])
        self.assertEqual([row['state'] for row in result['orders']], ['canceled', 'canceled'])
        events = [json.loads(line) for line in Path(result['report_path']).read_text().splitlines()]
        self.assertEqual(sum(event['type'] == 'quotes_kept' for event in events), 2)
        self.assertEqual(Path(result['report_path']).stat().st_mode & 0o777, 0o600)

    def test_changed_reference_cancels_old_pair_before_replacing(self):
        original = self.snapshot
        def move(ticker):
            if self.frames:
                self.external_bid = D('.46')
            return original(ticker)
        self.reader.snapshot.side_effect = move
        result = self.run_maker(cycles=2)
        self.assertEqual(result['orders_submitted'], 4)
        self.assertTrue(result['cleanup_complete'])
        self.assertTrue(all(order['status'] == 'canceled' for order in self.exchange.broker_orders.values()))

    def test_second_leg_rejection_cleans_up_first_leg(self):
        create = self.exchange.create
        calls = 0
        def reject_second(payload):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ExecutionError('rejected', status=400)
            return create(payload)
        with patch.object(self.exchange, 'create', side_effect=reject_second):
            result = self.run_maker(cycles=1)
        self.assertEqual(result['reason'], 'error')
        self.assertEqual(result['orders_submitted'], 1)
        self.assertTrue(result['cleanup_complete'])
        self.assertEqual(self.exchange.orders(status='resting'), [])

    def test_accepted_timeout_is_recovered_and_canceled_without_duplicate(self):
        create = self.exchange.create
        def timeout_second(payload):
            response = create(payload)
            if len(self.exchange.requests) == 2:
                raise ExecutionError('uncertain', uncertain=True)
            return response
        with patch.object(self.exchange, 'create', side_effect=timeout_second):
            result = self.run_maker(cycles=1)
        self.assertEqual(len(self.exchange.requests), 2)
        self.assertTrue(result['cleanup_complete'])
        self.assertEqual(self.exchange.orders(status='resting'), [])

    def test_cancel_failure_activates_stop_and_reports_unresolved_quotes(self):
        with patch.object(self.exchange, 'cancel', side_effect=ExecutionError('timeout', uncertain=True)):
            result = self.run_maker(cycles=1)
        self.assertFalse(result['cleanup_complete'])
        self.assertEqual(result['reason'], 'cleanup_failed')
        self.assertTrue((self.executor.state_dir / 'STOP').exists())

    def test_cancel_timeout_during_replacement_is_not_retried_by_final_cleanup(self):
        original = self.snapshot
        def move(ticker):
            if self.frames:
                self.external_bid = D('.46')
            return original(ticker)
        self.reader.snapshot.side_effect = move
        with patch.object(self.exchange, 'cancel', side_effect=ExecutionError('timeout', uncertain=True)) as cancel:
            result = self.run_maker(cycles=2)
        self.assertEqual(cancel.call_count, 2)
        self.assertFalse(result['cleanup_complete'])

    def test_completed_round_trip_reconciles_fees_and_replenishes_quotes(self):
        filled = False
        def fill_pair(seconds):
            nonlocal filled
            self.wait(seconds)
            if len(self.exchange.requests) == 2 and not filled:
                filled = True
                for index, order in enumerate(self.exchange.broker_orders.values(), 1):
                    order.update(status='executed', fill_count_fp='1', remaining_count_fp='0')
                    self.exchange.broker_fills.append({'fill_id': f'fill-{index}', 'order_id': order['order_id'],
                        'ticker': 'TEST', 'count_fp': '1', 'fee_cost': '.01', 'yes_price_dollars': order['yes_price_dollars']})
                self.exchange.cash = '100.04'
        result = run_market_maker(self.executor, 'TEST', cycles=2, wait=fill_pair)
        self.assertEqual(result['orders_submitted'], 4)
        self.assertEqual(result['filled_contracts'], '2')
        self.assertEqual(result['fees_paid'], '0.02')
        self.assertTrue(result['inventory_reconciled'])
        self.assertTrue(result['fills_reconciled'])
        self.assertTrue(result['cleanup_complete'])

    def test_stop_or_interrupt_between_legs_always_cleans_up(self):
        for interrupt in [False, True]:
            if interrupt:
                self.executor = DemoExecutor(self.exchange, Path(self.directory.name) / 'second-demo')
                self.exchange = FakeExchange()
                self.executor.client = self.exchange
            def stopping_wait(seconds):
                if interrupt:
                    raise KeyboardInterrupt
                stop_execution(self.executor.state_dir)
                self.wait(seconds)
            result = run_market_maker(self.executor, 'TEST', cycles=1, wait=stopping_wait)
            self.assertTrue(result['cleanup_complete'])
            self.assertEqual(self.exchange.orders(status='resting'), [])
            self.assertEqual(len(self.exchange.requests), 1)

    def test_future_forecast_pauses_without_order_placement(self):
        forecasts = Path(self.directory.name) / 'forecasts.json'
        forecasts.write_text(json.dumps({'schema_version': 1, 'ticker': 'TEST', 'forecasts': [
            {'as_of': datetime.fromtimestamp(NOW + 100, timezone.utc).isoformat(), 'source': 'future',
             'model': {'type': 'probability', 'probability_yes': '.8'}}]}))
        result = self.run_maker(cycles=1, forecast_path=forecasts)
        self.assertEqual(result['orders_submitted'], 0)
        self.assertTrue(result['cleanup_complete'])

    def test_another_executor_cannot_interleave_with_the_session(self):
        with self.executor.session():
            self.assertEqual(self.executor.local_orders(), [])
            with self.assertRaisesRegex(ExecutionError, 'Another demo command'):
                DemoExecutor(self.exchange, self.executor.state_dir).reconcile()

    def test_position_lag_pauses_quoting_and_stops_if_still_unreconciled(self):
        def fill_after_pair(seconds):
            self.wait(seconds)
            if len(self.exchange.requests) == 2:
                order = self.exchange.broker_orders['order-1']
                order.update(status='executed', fill_count_fp='1', remaining_count_fp='0')
                self.exchange.broker_fills = [{'fill_id': 'fill-1', 'order_id': 'order-1', 'ticker': 'TEST',
                                              'count_fp': '1', 'fee_cost': '.01', 'yes_price_dollars': '.47'}]
                # Positions intentionally remain stale at zero.
        result = run_market_maker(self.executor, 'TEST', cycles=2, wait=fill_after_pair)
        self.assertEqual(result['orders_submitted'], 2)
        self.assertTrue(result['cleanup_complete'])
        self.assertFalse(result['inventory_reconciled'])
        self.assertEqual(result['reason'], 'inventory_or_fills_unreconciled')
        self.assertEqual(result['fees_paid'], '0.01')

    def test_invalid_loop_settings_fail_without_creating_state(self):
        for settings in [{'cycles': 0}, {'cycles': 100}, {'interval': float('nan')}, {'interval': 0}]:
            with self.subTest(settings=settings), self.assertRaises(ExecutionError):
                self.run_maker(**settings)
        self.assertFalse(self.executor.state_dir.exists())
