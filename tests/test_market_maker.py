from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path
from unittest import TestCase

from kalshiquant.market_maker import QuotePolicy, QuoteState, external_book, plan_quotes
from kalshiquant.models import ModelError


ROOT = Path(__file__).resolve().parents[1]


class QuoteTests(TestCase):
    def setUp(self):
        self.snapshot = json.loads((ROOT / 'examples/market-making-snapshot.json').read_text())

    def test_balanced_book_produces_profitable_by_model_passive_bid_and_ask(self):
        plan, state = plan_quotes(self.snapshot, D('0'))
        self.assertEqual(plan['reference'], D('.5'))
        self.assertEqual([leg['yes_price'] for leg in plan['legs']], [D('.47'), D('.53')])
        self.assertTrue(all(leg['estimated_edge'] >= D('.01') for leg in plan['legs']))
        self.assertLess(plan['legs'][0]['yes_price'], plan['external_ask'])
        self.assertGreater(plan['legs'][1]['yes_price'], plan['external_bid'])

    def test_inventory_skew_moves_quotes_and_cap_disables_risk_increasing_side(self):
        flat, _ = plan_quotes(self.snapshot, D('0'))
        long, _ = plan_quotes(self.snapshot, D('1'))
        self.assertLess(long['reservation_price'], flat['reservation_price'])
        self.assertLess(long['legs'][0]['yes_price'], flat['legs'][0]['yes_price'])
        self.assertLess(long['legs'][1]['yes_price'], flat['legs'][1]['yes_price'])
        capped, _ = plan_quotes(self.snapshot, D('2'))
        self.assertEqual([leg['side'] for leg in capped['legs']], ['no'])
        short, _ = plan_quotes(self.snapshot, D('-2'))
        self.assertEqual([leg['side'] for leg in short['legs']], ['yes'])

    def test_depth_imbalance_changes_microprice_and_external_forecast_overrides_it(self):
        self.snapshot['orderbook_response']['orderbook_fp']['yes_dollars'][-1][1] = '300.00'
        plan, _ = plan_quotes(self.snapshot, D('0'))
        self.assertEqual(plan['raw_reference'], D('.525'))
        external, _ = plan_quotes(self.snapshot, D('0'), probability_yes=D('.6'), source='test-model')
        self.assertEqual(external['raw_reference'], D('.6'))
        self.assertEqual(external['source'], 'test-model')

    def test_fees_widen_quotes_and_high_volatility_pauses(self):
        low, _ = plan_quotes(self.snapshot, D('0'), QuotePolicy(maker_fee_rate=D('0')))
        high, _ = plan_quotes(self.snapshot, D('0'), QuotePolicy(fee_multiplier=D('10')))
        self.assertLess(high['legs'][0]['price'], low['legs'][0]['price'])
        plan, _ = plan_quotes(self.snapshot, D('0'), state=QuoteState(D('.5'), D('.5'), D('.2')))
        self.assertEqual(plan['reason'], 'volatility_too_high')

    def test_reference_jump_withdraws_and_resets_center(self):
        plan, state = plan_quotes(self.snapshot, D('0'), state=QuoteState(D('.2'), D('.2')), probability_yes=D('.5'))
        self.assertEqual(plan['reason'], 'reference_jump')
        self.assertEqual(state.reference, D('.5'))

    def test_missing_thin_crossed_or_near_close_books_pause(self):
        for case in ['empty', 'thin', 'crossed', 'near_close']:
            snapshot = deepcopy(self.snapshot)
            book = snapshot['orderbook_response']['orderbook_fp']
            if case == 'empty':
                book['yes_dollars'] = []
            elif case == 'thin':
                book['yes_dollars'][-1][1] = '0.50'
            elif case == 'crossed':
                book['yes_dollars'][-1][0] = '0.70'
            else:
                snapshot['market']['close_time'] = '2026-12-08T12:00:05Z'
            with self.subTest(case=case):
                plan, _ = plan_quotes(snapshot, D('0'))
                self.assertEqual(plan['action'], 'pause')

    def test_own_orders_do_not_move_reference_or_count_as_external_liquidity(self):
        original = deepcopy(self.snapshot)
        self.snapshot['orderbook_response']['orderbook_fp']['yes_dollars'].append(['0.47', '1'])
        row = {'ticker': self.snapshot['ticker'], 'side': 'yes', 'price': '.47', 'remaining': '1', 'state': 'open'}
        stripped = external_book(self.snapshot, [row])
        plan, _ = plan_quotes(stripped, D('0'))
        self.assertEqual(plan['reference'], D('.5'))
        self.assertEqual(stripped['orderbook_response'], original['orderbook_response'])
        self.assertEqual(len(self.snapshot['orderbook_response']['orderbook_fp']['yes_dollars']), 3)

    def test_invalid_policy_values_are_rejected(self):
        for values in [{'alpha': D('0')}, {'min_edge': D('NaN')}, {'max_inventory': D('0')}, {'quantity': 100}]:
            with self.subTest(values=values), self.assertRaises(ModelError):
                QuotePolicy(**values)
