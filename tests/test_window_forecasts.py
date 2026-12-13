"""Causal reference forecasts and their normal CLI/backtest integration."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'studies' / 'lbtrading'))
from window_forecasts import build_forecasts
from kalshiquant.maker_backtest import backtest_maker, SimulationPolicy
from kalshiquant.models import ForecastSeries, ModelError
from test_capture_backtest import events_for, snapshot, stamp, trade

ROOT = Path(__file__).resolve().parents[1]


def reference():
    return {'schema_version': 1, 'ticker': 'TEST', 'source': 'synthetic index',
            'rule_source': 'synthetic point fixing', 'sigma': '0.0001', 'sigma_as_of': stamp(-5),
            'start_times': [stamp(0)], 'end_times': [stamp(900)],
            'observations': [{'observed_at': stamp(t), 'available_at': stamp(t), 'price': str(p)}
                             for t, p in ((0, 100), (1, 100.01), (5, 100.05), (15, 99.99))]}


class WindowForecastTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ref = self.root / 'reference.json'
        self.capture = self.root / 'capture.jsonl'
        self.output = self.root / 'forecasts.json'
        frames = []
        for second in (1, 5, 15):
            book = snapshot(second)
            book['market']['close_time'] = stamp(900)
            frames.append((book, [trade('entry', 2.5)] if second == 5 else []))
        self.capture.write_text(''.join(json.dumps(e) + '\n' for e in events_for(frames)))

    def build(self, data=None):
        self.ref.write_text(json.dumps(data if data is not None else reference()))
        return build_forecasts(self.ref, self.capture)

    def test_forecasts_load_and_drive_backtester_with_exact_input_hashes(self):
        result = self.build()
        self.output.write_text(json.dumps(result))
        series = ForecastSeries.load(self.output)
        self.assertGreater(series.forecasts[0].probability_yes, .5)
        self.assertLess(series.forecasts[-1].probability_yes, .5)
        report = backtest_maker(self.capture, policy=SimulationPolicy(max_forecast_age_seconds=2),
                               forecast_path=self.output)
        self.assertEqual(report['reference_mode'], 'external_forecast')
        self.assertEqual(report['fill_count'], 1)
        self.assertEqual(len(report['forecast_observations']), 3)
        for name, path in (('reference', self.ref), ('capture', self.capture)):
            self.assertEqual(result['provenance'][name+'_sha256'], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_future_prices_cannot_change_earlier_forecasts(self):
        plain = self.build()['forecasts']
        data = reference()
        data['observations'].append({'observed_at': stamp(899), 'available_at': stamp(899), 'price': '999'})
        self.assertEqual(self.build(data)['forecasts'], plain)

    def test_unavailable_latest_price_uses_only_the_fresh_prior_observation(self):
        data = reference()
        data['observations'][1]['available_at'] = stamp(6)
        result = self.build(data)
        self.assertEqual(result['forecasts'][0]['reference_observed_at'], stamp(0))
        self.assertEqual(result['forecasts'][0]['model']['probability_yes'], '0.5')
        # When the delayed older tick arrives it cannot replace the newer time-5 tick.
        data['observations'][-1]['available_at'] = stamp(16)
        self.ref.write_text(json.dumps(data))
        with self.assertRaisesRegex(ModelError, 'stale'):
            build_forecasts(self.ref, self.capture)

    def test_exact_opening_fixing_must_be_available_even_if_price_is_fresh(self):
        data = reference()
        data['observations'][0]['available_at'] = stamp(2)
        with self.assertRaisesRegex(ModelError, 'fixing observation'):
            self.build(data)

    def test_averaged_contract_uses_exact_fixing_samples(self):
        data = reference()
        data['start_times'] = [stamp(-1), stamp(0)]
        data['end_times'] = [stamp(899), stamp(900)]
        data['observations'].insert(0, {'observed_at': stamp(-1), 'available_at': stamp(-1), 'price': '99.9'})
        result = self.build(data)
        self.assertEqual(result['forecasts'][0]['fixings_seen'], {'start': 2, 'end': 0})
        self.assertGreater(float(result['forecasts'][0]['model']['probability_yes']), .5)
        data['observations'].pop(0)
        with self.assertRaisesRegex(ModelError, 'fixing observation'):
            self.build(data)

    def test_partial_end_average_requires_each_published_fixing(self):
        data = reference()
        data['end_times'] = [stamp(10), stamp(900)]
        data['observations'].insert(3, {'observed_at': stamp(10), 'available_at': stamp(10), 'price': '100.1'})
        result = self.build(data)
        self.assertEqual(result['forecasts'][-1]['fixings_seen'], {'start': 1, 'end': 1})
        data['observations'][3]['available_at'] = stamp(16)
        with self.assertRaisesRegex(ModelError, 'fixing observation'):
            self.build(data)

    def test_future_sigma_wrong_market_and_close_are_refused(self):
        for field, value, message in (('sigma_as_of', stamp(2), 'Volatility'),
                                      ('ticker', 'OTHER', 'ticker'),
                                      ('end_times', [stamp(901)], 'close')):
            with self.subTest(field=field), self.assertRaisesRegex(ModelError, message):
                data = reference(); data[field] = value
                self.build(data)

    def test_invalid_prices_times_and_schedules_are_refused(self):
        bad = []
        for price in ('NaN', '0', '-1', '1e999'):
            data = reference(); data['observations'][0]['price'] = price; bad.append(data)
        for field, value in (('sigma', '0'), ('sigma', '1e308'), ('start_times', []), ('end_times', [stamp(0)])):
            data = reference(); data[field] = value; bad.append(data)
        data = reference(); data['observations'][1]['observed_at'] = stamp(0); bad.append(data)
        data = reference(); data['observations'][1]['available_at'] = stamp(0); bad.append(data)
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ModelError): self.build(data)

    def test_cli_writes_loadable_file_and_preserves_existing_output_on_failure(self):
        self.ref.write_text(json.dumps(reference()))
        command = [sys.executable, str(ROOT/'studies/lbtrading/window_forecasts.py'),
                   str(self.ref), str(self.capture), '--output', str(self.output)]
        env = {**os.environ, 'PYTHONPATH': str(ROOT/'src')}
        completed = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(ForecastSeries.load(self.output).forecasts), 3)
        original = self.output.read_bytes()
        self.assertNotEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
        self.assertEqual(self.output.read_bytes(), original)
        self.output.unlink()
        data = reference(); data['observations'].pop()
        self.ref.write_text(json.dumps(data))
        self.assertNotEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
        self.assertFalse(self.output.exists())
