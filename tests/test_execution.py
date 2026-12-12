from copy import deepcopy
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from kalshiquant.config import Settings
from kalshiquant.demo_api import ExecutionError
from kalshiquant.execution import DemoExecutor, DemoLimits, stop_execution


NOW = 1800000000


class FakeExchange:
    base_url = 'https://external-api.demo.kalshi.co/trade-api/v2'
    identity = 'synthetic-demo-key'

    def __init__(self):
        self.broker_orders = {}
        self.broker_fills = []
        self.requests = []
        self.cash = '100'
        self.holdings = []
        self.hide_orders = False

    def balance(self):
        return {'balance_dollars': self.cash}

    def positions(self):
        return deepcopy(self.holdings)

    def orders(self, status=None):
        if self.hide_orders:
            return []
        return [deepcopy(row) for row in self.broker_orders.values() if not status or row['status'] == status]

    def order(self, order_id):
        return deepcopy(self.broker_orders[order_id])

    def fills(self, order_id):
        return [deepcopy(fill) for fill in self.broker_fills if fill['order_id'] == order_id]

    def market(self, ticker):
        return {'ticker': ticker, 'status': 'active', 'notional_value_dollars': '1.00',
                'close_time': datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
                'price_ranges': [{'start': '0.01', 'end': '0.99', 'step': '0.01'}]}

    def create(self, payload):
        self.requests.append(deepcopy(payload))
        order_id = 'order-' + str(len(self.requests))
        ioc = payload['time_in_force'] == 'immediate_or_cancel'
        remaining = '0' if ioc else payload['count']
        self.broker_orders[order_id] = {
            'order_id': order_id, 'ticker': payload['ticker'], 'client_order_id': payload['client_order_id'],
            'book_side': payload['side'], 'yes_price_dollars': payload['price'],
            'fill_count_fp': '0', 'remaining_count_fp': remaining, 'initial_count_fp': payload['count'],
            'status': 'canceled' if ioc else 'resting'}
        return {'order_id': order_id, 'client_order_id': payload['client_order_id'], 'fill_count': '0', 'remaining_count': remaining}

    def cancel(self, order_id, ticker):
        order = self.broker_orders[order_id]
        reduced = order['remaining_count_fp']
        order.update(status='canceled', remaining_count_fp='0')
        return {'order_id': order_id, 'reduced_by': reduced}


class ExecutionTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state_dir = Path(self.directory.name) / 'demo'
        self.exchange = FakeExchange()
        self.executor = DemoExecutor(self.exchange, self.state_dir)
        self.clock = patch('kalshiquant.execution.time.time', return_value=NOW).start()
        self.addCleanup(patch.stopall)

    def journal(self):
        with closing(sqlite3.connect(self.state_dir / 'orders.sqlite3')) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM orders ORDER BY created')]

    def advance(self):
        self.clock.return_value += 3

    def test_post_only_order_maps_no_to_yes_ask_and_expires(self):
        result = self.executor.place('TEST', 'no', 1, D('.40'))
        payload = self.exchange.requests[0]
        self.assertEqual(payload['side'], 'ask')
        self.assertEqual(payload['price'], '0.6000')
        self.assertTrue(payload['post_only'])
        self.assertEqual(payload['expiration_time'], NOW + 30)
        self.assertEqual(payload['self_trade_prevention_type'], 'taker_at_cross')
        self.assertEqual(result['state'], 'open')
        self.assertEqual(self.journal()[0]['order_id'], 'order-1')
        self.assertEqual((self.state_dir / 'orders.sqlite3').stat().st_mode & 0o777, 0o600)

    def test_accepted_timeout_cannot_duplicate_until_reconciled(self):
        original = self.exchange.create
        def accepted_timeout(payload):
            original(payload)
            raise ExecutionError('timeout', uncertain=True)
        with patch.object(self.exchange, 'create', side_effect=accepted_timeout):
            with self.assertRaises(ExecutionError):
                self.executor.place('TEST', 'yes', 1, D('.40'))
        self.assertEqual(self.journal()[0]['state'], 'unknown')
        self.exchange.hide_orders = True
        self.advance()
        with self.assertRaisesRegex(ExecutionError, 'reconciliation'):
            DemoExecutor(self.exchange, self.state_dir).place('TEST', 'yes', 1, D('.40'))
        self.assertEqual(len(self.exchange.requests), 1)
        self.exchange.hide_orders = False
        result = self.executor.reconcile()
        self.assertEqual(result['orders'][0]['state'], 'open')
        self.assertEqual(len(self.exchange.requests), 1)

    def test_retry_does_not_submit_again_even_when_uncertain_order_becomes_visible(self):
        original = self.exchange.create
        def accepted_timeout(payload):
            original(payload)
            raise ExecutionError('timeout', uncertain=True)
        with patch.object(self.exchange, 'create', side_effect=accepted_timeout):
            with self.assertRaises(ExecutionError):
                self.executor.place('TEST', 'yes', 1, D('.40'))
        self.advance()
        with self.assertRaisesRegex(ExecutionError, 'new intent'):
            self.executor.place('TEST', 'yes', 1, D('.40'))
        self.assertEqual(len(self.exchange.requests), 1)
        self.assertEqual(self.journal()[0]['state'], 'open')

    def test_malformed_success_is_uncertain_and_journaled(self):
        with patch.object(self.exchange, 'create', return_value={'unexpected': True}):
            with self.assertRaises(ExecutionError) as caught:
                self.executor.place('TEST', 'yes', 1, D('.40'))
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(self.journal()[0]['state'], 'unknown')

    def test_explicit_rejection_releases_pending_quantity(self):
        with patch.object(self.exchange, 'create', side_effect=ExecutionError('HTTP 400', status=400)):
            with self.assertRaises(ExecutionError):
                self.executor.place('TEST', 'yes', 1, D('.40'))
        self.assertEqual(self.journal()[0]['state'], 'rejected')
        self.assertEqual(self.journal()[0]['remaining'], '0')

    def test_partial_fill_during_cancel_reconciles_idempotently(self):
        self.executor.place('TEST', 'yes', 1, D('.40'))
        order = self.exchange.broker_orders['order-1']
        order.update(fill_count_fp='0.50', remaining_count_fp='0.50')
        self.exchange.broker_fills.append({'fill_id': 'fill-1', 'order_id': 'order-1', 'ticker': 'TEST',
                                          'count_fp': '0.50', 'fee_cost': '0.01', 'yes_price_dollars': '0.40'})
        self.executor.cancel('order-1')
        self.assertEqual(self.journal()[0]['state'], 'cancel_pending')
        first = self.executor.reconcile()
        second = self.executor.reconcile()
        self.assertEqual(first['fills_recorded'], 1)
        self.assertEqual(second['fills_recorded'], 1)
        self.assertEqual(second['orders'][0]['filled'], '0.50')
        self.assertEqual(second['orders'][0]['state'], 'canceled')

    def test_confirmed_terminal_order_with_complete_fills_needs_no_more_history_reads(self):
        self.executor.place('TEST', 'yes', 1, D('.40'))
        self.executor.cancel('order-1')
        self.executor.reconcile()
        with patch.object(self.exchange, 'order', side_effect=ExecutionError('archived')) as read:
            self.executor.reconcile()
        read.assert_not_called()

    def test_stop_blocks_new_orders_but_allows_cancel_despite_read_failure(self):
        self.executor.place('TEST', 'yes', 1, D('.40'))
        stop_execution(self.state_dir)
        self.advance()
        with self.assertRaisesRegex(ExecutionError, 'stop'):
            self.executor.place('OTHER', 'yes', 1, D('.40'))
        with patch.object(self.exchange, 'fills', side_effect=ExecutionError('read failed')):
            result = self.executor.cancel_all()
        self.assertEqual(len(result['cancellations']), 1)
        self.assertEqual(result['failed_order_ids'], [])

    def test_stop_and_signal_expiry_are_checked_immediately_before_send(self):
        def stop_during_preflight(ticker):
            stop_execution(self.state_dir)
            return FakeExchange.market(self.exchange, ticker)
        with patch.object(self.exchange, 'market', side_effect=stop_during_preflight):
            with self.assertRaises(ExecutionError):
                self.executor.place('TEST', 'yes', 1, D('.40'))
        self.assertEqual(self.exchange.requests, [])
        (self.state_dir / 'STOP').unlink()
        self.advance()
        with self.assertRaisesRegex(ExecutionError, 'expired'):
            self.executor.place('TEST', 'yes', 1, D('.40'), valid_until=NOW - 1)
        self.assertEqual(self.exchange.requests, [])

    def test_invalid_orders_and_insufficient_cash_never_submit(self):
        for values in [('TEST', 'yes', 2, D('.4')), ('TEST', 'yes', 1, D('NaN')),
                       ('../OTHER', 'yes', 1, D('.4')), ('TEST', 'yes', 1, D('.40001'))]:
            with self.subTest(values=values), self.assertRaises(ExecutionError):
                self.executor.place(*values)
        self.exchange.cash = '.1'
        with self.assertRaisesRegex(ExecutionError, 'cash'):
            self.executor.place('TEST', 'yes', 1, D('.4'))
        self.assertEqual(self.exchange.requests, [])

    def test_remote_exposure_open_order_and_cumulative_limits(self):
        self.exchange.holdings = [{'ticker': 'TEST', 'position_fp': '5'}]
        with self.assertRaisesRegex(ExecutionError, 'market contract'):
            self.executor.place('TEST', 'yes', 1, D('.4'))
        self.exchange.holdings = []
        self.executor = DemoExecutor(self.exchange, self.state_dir, DemoLimits(max_cumulative_cost_dollars=D('1')))
        with self.assertRaisesRegex(ExecutionError, 'cumulative'):
            self.executor.place('TEST', 'yes', 1, D('.4'))
        self.executor = DemoExecutor(self.exchange, self.state_dir, DemoLimits(max_open_orders=1))
        self.executor.place('TEST', 'yes', 1, D('.4'))
        self.advance()
        with self.assertRaisesRegex(ExecutionError, 'open-order'):
            self.executor.place('OTHER', 'yes', 1, D('.4'))

    def test_process_lock_identity_binding_and_unowned_cancellation(self):
        with self.executor._locked():
            with self.assertRaisesRegex(ExecutionError, 'Another demo command'):
                DemoExecutor(self.exchange, self.state_dir).reconcile()
        with self.assertRaisesRegex(ExecutionError, 'not owned'):
            self.executor.cancel('some-other-order')
        self.exchange.identity = 'different-key'
        with self.assertRaisesRegex(ExecutionError, 'different demo key'):
            self.executor.reconcile()

    def test_production_destination_is_rejected_before_key_loading(self):
        settings = Settings(env='sandbox', log_level='INFO', data_dir=Path('data'),
                            kalshi_rest_base_url='https://external-api.kalshi.com/trade-api/v2',
                            kalshi_ws_base_url='wss://example.test', kalshi_api_key_id='test-key',
                            kalshi_private_key_path=Path('/should/not/be/opened'))
        with patch('kalshiquant.execution.RequestSigner.from_file') as load:
            with self.assertRaises(ExecutionError):
                DemoExecutor.from_settings(settings)
        load.assert_not_called()
        self.assertNotIn('test-key', repr(settings))
