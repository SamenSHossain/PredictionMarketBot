"""Synthetic simultaneous risk, asynchronous frames, queues and settlement accounting."""

from decimal import Decimal as D
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'studies' / 'lbtrading'))
from event_capture import record, write_json
from event_replay import MODES, STRESSES, compare, load_pair, simulate
from event_score import score
from market_match import REFERENCE_PATH
from kalshiquant.capture import PRODUCTION_URL, normalize_trade
from kalshiquant.models import ModelError, timestamp
from test_capture_backtest import events_for, snapshot, stamp, trade
from test_lbtrading_match import DAY, kalshi_event


def game():
    event = kalshi_event('NBA', DAY, 'Nuggets', 'Warriors')
    for market in event['markets']:
        market.update(status='active', price_level_structure='linear_cent', notional_value_dollars='1')
    return event


def book(index, at, depth='2'):
    result = snapshot(at, bid='0.49', ask='0.51', depth=depth)
    result['market'].update(game()['markets'][index])
    result['ticker'] = result['market']['ticker']
    return result


TICKERS = [m['ticker'] for m in game()['markets']]
RATES = dict.fromkeys(TICKERS, D('0.0175'))


def raw_trade(index, at, *, side='yes', quantity='10', uid='fill'):
    row = trade(uid, at, price='.51' if side == 'yes' else '.49', direction=side, quantity=quantity)
    row['ticker'] = TICKERS[index]
    return row


def frame(at, *prints):
    trades = [(timestamp(t['created_time']), t['trade_id'], normalize_trade(t, t['ticker'])) for t in prints]
    return {'at': timestamp(stamp(at)), 'cutoff': timestamp(stamp(at-.4)), 'late': 0,
            'trades': sorted(trades), 'books': [book(0, at-.3), book(1, at-.1)]}


class GameAlgorithmTests(TestCase):
    def test_reduce_only_reserves_one_fractional_exit_across_both_routes(self):
        rounds = [frame(1), frame(4, raw_trade(0, 2, side='no'), raw_trade(1, 2.1, uid='also')),
                  frame(7, raw_trade(0, 5, quantity='2.6', uid='partial'),
                        raw_trade(1, 5.2, side='no', uid='whole')),
                  frame(10, raw_trade(0, 8, uid='finish'), raw_trade(1, 8.25, side='no', uid='avoid')),
                  frame(13)]
        for mode in ('reduce_shared', 'reduce_join'):
            result = simulate(rounds, RATES, mode, 'base')
            decisions = result['decisions']
            self.assertEqual([d['reduce_only'] for d in decisions], [False, True, True, False])
            self.assertEqual(len(decisions[1]['orders']), 2)
            self.assertEqual(len(decisions[2]['orders']), 1)
            self.assertEqual(D(decisions[2]['orders'][0]['remaining']), D('.4'))
            self.assertEqual(D(result['end_exposure']), 0)
            self.assertEqual(D(result['contracts']), 4)
            self.assertEqual(D(result['peak_exposure']), 2)
            self.assertEqual(D(result['absolute_contract_seconds']), D('7.3'))

    def test_join_reduction_differs_only_after_trigger(self):
        rounds = [frame(1), frame(4, raw_trade(0, 2, side='no'), raw_trade(1, 2.1, uid='also')),
                  frame(7, raw_trade(0, 5, uid='exit'))]
        for b in rounds[1]['books']:
            b['orderbook_response']['orderbook_fp'].update(yes_dollars=[['.48', '2']], no_dollars=[['.48', '2']])
        keep = simulate(rounds, RATES, 'reduce_shared', 'base')
        join = simulate(rounds, RATES, 'reduce_join', 'base')
        self.assertEqual(keep['decisions'][0], join['decisions'][0])
        self.assertNotEqual(keep['decisions'][1]['orders'], join['decisions'][1]['orders'])

    def test_after_fee_markout_uses_first_fresh_pair_and_stops_at_gap(self):
        rounds = [frame(1), frame(4, raw_trade(1, 2)), frame(9), frame(12), frame(14)]
        result = simulate(rounds, RATES, 'join', 'base')
        fill = result['fills'][0]
        self.assertEqual(fill['markout_at'], stamp(14))
        self.assertEqual(D(fill['markout_per_contract']), D('.0056'))
        rounds[2].update(books=None, cutoff=None)
        fill = simulate(rounds, RATES, 'join', 'base')['fills'][0]
        self.assertIsNone(fill['markout_per_contract'])
        self.assertEqual(fill['markout_status'], 'gap')

    def test_same_exposure_pays_on_first_team_in_both_books(self):
        second = frame(4, raw_trade(0, 1.5, side='no'), raw_trade(1, 2, uid='second'))
        result = simulate([frame(1), second], RATES, 'join', 'base')
        self.assertEqual(result['fill_count'], 2)
        self.assertEqual(D(result['end_exposure']), 2)
        self.assertEqual(D(result['fees']), D('.0088'))
        self.assertEqual(D(result['winner_pnl'][TICKERS[0]]), D('1.0112'))
        self.assertEqual(D(result['winner_pnl'][TICKERS[1]]), D('-.9888'))
        self.assertEqual(D(result['midpoint_pnl']), D('.0112'))

    def test_both_yes_offers_lock_normal_winner_value(self):
        second = frame(4, raw_trade(0, 1.5), raw_trade(1, 2, uid='second'))
        second['books'][0]['orderbook_response']['orderbook_fp']['yes_dollars'] = []
        result = simulate([frame(1), second], RATES, 'join', 'base')
        self.assertEqual(result['fill_count'], 2)
        self.assertEqual(D(result['end_exposure']), 0)
        self.assertEqual(D(result['midpoint_pnl']), D('.0112'))
        self.assertEqual(len(set(result['winner_pnl'].values())), 1)

    def test_joint_cap_counts_all_simultaneous_orders(self):
        rounds = [frame(1)]
        for n in range(5):
            at = n * 3 + 2
            rounds.append(frame(at+2, raw_trade(0, at, side='no', uid=str(n)),
                                raw_trade(1, at, uid='other'+str(n))))
        report = simulate(rounds, RATES, 'join', 'base')
        self.assertEqual(D(report['peak_exposure']), 4)
        self.assertEqual(report['fill_count'], 4)
        self.assertGreater(report['counts']['exposure_limit'], 0)

    def test_common_timing_exclusions_and_fractional_queue(self):
        following = frame(4, raw_trade(1, .99, uid='early'), raw_trade(0, 1.24, uid='latent'),
                          raw_trade(0, 1.25, quantity='2', uid='queue'),
                          raw_trade(0, 1.5, quantity='.50'), raw_trade(0, 3, uid='expiry'),
                          raw_trade(1, 3.7, uid='outside'))
        result = simulate([frame(1), following], RATES, 'join', 'base')
        self.assertEqual(result['filters'], dict(outside_common_window=2, latency=1, queue_only=1,
                                                 filled=1, expired=1))
        self.assertEqual(D(result['contracts']), D('.50'))
        self.assertEqual(D(result['fees']), D('.0022'))
        self.assertEqual(simulate([frame(1), following], RATES, 'join', 'slow')['fill_count'], 0)

    def test_gap_or_stale_pair_never_creates_a_fill(self):
        for issue in ('error', 'late', 'long', 'stale'):
            first, second = frame(1), frame(4, raw_trade(0, 1.5))
            if issue == 'error':
                second.update(books=None, cutoff=None)
            elif issue == 'late':
                second['late'] = 1
            elif issue == 'long':
                second['at'] = timestamp(stamp(15))
            else:
                first['cutoff'] = timestamp(stamp(-2))
            with self.subTest(issue=issue):
                self.assertEqual(simulate([first, second], RATES, 'join', 'base')['fill_count'], 0)

    def test_offers_and_shorter_queue_never_redirect_a_print(self):
        first = frame(1)
        first['books'][1] = book(1, .9, '1')
        second = frame(4, raw_trade(0, 2, side='no'))
        for mode, expected in [('shared', 1), ('offers', 0), ('short_queue', 0)]:
            result = simulate([first, second], dict.fromkeys(TICKERS, D(0)), mode, 'base')
            self.assertEqual(result['fill_count'], expected)
            if mode == 'short_queue':
                self.assertEqual([o['ticker'] for o in result['decisions'][0]['orders']], [TICKERS[1]] * 2)

    def test_fee_floor_and_no_lookahead(self):
        rounds = [frame(1), frame(4, raw_trade(0, 2))]
        result = simulate(rounds, RATES, 'shared', 'base')
        self.assertEqual([D(o['price']) for o in result['decisions'][0]['orders']], [D('.49')] * 4)
        stressed = simulate(rounds, RATES, 'shared', 'higher_fee')
        self.assertEqual([D(o['price']) for o in stressed['decisions'][0]['orders']], [D('.48')] * 4)
        self.assertEqual(stressed['fill_count'], 0)
        rounds[-1]['books'][0]['orderbook_response']['orderbook_fp']['yes_dollars'] = []
        changed = simulate(rounds, RATES, 'shared', 'base')
        self.assertEqual(result['decisions'], changed['decisions'])
        self.assertEqual(result['fills'], changed['fills'])
        self.assertEqual(result['fill_count'], 1)
        self.assertIsNone(changed['midpoint_pnl'])


class PairedCaptureTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / 'game'
        self.event = game()
        self.client = Mock(base_url=PRODUCTION_URL)
        self.client._get.return_value = {'event': self.event}
        self.client.fee_metadata.side_effect = lambda t: {
            'ticker': t, 'market': next(m for m in self.event['markets'] if m['ticker'] == t),
            'observed_at': stamp(-5), 'source_url': PRODUCTION_URL, 'event_response': {'event': self.event},
            'series_response': {'series': {'ticker': self.event['series_ticker'], 'fee_type': 'quadratic',
                                           'fee_multiplier': 1}}}

    def fixture(self, quantity='10'):
        (self.directory/'production').mkdir(parents=True)
        write_json(self.directory/'plan.json', {'event': self.event['event_ticker'], 'schema_version': 1,
                   'samples': 2, 'interval': 2, 'started_at': stamp(-10),
                   'reference_sha256': hashlib.sha256(REFERENCE_PATH.read_bytes()).hexdigest()})
        write_json(self.directory/'event.json', {'event': self.event})
        write_json(self.directory/'fees.json', {'schema_version': 1,
                   'records': [self.client.fee_metadata(t) for t in TICKERS]})
        write_json(self.directory/'collection.json', {'collection_id': 'group', 'complete': True})
        for i, ticker in enumerate(TICKERS):
            events = events_for([(book(i, .7 + .2*i), []),
                                 (book(i, 3.7 + .2*i), [raw_trade(i, 2, uid=str(i), quantity=quantity)])])
            events[0].update(ticker=ticker, collection_id='group', market_count=2, sampling_mode='round_robin')
            events[-1]['summary']['ticker'] = ticker
            events[2]['recorded_at'] = stamp(4)
            events[-1]['recorded_at'] = stamp(5)
            path = self.directory/'production'/f'capture-{i}.jsonl'
            path.write_text(''.join(json.dumps(event)+'\n' for event in events))

    def test_pair_to_all_reports(self):
        self.fixture()
        out = self.root/'results'
        result = compare(self.directory, out)
        self.assertEqual(len(result['cases']), len(STRESSES)*len(MODES))
        self.assertEqual(result['prints_after_initial_round'], 2)
        self.assertEqual(result['cases'][0]['fill_count'], 2)
        self.assertEqual(result, json.loads((out/'summary.json').read_bytes()))
        replay = self.root / 'replay'
        run = subprocess.run([sys.executable, str(out / 'source/studies/lbtrading/event_replay.py'),
                              str(self.directory), '--output', str(replay)], cwd=self.root,
                             env={**os.environ, 'PYTHONPATH': str(out / 'source')}, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(result, json.loads((replay/'summary.json').read_bytes()))
        with self.assertRaises(FileExistsError):
            compare(self.directory, out)

    def settlement(self, close=30):
        event = game()
        for i, market in enumerate(event['markets']):
            market.update(status='finalized', result='no' if i else 'yes', close_time=stamp(close),
                          settlement_ts=stamp(60), settlement_value_dollars=str(1-i))
        return {'event': event}

    def test_settlement_scores_frozen_ledgers_including_no_fills(self):
        self.fixture(quantity='3')
        report = self.root/'report'
        compare(self.directory, report)
        outcome = self.root/'result.json'
        write_json(outcome, self.settlement())
        result = score(report, outcome, self.root/'score.json')
        self.assertEqual(result['winner'], TICKERS[0])
        self.assertEqual(len(result['cases']), len(MODES)*len(STRESSES))
        self.assertEqual(D(result['cases'][0]['settled_pnl']), D('.02'))
        self.assertEqual(D(result['cases'][0]['break_even_credit_cents_per_contract']), 0)
        self.assertTrue(any(row['break_even_credit_cents_per_contract'] is None for row in result['cases']))
        path = report/'base-join.json'
        ledger = json.loads(path.read_bytes())
        ledger['fills'][0]['cash'] = '100'
        path.write_text(json.dumps(ledger))
        with self.assertRaisesRegex(ModelError, 'reconciliation'):
            score(report, outcome, self.root/'changed.json')

    def test_settlement_rejects_nonfinal_inconsistent_or_postclose(self):
        self.fixture()
        report = self.root/'report'
        compare(self.directory, report)
        for i, changes in enumerate([{'status': 'active'}, {'settlement_value_dollars': '0.5'},
                                     {'result': 'no', 'settlement_value_dollars': '0'}, {'close_time': stamp(2)}]):
            event = self.settlement()
            event['event']['markets'][0].update(changes)
            path = self.root/f'outcome{i}.json'
            write_json(path, event)
            with self.subTest(changes=changes), self.assertRaises(ModelError):
                score(report, path, self.root/'score.json')

    def test_reject_cross_collection_foreign_game_and_changed_rules(self):
        self.fixture()
        path = self.directory/'production/capture-0.jsonl'
        raw = path.read_text()
        for old, new in [('group', 'different'), ('originally scheduled', 'changed'),
                         (self.event['event_ticker'], 'FOREIGN')]:
            path.write_text(raw.replace(old, new))
            with self.subTest(new=new), self.assertRaises(ValueError):
                load_pair(self.directory)

    def test_stopped_capture_requires_explicit_partial_report(self):
        self.fixture()
        path = self.directory/'collection.json'
        path.write_text(json.dumps({'collection_id': 'group', 'complete': False}))
        for path in (self.directory/'production').glob('capture-*.jsonl'):
            events = [json.loads(line) for line in path.read_text().splitlines()]
            events[0]['samples_requested'] = 3
            events[-1]['summary'].update(complete=False, reason='interrupted')
            path.write_text(''.join(json.dumps(e)+'\n' for e in events))
        plan = self.directory/'plan.json'
        plan.write_text(json.dumps({**json.loads(plan.read_bytes()), 'samples': 3}))
        with self.assertRaisesRegex(ModelError, 'Incomplete'):
            load_pair(self.directory)
        result = compare(self.directory, self.root/'partial', allow_partial=True)
        self.assertFalse(result['complete'])
        self.assertEqual(result['capture_quality'][TICKERS[0]]['missing'], 1)

    def test_missing_or_future_fees_rejected(self):
        self.fixture()
        path = self.directory/'fees.json'
        data = json.loads(path.read_bytes())
        data['records'][0]['observed_at'] = stamp(.1)
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'after'):
            load_pair(self.directory)
        data['records'].pop(0)
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ModelError, 'Fee history'):
            load_pair(self.directory)

    def test_invalid_event_never_starts_collection(self):
        self.event['mutually_exclusive'] = False
        with self.assertRaises(ModelError):
            record(self.event['event_ticker'], self.directory, 2, client=self.client)
        self.client.snapshot.assert_not_called()
        self.assertTrue((self.directory/'failure.json').is_file())

    def test_client_only_reads_validated_game(self):
        self.client.snapshot.side_effect = lambda t: book(TICKERS.index(t), 1)
        self.client.trades.return_value = []
        result = record(self.event['event_ticker'], self.directory, 2, client=self.client, wait=lambda _: None)
        self.assertEqual(set(t['ticker'] for t in result['captures']), set(TICKERS))
        self.assertEqual(self.client.snapshot.call_count, 4)
