"""Synthetic paired settlements. No exchange requests or real observations."""

from contextlib import redirect_stdout
from datetime import timedelta
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'studies' / 'lbtrading'))
import window_basis as basis
from kalshiquant.models import ModelError
from test_window_volatility import END, RECEIVED, market, response
import window_volatility as volatility


def gamma(start, i=0):
    slug = basis._slug(start)
    close = start + basis.STEP
    event = {'slug': slug, 'startTime': start.isoformat(), 'endDate': close.isoformat(),
             'resolutionSource': basis.SOURCE, 'description': 'synthetic rule',
             'eventMetadata': {'priceToBeat': 100, 'finalPrice': 99}}
    return {'slug': slug, 'conditionId': f'0x{i:064x}', 'events': [event],
            'closed': True, 'acceptingOrders': False, 'negRisk': False, 'resolutionStatus': 'resolved',
            'description': event['description'], 'eventStartTime': start.isoformat(),
            'endDate': close.isoformat(), 'resolutionSource': basis.SOURCE,
            'cryptoMarketConfig': {'asset': 'btc', 'duration': '15m', 'twapEnabled': True, 'twapLookbackSeconds': 60},
            'outcomes': '["Down","Up"]', 'outcomePrices': '["1","0"]'}


class SettlementComparison(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.week, self.folder = Path(temp.name)/'week', Path(temp.name)/'gamma'
        self.first = END - volatility.WEEK
        for attr, text in [('RULE_HASH', b'synthetic rule'), ('EARLIER_RULE', b'old rule')]:
            mock = patch.object(basis, attr, hashlib.sha256(text).hexdigest())
            mock.start()
            self.addCleanup(mock.stop)

    def collect(self, rows, fail_first=False):
        history = response(market(0), market(1))
        clock = iter([END, RECEIVED, RECEIVED + timedelta(seconds=1)])
        volatility.fetch(self.week, END.date(), allow_gaps=True, now=lambda: next(clock),
                         opener=lambda *_a, **_kw: BytesIO(history))
        urls = []

        def opener(url, timeout):
            self.assertEqual(timeout, 40)
            urls.append(url)
            if len(urls) == 1 and fail_first:
                raise TimeoutError('read timed out')
            return BytesIO(json.dumps(rows if len(urls) == 1 else []).encode())

        with redirect_stdout(StringIO()):
            status = basis.fetch(self.week, self.folder, opener=opener, pause=lambda _: None)
        self.assertEqual(status, int(fail_first))
        slugs = [slug for url in urls for slug in parse_qs(urlparse(url).query)['slug']]
        self.assertEqual(len(slugs), 672)
        self.assertEqual(len(set(slugs)), 672)
        self.assertEqual(len(urls), 14)
        return basis.compare(self.week, self.folder)

    def test_reversed_labels_ties_direction_and_deterministic_replay(self):
        second = gamma(self.first + basis.STEP, 1)
        second['events'][0]['eventMetadata']['finalPrice'] = 100
        second['outcomePrices'] = '["0","1"]'
        report = self.collect([second, gamma(self.first)])
        summary = report['summary']
        self.assertEqual(summary['kalshi_up_poly_down'], 1)
        self.assertEqual(summary['kalshi_down_poly_up'], 1)
        self.assertEqual(summary['kalshi_disagreement_bounds'], [1, 1])
        self.assertEqual(summary['missing_kalshi'], 670)
        self.assertEqual(report['by_abs_kalshi_move_bp']['over_10']['pairs'], 2)
        self.assertEqual(report, basis.compare(self.week, self.folder))
        with self.assertRaises(FileExistsError):
            basis.fetch(self.week, self.folder)

    def test_earlier_wording_never_enters_primary(self):
        row = gamma(self.first)
        row['description'] = row['events'][0]['description'] = 'old rule'
        row['version'] = 'v1'
        row['umaResolutionStatus'] = row.pop('resolutionStatus')
        result = self.collect([row])
        self.assertEqual(result['earlier_rule_diagnostic']['summary']['disagreements'], 1)
        self.assertEqual(result['summary']['pairs'], 0)
        self.assertIsNone(result['summary']['disagreement_rate'])
        self.assertEqual(result['summary']['kalshi_disagreement_bounds'], [0, 1])

    def test_bad_rule_dates_config_or_payout_cannot_pass(self):
        for field, value in [('resolutionStatus', 'open'), ('umaResolutionStatus', 'disputed'),
                             ('outcomePrices', '["0","1"]'), ('outcomePrices', '["0.01","0.99"]'),
                             ('description', 'other rule'), ('eventStartTime', END.isoformat()),
                             ('resolutionSource', 'proxy'), ('negRisk', True), ('conditionId', 'x'),
                             ('events', []), ('cryptoMarketConfig', {'asset':'eth'})]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                basis._poly_market({**gamma(self.first), field: value}, self.first)

    def test_ambiguous_condition_rejected_on_both_windows(self):
        result = self.collect([gamma(self.first), gamma(self.first + basis.STEP)])
        self.assertEqual(result['summary']['poly_issues']['duplicate condition ID'], 2)
        self.assertEqual(result['summary']['pairs'], 0)

    def test_response_mutation_stops_replay(self):
        self.collect([gamma(self.first)])
        path = self.folder/'00.json'
        path.write_bytes(path.read_bytes() + b' ')
        with self.assertRaisesRegex(ModelError, 'Changed'):
            basis.compare(self.week, self.folder)

    def test_failed_reads_are_preserved_with_unknown_rates(self):
        result = self.collect([], fail_first=True)
        self.assertEqual(result['summary']['poly_issues']['read timed out'], 48)
        self.assertEqual(len(result['windows']), 672)
        self.assertIsNone(result['summary']['disagreement_rate'])
