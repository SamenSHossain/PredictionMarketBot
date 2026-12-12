"""Matched backtests, independent labels, fixed-horizon scores and failure reporting."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'studies' / 'lbtrading'))
import window_evaluate
from window_evaluate import DEFAULT_SIMULATION, evaluate_windows
from kalshiquant.models import ModelError
from test_window_forecasts import reference
from test_capture_backtest import events_for, snapshot, stamp, trade


class WindowEvaluationTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manifest = self.root / 'manifest.json'
        self.output = self.root / 'reports'
        self.data = {'schema_version': 1, 'windows': [self.make_window('one')]}

    def make_window(self, name, ticker='TEST'):
        frames = []
        for second in (1, 5, 15):
            book = snapshot(second)
            book['ticker'] = book['market']['ticker'] = ticker
            book['market']['close_time'] = stamp(900)
            # One possible execution, after quote activation and before its expiry.
            prints = [trade('entry', 2.5)] if second == 5 else []
            for item in prints: item['ticker'] = ticker
            frames.append((book, prints))
        events = events_for(frames)
        events[0]['ticker'] = ticker
        events[-1]['summary']['ticker'] = ticker
        capture = self.root / (name + '.jsonl')
        capture.write_text(''.join(json.dumps(event) + '\n' for event in events))
        ref = reference(); ref['ticker'] = ticker
        (self.root / (name + '-ref.json')).write_text(json.dumps(ref))
        return {'id': name, 'capture': capture.name, 'reference': name + '-ref.json',
                'outcome': {'result': 'yes', 'available_at': stamp(901), 'source': 'synthetic settlement'}}

    def run_evaluation(self, **kwargs):
        self.manifest.write_text(json.dumps(self.data))
        return evaluate_windows(self.manifest, self.output, score_seconds_to_close=885,
                                score_tolerance=10, **kwargs)

    def test_real_entry_points_match_settings_score_and_record_settlement(self):
        result = self.run_evaluation()
        self.assertEqual(result['status'], 'completed')
        row = result['windows'][0]
        self.assertEqual(row['primary_score']['as_of'], stamp(15))
        self.assertEqual(row['primary_score']['status'], 'scored')
        p = row['primary_score']['probabilities']['model']
        self.assertAlmostEqual(row['primary_score']['brier']['model'], (p-1)**2)
        self.assertEqual(result['calibration']['model']['windows'], 1)
        self.assertEqual(sum(cell['windows'] for cell in result['calibration']['model']['bins']), 1)
        self.assertEqual(row['backtests']['model']['fill_count'], 1)
        reports = [json.loads((self.output/'window-000'/f'{name}-backtest.json').read_text())
                   for name in ('model', 'book')]
        self.assertEqual(reports[0]['simulation_policy'], reports[1]['simulation_policy'])
        self.assertEqual(reports[0]['quote_policy'], reports[1]['quote_policy'])
        self.assertEqual(reports[0]['simulation_policy']['quote_ttl_seconds'], 2)
        self.assertEqual(reports[0]['forecast_sha256'], hashlib.sha256((self.output/'window-000/forecasts.json').read_bytes()).hexdigest())
        self.assertEqual(row['backtests']['model']['settlement_pnl'], reports[0]['settlement_pnl_if_yes'])
        self.assertEqual(result['scope']['distinct_closes'], 1)

    def test_unknown_outcome_keeps_predictions_and_backtests_without_fake_scores(self):
        self.data['windows'][0]['outcome'] = None
        result = self.run_evaluation()
        row = result['windows'][0]
        self.assertEqual(row['primary_score']['status'], 'unlabelled')
        self.assertIsNone(row['primary_score']['brier']['model'])
        self.assertIsNone(row['backtests']['model']['settlement_pnl'])
        self.assertIsNone(result['calibration']['model']['mean_brier'])
        self.assertEqual(result['paired_settlement']['windows'], 0)

    def test_one_score_per_market_and_one_day_for_correlated_windows(self):
        self.data['windows'].append(self.make_window('two', 'OTHER'))
        result = self.run_evaluation()
        self.assertEqual(result['calibration']['model']['windows'], 2)
        self.assertEqual(result['scope']['distinct_closes'], 1)
        self.assertEqual(len(result['scope']['utc_close_days']), 1)
        self.assertEqual(result['paired_settlement']['windows'], 2)

    def test_settlement_label_cannot_change_forecasts_or_fills(self):
        first = self.run_evaluation()
        original = (self.output/'window-000/forecasts.json').read_bytes()
        self.output = self.root/'second'
        self.data['windows'][0]['outcome']['result'] = 'no'
        second = self.run_evaluation()
        self.assertEqual(original, (self.output/'window-000/forecasts.json').read_bytes())
        self.assertEqual(first['windows'][0]['backtests']['model']['fill_count'],
                         second['windows'][0]['backtests']['model']['fill_count'])
        self.assertNotEqual(first['windows'][0]['primary_score']['brier']['model'],
                            second['windows'][0]['primary_score']['brier']['model'])

    def test_bad_window_is_preserved_while_other_window_finishes(self):
        self.data['windows'][0]['outcome']['available_at'] = stamp(899)
        self.data['windows'].append(self.make_window('two', 'OTHER'))
        result = self.run_evaluation()
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['failed_windows'], 1)
        self.assertIn('before the final fixing', result['windows'][0]['error'])
        self.assertEqual(result['windows'][1]['status'], 'evaluated')
        self.assertTrue((self.output/'window-000/result.json').exists())
        self.assertTrue((self.output/'summary.json').exists())

    def test_missing_horizon_stays_missing_and_does_not_pick_a_different_time(self):
        self.manifest.write_text(json.dumps(self.data))
        result = evaluate_windows(self.manifest, self.output)
        self.assertEqual(result['windows'][0]['primary_score']['status'], 'missing_horizon')
        self.assertIsNone(result['calibration']['model']['mean_brier'])
        self.assertEqual(result['windows'][0]['status'], 'evaluated')

    def test_bad_book_at_selected_horizon_cannot_shift_score_to_an_earlier_frame(self):
        capture = self.root/'one.jsonl'
        events = [json.loads(line) for line in capture.read_text().splitlines()]
        for event in events:
            if event['type'] == 'market_frame' and event['snapshot']['observed_at'] == stamp(15):
                event['snapshot']['orderbook_response']['orderbook_fp']['yes_dollars'] = []
        capture.write_text(''.join(json.dumps(event)+'\n' for event in events))
        result = self.run_evaluation()
        score = result['windows'][0]['primary_score']
        self.assertEqual(score['status'], 'unusable_book')
        self.assertEqual(score['as_of'], stamp(15))
        self.assertEqual(result['calibration']['model']['windows'], 0)

    def test_duplicate_capture_and_invalid_settings_fail_before_output_creation(self):
        other = deepcopy(self.data['windows'][0]); other['id'] = 'duplicate'
        self.data['windows'].append(other)
        with self.assertRaisesRegex(ModelError, 'only once'): self.run_evaluation()
        self.assertFalse(self.output.exists())
        self.data['windows'].pop()
        for sim in (replace(DEFAULT_SIMULATION, quote_ttl_seconds=3),
                    replace(DEFAULT_SIMULATION, latency_seconds=Decimal('2'))):
            with self.assertRaises(ModelError): self.run_evaluation(simulation=sim)
        self.assertFalse(self.output.exists())

    def test_duplicate_ticker_cannot_inflate_calibration_count(self):
        self.data['windows'].append(self.make_window('two'))
        result = self.run_evaluation()
        self.assertEqual(result['failed_windows'], 1)
        self.assertEqual(result['calibration']['model']['windows'], 1)

    def test_changed_input_is_rejected_and_error_is_retained(self):
        original = window_evaluate.backtest_maker
        def changed(*args, **kwargs):
            report = original(*args, **kwargs)
            report['input_sha256'] = 'changed'
            return report
        with patch.object(window_evaluate, 'backtest_maker', side_effect=changed):
            result = self.run_evaluation()
        self.assertEqual(result['status'], 'failed')
        self.assertIn('Capture changed', result['windows'][0]['error'])

    def test_invalid_reference_is_frozen_even_for_failed_window(self):
        raw = b'{"schema_version":'
        (self.root / 'one-ref.json').write_bytes(raw)
        result = self.run_evaluation()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual((self.output / 'window-000/reference.json').read_bytes(), raw)

    def test_scoring_and_backtest_must_use_the_same_forecasts(self):
        original = window_evaluate.backtest_maker

        def changed(*args, **kwargs):
            path = kwargs['forecast_path']
            path.write_bytes(path.read_bytes() + b' ')
            return original(*args, **kwargs)

        with patch.object(window_evaluate, 'backtest_maker', side_effect=changed):
            result = self.run_evaluation()
        self.assertEqual(result['status'], 'failed')
        self.assertIn('Forecasts changed', result['windows'][0]['error'])

    def test_cli_and_archived_source_reproduce_from_another_directory(self):
        self.manifest.write_text(json.dumps(self.data))
        command = [sys.executable, str(ROOT/'studies/lbtrading/window_evaluate.py'), str(self.manifest),
                   '--score-seconds-to-close', '885', '--score-tolerance', '10', '--output-dir', str(self.output)]
        env = {**os.environ, 'PYTHONPATH': str(ROOT/'src')}
        run = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        summary = json.loads((self.output/'summary.json').read_text())
        command[1] = str(self.output/'source/studies/lbtrading/window_evaluate.py')
        command[-1] = str(self.root/'replayed')
        env['PYTHONPATH'] = str(self.output/'source')
        run = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        replay = json.loads((self.root/'replayed/summary.json').read_text())
        self.assertEqual(summary, replay)
        self.assertEqual((self.output/'source-manifest.json').read_bytes(),
                         (self.root/'replayed/source-manifest.json').read_bytes())
        self.assertNotEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
