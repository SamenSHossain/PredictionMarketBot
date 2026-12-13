"""Replay one round-robin pair of complementary game books with joint inventory limits."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path

from event_capture import game_markets, write_json
from market_match import REFERENCE_PATH
from kalshiquant.capture import PRODUCTION_URL, normalize_trade, read_capture
from kalshiquant.experiments import _source_files, _source_fingerprint
from kalshiquant.fees import load_fee_records, select_fee_record
from kalshiquant.fill_queue import FillQueue
from kalshiquant.maker_backtest import SimulationPolicy, fill_fee
from kalshiquant.market_data import normalize_orderbook
from kalshiquant.market_maker import QuotePolicy, QuoteState, plan_quotes, wire
from kalshiquant.models import ModelError, timestamp
from kalshiquant.research_quotes import research_quotes

ZERO = D(0)
ONE = D(1)
CAP = D(4)
MAX_AGE = timedelta(seconds=2)
REDUCING_MODES = ('reduce_shared', 'reduce_join')
MODES = ('join', 'independent', 'shared', 'offers', 'short_queue', *REDUCING_MODES)
# Queue model, latency in seconds, queue multiple and extra quadratic maker rate.
STRESSES = {
    'base': ('strict', '0.25', '1', '0'),
    'price_levels': ('price_levels', '0.25', '1', '0'),
    'slow': ('strict', '1', '2', '0'),
    'higher_fee': ('strict', '0.25', '1', '0.0175'),
}


def _metadata(directory, name, hashes):
    raw = (directory / name).read_bytes()
    hashes[name] = hashlib.sha256(raw).hexdigest()
    return json.loads(raw)


def _capture(path, markets, plan, collection, hashes, seen):
    digest = hashlib.sha256()
    frames = []
    for event in read_capture(path, digest=digest):
        kind = event['type']
        if kind == 'capture_start':
            ticker = event['ticker']
            if (ticker not in markets or event['source_url'] != PRODUCTION_URL
                    or event.get('market_count') != 2 or event.get('sampling_mode') != 'round_robin'
                    or event.get('collection_id') != collection or event['samples_requested'] != plan['samples']
                    or event['interval_seconds'] != plan['interval']):
                raise ModelError('Wrong game, sampling plan or collection')
            started = previous = timestamp(event['trade_window_start'])
            if started < timestamp(plan['started_at']):
                raise ModelError('Capture predates the game selection')
        elif kind == 'capture_end':
            complete = event['summary']['complete']
        else:
            recorded = timestamp(event['recorded_at'])
            if recorded <= previous:
                raise ModelError('Non-increasing receipt time')
            previous = recorded
            if kind == 'frame_error':
                frames.append({'at': recorded, 'error': True, 'trades': []})
                continue
            book = event['snapshot']
            market = book['market']
            for key in ('event_ticker', 'market_type', 'custom_strike', 'yes_sub_title', 'rules_primary',
                        'rules_secondary', 'price_level_structure'):
                if market[key] != markets[ticker][key]:
                    raise ModelError(f'Game metadata changed: {key}')
            left, cutoff = timestamp(event['trade_window_start']), timestamp(event['trade_window_end'])
            late = event['late_trades_excluded']
            if timestamp(book['observed_at']) > recorded or type(late) is not int or late < 0:
                raise ModelError('Invalid receipt time or exclusion count')
            trades = []
            for raw in event['trades']:
                trade = normalize_trade(raw, ticker)
                at = timestamp(trade['executed_at'])
                if not left < at <= cutoff or trade['trade_id'] in seen or trade['is_block_trade']:
                    raise ModelError('Out-of-window, duplicate or block trade')
                seen.add(trade['trade_id'])
                trades.append((at, trade['trade_id'], trade))
            frames.append({'at': recorded, 'cutoff': cutoff, 'book': book, 'late': late, 'trades': trades})
    hashes[path.name] = digest.hexdigest()
    return ticker, (started, frames, complete)


def load_pair(directory, *, allow_partial=False):
    hashes = {}
    plan = _metadata(directory, 'plan.json', hashes)
    event = _metadata(directory, 'event.json', hashes)['event']
    collection = _metadata(directory, 'collection.json', hashes)
    if (plan['schema_version'] != 1 or plan['event'] != event['event_ticker'] or plan['interval'] != 2
            or type(plan['samples']) is not int or not 2 <= plan['samples'] <= 1000
            or plan['reference_sha256'] != hashlib.sha256(REFERENCE_PATH.read_bytes()).hexdigest()
            or not collection['collection_id'] or type(collection['complete']) is not bool):
        raise ModelError('Invalid plan, changed reference or missing collection identity')
    if not collection['complete'] and not allow_partial:
        raise ModelError('Incomplete collection, use --allow-partial for an exploratory replay')
    markets = game_markets(event)
    files = sorted((directory / 'production').glob('capture-*.jsonl'))
    if len(files) != 2:
        raise ModelError('Expected exactly two capture files')
    seen = set()
    captures = dict(_capture(path, markets, plan, collection['collection_id'], hashes, seen) for path in files)
    if set(captures) != set(markets) or all(c[2] for c in captures.values()) != collection['complete']:
        raise ModelError('Capture tickers do not cover the game')
    records, hashes['fees.json'] = load_fee_records(directory / 'fees.json')
    raw_fees = (directory / 'fees.json').read_bytes()
    if (hashlib.sha256(raw_fees).hexdigest() != hashes['fees.json'] or set(records) != set(markets)
            or any(row['market']['event_ticker'] != plan['event']
                   or row['event_response']['event']['series_ticker'] != event['series_ticker']
                   for row in json.loads(raw_fees)['records'])):
        raise ModelError('Fee history does not match the selected game')
    rates = {}
    quality = {}
    for ticker, (started, frames, complete) in captures.items():
        if len(frames) < 2:
            raise ModelError('At least two common rounds are required')
        quality[ticker] = {'complete': complete, 'attempted': len(frames),
                           'failed': sum(bool(f.get('error')) for f in frames),
                           'missing': plan['samples'] - len(frames)}
        record = select_fee_record(records, ticker, started, frames[-1]['at'], 3600)
        rates[ticker] = record.rate * record.multiplier
    rounds = []
    for pair in zip(*(captures[t][1] for t in markets)):
        now = max(f['at'] for f in pair)
        trades = sorted(trade for frame in pair for trade in frame['trades'])
        failed = any(f.get('error') for f in pair)
        cutoff = None if failed else min(f['cutoff'] for f in pair)
        if rounds and not failed and cutoff <= rounds[-1]['at']:
            raise ModelError('Overlapping collection rounds')
        rounds.append({'at': now, 'cutoff': cutoff, 'trades': trades,
                       'late': sum(f.get('late', 0) for f in pair),
                       'books': None if failed else [frame['book'] for frame in pair]})
    return plan, hashes, rates, rounds, quality


def _reference(frame):
    if frame['books'] is None:
        return None, 'frame_error'
    if frame['at'] - frame['cutoff'] > MAX_AGE:
        return None, 'stale_pair'
    mids = []
    for book in frame['books']:
        market = book['market']
        if (market['status'] != 'active' or D(market['notional_value_dollars']) != 1
                or timestamp(market['close_time']) - frame['at'] < timedelta(seconds=60)):
            return None, 'market_unavailable'
        prices = normalize_orderbook(book['orderbook_response'])
        if prices['yes_bid'] is None or prices['yes_ask'] is None:
            return None, 'missing_side'
        bid, ask = D(prices['yes_bid']), D(prices['yes_ask'])
        if not 0 < ask - bid <= D('.30'):
            return None, 'invalid_spread'
        mids.append((bid + ask) / 2)
    return (mids[0] + 1 - mids[1]) / 2, 'valid'


def _direction(index, side):
    # Positive exposure pays if the alphabetically first ticker wins.
    return 1 if (index == 0) == (side == 'yes') else -1


def orders(mode, frame, fair, net, gross, cash, policies, sim, counters, reducing=False):
    """Joint preflight. Never rely on a second order filling to offset the first."""
    inventory = net[0] - net[1]
    candidates = []
    for index, book in enumerate(frame['books']):
        ticker = book['ticker']
        policy = policies[ticker]
        if mode == 'join' or (reducing and mode == 'reduce_join'):
            plan, _ = research_quotes(book, ZERO, policy, QuoteState(), 'join')
        else:
            local = net[index] if mode == 'independent' else (net[index] - net[1-index]) / 2
            plan, _ = plan_quotes(book, local, policy, probability_yes=fair if index == 0 else 1-fair,
                                  source='paired_midpoint')
        for leg in plan['legs']:
            side, price = leg['side'], D(leg['price'])
            if mode == 'offers' and side != 'no':
                continue
            direction = _direction(index, side)
            if reducing and direction * inventory >= 0:
                continue
            levels = book['orderbook_response']['orderbook_fp'][side + '_dollars']
            queue = FillQueue.from_book(levels, price, sim.queue_multiplier, sim.queue_model)
            ahead = sum(queue.levels.values(), ZERO)
            candidates.append({'index': index, 'ticker': ticker, 'side': side, 'price': price,
                               'direction': direction, 'queue': queue, 'ahead': ahead, 'remaining': ONE})
    chosen, reserved = {}, Counter()
    gross_room = sim.max_gross_contracts - gross
    # Highest passive bid for the same economic payout, then least queue and stable ticker order.
    for item in sorted(candidates, key=lambda o: (-o['price'], o['ahead'], o['ticker'])):
        sign = item['direction']
        if mode == 'short_queue' and reserved[sign]:
            continue
        size = min(ONE, abs(inventory) - reserved[sign]) if reducing else ONE
        if size <= 0:
            continue
        if sign * inventory + reserved[sign] + size > CAP:
            counters['exposure_limit'] += 1
            continue
        p = item['price']
        # A one-contract order can fill in at most 100 hundredths. Reserve per-fill rounding.
        cost = size * (p + policies[item['ticker']].maker_fee_rate * p * (1-p)
                       + 100 * (sim.fee_rounding + D('.000001')))
        if size > gross_room or cost > cash:
            counters['funding_or_gross_limit'] += 1
            continue
        item['remaining'] = size
        reserved[sign] += size
        gross_room -= size
        cash -= cost
        chosen[item['ticker'], item['side']] = item
    return chosen


def _markouts(rounds, fills, first_ticker):
    """Use a fresh pair requested 10+ seconds after the fill, received by 15s."""
    counts = Counter()
    for fill in fills:
        at = timestamp(fill['executed_at'])
        status = 'pending'
        fill['markout_per_contract'] = None
        for i in range(fill['round'], len(rounds)):
            frame = rounds[i]
            if (frame['books'] is None or frame['late']
                    or frame['at'] - rounds[i-1]['at'] > timedelta(seconds=10)):
                status = 'gap'
                break
            if frame['at'] > at + timedelta(seconds=15):
                status = 'missed'
                break
            if frame['cutoff'] < at + timedelta(seconds=10):
                continue
            fair, _ = _reference(frame)
            if fair is None:
                continue
            positive = (fill['ticker'] == first_ticker) == (fill['side'] == 'yes')
            mark = fair if positive else 1 - fair
            fill['markout_per_contract'] = mark - fill['price'] - fill['fee'] / fill['quantity']
            fill['markout_at'] = frame['at'].isoformat()
            status = 'measured'
            break
        counts[status] += 1
        fill['markout_status'] = status
    return dict(counts)


def simulate(rounds, rates, mode, stress):
    if mode not in MODES:
        raise ModelError('Unknown event policy')
    model, latency, multiple, extra = STRESSES[stress]
    sim = SimulationPolicy(queue_model=model, latency_seconds=D(latency), queue_multiplier=D(multiple),
                           quote_ttl_seconds=2, max_gross_contracts=D(80), max_observation_gap_seconds=10)
    policies = {ticker: QuotePolicy(alpha=ONE, min_edge=D('.0025'), min_half_spread=D('.005'),
                                    inventory_skew=D('.0025'), max_inventory=sim.max_gross_contracts,
                                    volatility_multiplier=ZERO, maker_fee_rate=rate + D(extra),
                                    fee_rounding=sim.fee_rounding) for ticker, rate in rates.items()}
    cash = sim.bankroll
    net = [ZERO, ZERO]
    gross = fees = peak = ZERO
    fills, decisions = [], []
    counters, filters = Counter(), Counter()
    reducing = False
    exposure_seconds = ZERO
    last_change = rounds[0]['at']
    final_mark = None
    for n, frame in enumerate(rounds):
        fair, status = _reference(frame)
        counters[status] += 1
        final_mark = fair
        if n == len(rounds) - 1:
            break
        following = rounds[n+1]
        now = frame['at']
        live = now + timedelta(seconds=float(sim.latency_seconds))
        expiry = now + timedelta(seconds=sim.quote_ttl_seconds)
        inventory = net[0] - net[1]
        if mode in REDUCING_MODES:
            reducing = inventory != 0 and (reducing or abs(inventory) >= CAP / 2)
            counters['reduce_only_rounds'] += int(reducing)
        active = {} if fair is None else orders(mode, frame, fair, net, gross, cash, policies, sim, counters, reducing)
        decisions.append({'at': now.isoformat(), 'status': status, 'fair_first': fair, 'inventory': net[0]-net[1],
                          'reduce_only': reducing,
                          'orders': [{k: v for k, v in o.items() if k in ('ticker', 'side', 'price', 'ahead', 'remaining')}
                                     for o in active.values()]})
        if (following['cutoff'] is None or following['at'] - now > timedelta(seconds=sim.max_observation_gap_seconds)
                or following['late'] or frame['books'] is None):
            counters['skipped_intervals'] += 1
            filters['data_gap'] += len(following['trades'])
            continue
        for at, trade_id, trade in following['trades']:
            if at <= now or at > following['cutoff']:
                filters['outside_common_window'] += 1
                continue
            if at < live or at >= expiry:
                filters['latency' if at < live else 'expired'] += 1
                continue
            ticker = trade['ticker']
            side = 'no' if trade['taker_outcome_side'] == 'yes' else 'yes'
            order = active.get((ticker, side))
            if order is None:
                filters['no_quote'] += 1
                continue
            px = D(trade['yes_price'])
            observed = px if side == 'yes' else 1 - px
            consumed, available = order['queue'].consume(observed, D(trade['quantity']))
            counters['queue_consumed'] += consumed
            quantity = min(available, order['remaining'])
            if quantity <= 0:
                filters['queue_only' if consumed else 'price_not_reached'] += 1
                continue
            fee = fill_fee(order['price'], quantity, policies[ticker], sim)
            fees += fee
            cash -= order['price'] * quantity + fee
            gross += quantity
            exposure_seconds += abs(net[0] - net[1]) * D(str((at - last_change).total_seconds()))
            last_change = at
            net[order['index']] += quantity if side == 'yes' else -quantity
            if reducing and (net[0]-net[1]) * inventory < 0:
                raise ModelError('Reducing orders reversed the event position')
            peak = max(peak, abs(net[0] - net[1]))
            if cash < 0 or peak > CAP or gross > sim.max_gross_contracts:
                raise ModelError('Joint order reservation failed')
            filters['filled'] += 1
            fills.append({'round': n + 1, 'trade_id': trade_id, 'executed_at': at.isoformat(),
                          'ticker': ticker, 'side': side, 'price': order['price'], 'quantity': quantity,
                          'ahead_at_placement': order['ahead'], 'fee': fee, 'net_first': net[0]-net[1],
                          'cash': cash})
            order['remaining'] -= quantity
            if not order['remaining']:
                del active[ticker, side]
    # Every YES or NO contract buys one of the two ordinary winner payouts.
    exposure = net[0] - net[1]
    exposure_seconds += abs(exposure) * D(str((rounds[-1]['at'] - last_change).total_seconds()))
    holdings = [(gross + exposure) / 2, (gross - exposure) / 2]
    pnl = [cash - sim.bankroll + paid for paid in holdings]
    midpoint = pnl[0] if exposure == 0 else None if final_mark is None else pnl[1] + final_mark * exposure
    markouts = _markouts(rounds, fills, min(rates))
    measured = [fill for fill in fills if fill['markout_status'] == 'measured']
    marked_qty = sum((fill['quantity'] for fill in measured), ZERO)
    marked_value = sum((fill['quantity'] * fill['markout_per_contract'] for fill in measured), ZERO)
    return wire({'mode': mode, 'stress': stress, 'simulation': asdict(sim),
                 'quotes': {ticker: asdict(policy) for ticker, policy in policies.items()},
                 'fill_count': len(fills), 'contracts': gross, 'fees': fees, 'cash': cash,
                 'peak_exposure': peak, 'end_exposure': exposure, 'net_by_book': net,
                 'absolute_contract_seconds': exposure_seconds,
                 'matched_pairs': min(holdings), 'marked_contracts': marked_qty,
                 'mean_markout_per_contract': marked_value / marked_qty if marked_qty else None,
                 'winner_pnl': dict(zip(sorted(rates), pnl)), 'worst_winner_pnl': min(pnl),
                 'midpoint_pnl': midpoint, 'markouts': markouts, 'filters': dict(filters), 'counts': dict(counters),
                 'decisions': decisions, 'fills': fills})


def _sources():
    files = {'kalshiquant/' + name: raw for name, raw in _source_files().items()}
    for name in ('event_capture.py', 'event_replay.py', 'market_match.py', 'match_reference.json'):
        path = Path(__file__).with_name(name)
        if path.is_symlink():
            raise ModelError('Study archive requires regular files')
        files['studies/lbtrading/' + name] = path.read_bytes()
    return files


def compare(directory, output, *, allow_partial=False):
    sources = _sources()
    fingerprint, manifest = _source_fingerprint(sources)
    plan, hashes, rates, rounds, quality = load_pair(directory, allow_partial=allow_partial)
    output.mkdir(parents=True, exist_ok=False)
    for name, raw in sources.items():
        path = output / 'source' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    write_json(output / 'source-manifest.json', manifest)
    rows = []
    for stress in STRESSES:
        for mode in MODES:
            result = simulate(rounds, rates, mode, stress)
            write_json(output / f'{stress}-{mode}.json', result)
            rows.append({k: v for k, v in result.items() if k not in ('simulation', 'quotes', 'decisions', 'fills')})
    prints = [trade for frame in rounds[1:] for _, _, trade in frame['trades']]
    valid_ages = [(f['at']-f['cutoff']).total_seconds() for f in rounds if f['cutoff'] is not None]
    if _source_fingerprint(_sources())[0] != fingerprint:
        raise ModelError('Implementation changed during replay')
    result = {'schema_version': 1, 'plan': plan, 'input_sha256': hashes, 'effective_maker_rates': wire(rates),
              'implementation_sha256': fingerprint, 'allow_partial': allow_partial,
              'inventory_cap': str(CAP), 'rounds': len(rounds),
              'capture_quality': quality, 'complete': all(q['complete'] for q in quality.values()),
              'duration_seconds': (rounds[-1]['at']-rounds[0]['at']).total_seconds(),
              'oldest_book_request_age_seconds': max(valid_ages, default=None),
              'late_excluded': sum(f['late'] for f in rounds),
              'prints_after_initial_round': len(prints),
              'taker_yes_prints': sum(t['taker_outcome_side'] == 'yes' for t in prints),
              'cases': rows,
              'interpretation': 'Hypothetical fills. Winner scenarios assume normal settlement. '
                                'Midpoint is a mark only. No cancellation payout or actual return inferred.'}
    write_json(output / 'summary.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--allow-partial', action='store_true', help='report common rounds even if stopped early')
    args = parser.parse_args()
    try:
        result = compare(args.directory, args.output, allow_partial=args.allow_partial)
    except (ValueError, OSError, KeyError, TypeError, ArithmeticError) as exc:
        parser.exit(1, f'Paired replay failed: {exc}\n')
    print(json.dumps({k: v for k, v in result.items() if k != 'cases'}))
    return int(not result['complete'] or not any(row['counts'].get('valid') for row in result['cases']))


if __name__ == '__main__':
    raise SystemExit(main())
