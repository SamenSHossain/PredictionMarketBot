from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from kalshiquant.models import Forecast, ForecastSeries, ModelError, normal_threshold_probability, timestamp
from kalshiquant.strategy import ResearchPolicy, choose_entry, estimated_fee


class ModelTests(TestCase):
    def test_normal_threshold_known_probabilities_and_complements(self):
        self.assertEqual(normal_threshold_probability(D('100'), D('2'), D('100'), 'above'), D('0.5'))
        above = normal_threshold_probability(D('100'), D('2'), D('102'), 'above')
        below = normal_threshold_probability(D('100'), D('2'), D('102'), 'below')
        self.assertAlmostEqual(float(above), 0.15865525393145707)
        self.assertAlmostEqual(float(above + below), 1)
        with self.assertRaises(ModelError):
            normal_threshold_probability(D('100'), D('0'), D('102'), 'above')

    def test_forecast_selection_cannot_use_future_or_stale_inputs(self):
        first = Forecast(timestamp('2026-12-08T12:00:00Z'), 'early', D('0.4'))
        later = Forecast(timestamp('2026-12-08T12:01:00Z'), 'later', D('0.9'))
        series = ForecastSeries('TEST', [first, later])
        self.assertIsNone(series.at(timestamp('2026-12-08T11:59:59Z'), 30))
        self.assertEqual(series.at(timestamp('2026-12-08T12:00:10Z'), 30), first)
        self.assertIsNone(series.at(timestamp('2026-12-08T12:00:31Z'), 30))
        self.assertEqual(series.at(timestamp('2026-12-08T12:01:00Z'), 30), later)
        with self.assertRaises(ModelError):
            ForecastSeries('TEST', [later, first])

    def test_forecast_file_parses_normal_and_direct_models(self):
        payload = {'schema_version': 1, 'ticker': 'TEST', 'forecasts': [
            {'as_of': '2026-12-08T12:00:00Z', 'source': 'synthetic', 'model': {
                'type': 'normal_threshold', 'mean': '100', 'stddev': '2', 'threshold': '100', 'direction': 'above'}},
            {'as_of': '2026-12-08T12:01:00Z', 'source': 'quant', 'model': {'type': 'probability', 'probability_yes': '0.75'}}]}
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'forecasts.json'
            path.write_text(json.dumps(payload))
            series = ForecastSeries.load(path)
        self.assertEqual([f.probability_yes for f in series.forecasts], [D('0.5'), D('0.75')])
        with self.assertRaises(ModelError):
            timestamp('2026-12-08T12:00:00')


class StrategyTests(TestCase):
    def test_fee_rounding_is_applied_to_aggregate_cost(self):
        policy = ResearchPolicy()
        self.assertEqual(estimated_fee(D('.50'), 100, policy), D('1.75'))
        self.assertEqual(estimated_fee(D('.50'), 1, policy), D('.02'))
        self.assertEqual(estimated_fee(D('.4201'), 1, policy), D('.0199'))
        self.assertEqual(estimated_fee(D('.5'), 10, ResearchPolicy(fee_multiplier=D('0'))), D('0'))

    def test_fee_and_slippage_can_turn_gross_edge_into_no_trade(self):
        decision = choose_entry(D('.6'), {'yes_bid': '.55', 'yes_ask': '.57'}, ResearchPolicy(slippage=D('0')))
        self.assertEqual(decision['reason'], 'edge_below_threshold')

    def test_yes_and_no_are_compared_with_their_own_costs(self):
        quotes = {'yes_bid': '.48', 'yes_ask': '.50'}
        self.assertEqual(choose_entry(D('.7'), quotes, ResearchPolicy())['side'], 'yes')
        self.assertEqual(choose_entry(D('.2'), quotes, ResearchPolicy())['side'], 'no')
        self.assertEqual(choose_entry(D('.5'), quotes, ResearchPolicy())['action'], 'no_trade')

    def test_unusable_books_and_invalid_policy_are_rejected(self):
        self.assertEqual(choose_entry(D('.8'), {'yes_bid': None, 'yes_ask': '.5'}, ResearchPolicy())['reason'], 'missing_quote_side')
        self.assertEqual(choose_entry(D('.8'), {'yes_bid': '.7', 'yes_ask': '.5'}, ResearchPolicy())['reason'], 'invalid_or_crossed_book')
        for values in [{'bankroll': D('NaN')}, {'max_contracts': 0}, {'min_edge': D('-1')}, {'fee_rounding': D('0')}]:
            with self.subTest(values=values), self.assertRaises(ModelError):
                ResearchPolicy(**values)
