"""Synthetic settlement history, timestamp provenance and forecast integration."""

from datetime import timedelta
import hashlib
from io import BytesIO
import json
from math import sqrt
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'studies' / 'lbtrading'))
from kalshiquant.models import ModelError
from test_capture_backtest import BASE, events_for, snapshot, stamp
from window_forecasts import build_forecasts
from window_volatility import COUNT, STEP, WEEK, estimate, fetch, prepare, verify


END = BASE.replace(hour=0)
RECEIVED = END + timedelta(seconds=10)
AVERAGE = "the simple average of the sixty seconds of CF Benchmarks' BRTI before "


def market(i):
    start = END - WEEK + i * STEP
    close = start + STEP
    up = i % 2 == 0
    return {'ticker': f'KXBTC15M-SYNTH-{i}', 'market_type': 'binary', 'status': 'finalized',
            'strike_type': 'greater_or_equal', 'custom_strike': {'round_digits': '2'},
            'rules_primary': f'If {AVERAGE}close is at least {AVERAGE}open, then the market resolves to Yes.',
            'open_time': start.isoformat(), 'close_time': close.isoformat(),
            'settlement_ts': (close + timedelta(seconds=1)).isoformat(),
            'floor_strike': 100 if up else 101.0, 'expiration_value': '101.00' if up else '100.00',
            'result': 'yes' if up else 'no', 'settlement_value_dollars': '1.0000' if up else '0.0000'}


def response(*markets, cursor=''):
    return json.dumps({'markets': list(markets), 'cursor': cursor}).encode()


def template():
    return {'schema_version': 1, 'ticker': 'KXBTC15M-SYNTH-NEXT', 'source': 'Synthetic BRTI',
            'rule_source': 'synthetic averaged contract',
            'start_times': [stamp(i) for i in range(-59, 1)],
            'end_times': [stamp(i) for i in range(841, 901)],
            'observations': [{'observed_at': stamp(i), 'available_at': stamp(i),
                              'price': '100' if i <= 0 else '100.10'} for i in range(-59, 2)]}


class Estimates(TestCase):
    def test_complete_week_adjusts_for_two_averages_and_uses_every_move(self):
        raw = response(*(market(i) for i in reversed(range(672))))
        result = estimate(raw, END, RECEIVED)
        self.assertEqual(result['windows'], 672)
        self.assertEqual(result['missing_closes'], [])
        self.assertAlmostEqual(result['variance_seconds'], 900 - (60**2 - 1) / 180)
        expected = sqrt((.01**2 + (1/101)**2) / (2 * (900 - (60**2 - 1) / 180)))
        self.assertAlmostEqual(float(result['sigma']), expected, places=15)
        self.assertEqual(result['markets_sha256'], hashlib.sha256(raw).hexdigest())

    def test_gaps_are_explicit_and_do_not_create_a_long_return(self):
        raw = response(market(0), market(2))
        with self.assertRaisesRegex(ModelError, 'Missing 670'):
            estimate(raw, END, RECEIVED)
        result = estimate(raw, END, RECEIVED, allow_gaps=True)
        self.assertEqual(result['missing_closes'][0], market(1)['close_time'])
        self.assertAlmostEqual(float(result['sigma']), .01 / sqrt(result['variance_seconds']))
        with self.assertRaises(ModelError):
            estimate(response(), END, RECEIVED, allow_gaps=True)

    def test_numeric_target_requires_both_matches(self):
        row = market(1)
        row['rules_primary'] = row['rules_primary'].replace(AVERAGE + 'open', '101.00')
        result = estimate(response(row, market(0)), END, RECEIVED, allow_gaps=True)
        self.assertEqual(result['numeric_target_closes'], [row['close_time']])
        with self.assertRaisesRegex(ModelError, 'corroborate'):
            estimate(response(row), END, RECEIVED, allow_gaps=True)
        row['floor_strike'] = 102
        with self.assertRaisesRegex(ModelError, 'Numeric rule'):
            estimate(response(row, market(0)), END, RECEIVED, allow_gaps=True)

    def test_gap_option_never_relaxes_validation(self):
        bad = [response(market(0), cursor='more'), response(market(0), market(0)),
               response(market(-1)), response(market(0), dict(market(1), floor_strike=102)),
               response(dict(market(0), expiration_value='100'))]
        for key, value in [('status', 'open'), ('result', 'no'), ('ticker', 'OTHER-X'),
                           ('settlement_value_dollars', '0'), ('strike_type', 'less'),
                           ('rules_primary', 'other index'), ('expiration_value', 'NaN'),
                           ('floor_strike', 0), ('open_time', market(1)['open_time']),
                           ('settlement_ts', BASE.isoformat())]:
            bad.append(response({**market(0), key: value}))
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ModelError):
                estimate(raw, END, RECEIVED, allow_gaps=True)


class CalibrationWorkflow(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / 'week'
        self.template = self.root / 'template.json'
        self.output = self.root / 'reference.json'
        self.raw = response(*(market(i) for i in range(COUNT)))

    def download(self, raw=None, available=RECEIVED + timedelta(seconds=1)):
        opener = Mock(return_value=BytesIO(self.raw if raw is None else raw))
        now = Mock(side_effect=[END, RECEIVED, available, available])
        report = fetch(self.directory, END.date(), opener=opener, now=now)
        opener.assert_called_once()
        self.assertTrue(opener.call_args.args[0].startswith('https://external-api.kalshi.com/trade-api/v2/markets?'))
        return report

    def test_replay_and_later_averaged_forecasts(self):
        report = self.download()
        self.assertEqual(report['sigma_as_of'], (RECEIVED + timedelta(seconds=1)).isoformat())
        self.assertEqual(report, verify(self.directory))
        data = template()
        self.template.write_text(json.dumps(data))
        bound = prepare(self.directory, self.template, self.output)
        book = snapshot(1)
        book['ticker'] = book['market']['ticker'] = data['ticker']
        book['market']['close_time'] = stamp(900)
        events = events_for([(book, [])])
        events[0]['ticker'] = events[-1]['summary']['ticker'] = data['ticker']
        capture = self.root / 'capture.jsonl'
        capture.write_text(''.join(json.dumps(e) + '\n' for e in events))
        forecasts = build_forecasts(self.output, capture)
        for key in ('sigma', 'sigma_as_of', 'reference_sha256'):
            self.assertEqual(forecasts['provenance'][key], bound[key])
        self.assertGreater(float(forecasts['forecasts'][0]['model']['probability_yes']), .5)
        with self.assertRaises(FileExistsError):
            prepare(self.directory, self.template, self.output)

    def test_missing_data_failure_retains_raw_and_refuses_overwrite(self):
        raw = response(market(0))
        with self.assertRaisesRegex(ModelError, 'Missing'):
            self.download(raw)
        self.assertEqual((self.directory / 'markets.json').read_bytes(), raw)
        self.assertIn('Missing', (self.directory / 'failure.json').read_text())
        self.assertFalse((self.directory / 'estimate.json').exists())
        with self.assertRaises(FileExistsError):
            self.download()

    def test_reject_future_and_backwards_clocks(self):
        with self.assertRaisesRegex(ModelError, 'future'):
            fetch(self.directory, END.date(), now=lambda: END - STEP, opener=Mock(side_effect=AssertionError))
        with self.assertRaisesRegex(ModelError, 'backwards'):
            self.download(available=END)

    def test_tampered_response_or_estimate_never_used(self):
        report = self.download()
        markets = self.directory / 'markets.json'
        markets.write_bytes(self.raw + b' ')
        with self.assertRaisesRegex(ModelError, 'does not match'):
            verify(self.directory)
        markets.write_bytes(self.raw)
        for change in (dict(sigma='0.1'), dict(sigma_as_of=END.isoformat())):
            (self.directory / 'estimate.json').write_text(json.dumps({**report, **change}))
            with self.assertRaises(ModelError):
                verify(self.directory)

    def test_reject_mismatched_series_source_schedule_and_existing_assumption(self):
        self.download()
        for change in (dict(ticker='KXETH15M-X'), dict(source='proxy'), dict(start_times=[stamp(0)]),
                       dict(sigma='0.1'), dict(sigma_as_of=stamp(1))):
            self.template.write_text(json.dumps({**template(), **change}))
            with self.subTest(change=change), self.assertRaises(ModelError):
                prepare(self.directory, self.template, self.output)
            self.assertFalse(self.output.exists())

    def test_estimate_must_precede_first_opening_sample(self):
        self.download(available=BASE - timedelta(seconds=59))
        self.template.write_text(json.dumps(template()))
        with self.assertRaisesRegex(ModelError, 'before the first'):
            prepare(self.directory, self.template, self.output)
        self.assertFalse(self.output.exists())
