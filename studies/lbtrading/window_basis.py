"""Measure settlement disagreements between Kalshi BRTI and Polymarket Chainlink BTC windows."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import re
from statistics import median
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from kalshiquant.models import ModelError, decimal_value, timestamp
from window_volatility import COUNT, STEP, verify

GAMMA = 'https://gamma-api.polymarket.com/markets'
SOURCE = 'https://data.chain.link/streams/btc-usd-twap-60s-streams'
RULE_HASH = '03e9daa308931d8a0dbd867064ebfa71252e4821f113f531c1193b6c60bd3b6b'
# Older wording describes the opening reference less precisely. Keep it out of the primary sample.
EARLIER_RULE = '0958a68b74e364754cdf988749053ccce1592942c2cd7639420109897fd778f4'
BATCH = 48
LIMIT = 5_000_000
BANDS = ('0_to_1', 'over_1_to_5', 'over_5_to_10', 'over_10')


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _write(path, payload):
    with path.open('x', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2, allow_nan=False)
        handle.write('\n')


def _now():
    return datetime.now(timezone.utc)


def _slug(start):
    return f'btc-updown-15m-{int(start.timestamp())}'


def _requests(first):
    slugs = [_slug(first + STEP * i) for i in range(COUNT)]
    for i in range(0, COUNT, BATCH):
        group = slugs[i:i+BATCH]
        query = urlencode({'slug': group, 'closed': 'true', 'limit': len(group)}, doseq=True)
        yield group, f'{GAMMA}?{query}'


def fetch(week: Path, output: Path, *, opener=urlopen, pause=time.sleep):
    """Freeze the requested grid, then make one public read per half-day, preserving failures."""
    estimate = verify(week)
    first = timestamp(estimate['first_open'])
    output.mkdir(parents=True, exist_ok=False)
    plan = {'schema_version': 1, 'kalshi_sha256': estimate['markets_sha256'],
            'first_open': first.isoformat(), 'windows': COUNT, 'batch': BATCH,
            'rule_sha256': RULE_HASH, 'started_at': _now().isoformat()}
    _write(output / 'plan.json', plan)
    failed = 0
    for index, (slugs, url) in enumerate(_requests(first)):
        if index:
            pause(.25)
        record = {'url': url, 'requested_at': _now().isoformat()}
        try:
            with opener(url, timeout=40) as response:
                raw = response.read(LIMIT + 1)
            record.update(received_at=_now().isoformat(), sha256=_hash(raw))
            with (output / f'{index:02}.json').open('xb') as handle:
                handle.write(raw)
            if len(raw) > LIMIT:
                raise ModelError('Gamma response exceeds 5 MB')
            if not isinstance(json.loads(raw), list):
                raise ModelError('Expected a Gamma market list')
        except HTTPError as exc:
            exc.close()
            record['error'] = f'HTTP {exc.code}'
        except (HTTPException, ValueError, OSError) as exc:
            record['error'] = str(exc)
        if 'error' in record:
            failed += 1
        _write(output / f'{index:02}.receipt.json', record)
        print(json.dumps({'batch': index, 'requested': len(slugs), 'error': record.get('error')}), flush=True)
    return int(failed > 0)


def _poly_market(row, start, *, earlier=False):
    """Check interval, rule, underlying fixings and terminal payout independently."""
    event, = row['events']
    close = start + STEP
    if (row['slug'] != _slug(start) or event['slug'] != row['slug']
            or timestamp(row['eventStartTime']) != start or timestamp(event['startTime']) != start
            or timestamp(row['endDate']) != close or timestamp(event['endDate']) != close):
        raise ModelError('Wrong window')
    status = 'umaResolutionStatus' if earlier and row.get('version') == 'v1' else 'resolutionStatus'
    if (row['closed'] is not True or row[status] != 'resolved'
            or any(row[key] != 'resolved' for key in ('resolutionStatus', 'umaResolutionStatus') if key in row)
            or row['negRisk'] is not False or row['acceptingOrders'] is not False):
        raise ModelError('Missing final resolution')
    config = row['cryptoMarketConfig']
    expected_rule = EARLIER_RULE if earlier else RULE_HASH
    if (row['resolutionSource'] != SOURCE or event['resolutionSource'] != SOURCE
            or config['asset'] != 'btc' or config['duration'] != '15m'
            or config['twapEnabled'] is not True or config['twapLookbackSeconds'] != 60
            or any(_hash(' '.join(item['description'].split()).encode()) != expected_rule
                   for item in (row, event))):
        raise ModelError('Unaudited fixing rule')
    if not re.fullmatch(r'0x[0-9a-fA-F]{64}', row['conditionId']):
        raise ModelError('Invalid condition ID')
    fields = event['eventMetadata']
    values = [fields['priceToBeat'], fields['finalPrice']]
    if any(isinstance(value, bool) for value in values):
        raise ModelError('Invalid fixing')
    opening, closing = (decimal_value(str(value), 'TWAP') for value in values)
    if min(opening, closing) <= 0:
        raise ModelError('Invalid fixing')
    names = json.loads(row['outcomes'])
    payouts = json.loads(row['outcomePrices'])
    if (names not in (['Up', 'Down'], ['Down', 'Up']) or payouts not in (['1', '0'], ['0', '1'])
            or (names[payouts.index('1')] == 'Up') != (closing >= opening)):
        raise ModelError('Terminal payout disagrees with fixings')
    return opening, closing


def _load_batches(folder, first):
    rows, issues, inputs = {}, {}, []
    for index, (slugs, url) in enumerate(_requests(first)):
        receipt = folder / f'{index:02}.receipt.json'
        if not receipt.is_file():
            issues.update(dict.fromkeys(slugs, 'missing batch receipt'))
            continue
        record = json.loads(receipt.read_bytes())
        if record['url'] != url:
            raise ModelError(f'Unexpected query for batch {index}')
        inputs.append(record)
        if 'error' in record:
            issues.update(dict.fromkeys(slugs, record['error']))
            continue
        with (folder / f'{index:02}.json').open('rb') as handle:
            raw = handle.read(LIMIT + 1)
        if len(raw) > LIMIT or _hash(raw) != record['sha256']:
            raise ModelError(f'Changed or oversized batch {index}')
        batch = json.loads(raw, parse_float=Decimal)
        if (not isinstance(batch, list) or any(not isinstance(row, dict) or row.get('slug') not in slugs
                                               for row in batch)):
            issues.update(dict.fromkeys(slugs, 'unexpected response in batch'))
            continue
        counts = Counter(row['slug'] for row in batch)
        for slug in slugs:
            if counts[slug] != 1:
                issues[slug] = 'missing market' if not counts[slug] else 'duplicate slug'
        rows.update({row['slug']: row for row in batch if row['slug'] not in issues})
    ids = Counter(row['conditionId'].lower() for row in rows.values() if isinstance(row.get('conditionId'), str))
    for slug, row in rows.items():
        if isinstance(row.get('conditionId'), str) and ids[row['conditionId'].lower()] > 1:
            issues[slug] = 'duplicate condition ID'
    return rows, issues, inputs


def _move(opening, closing):
    return (closing - opening) * 10000 / opening


def _summary(pairs):
    n = len(pairs)
    up_down = sum(row['kalshi_up'] and not row['poly_up'] for row in pairs)
    down_up = sum(not row['kalshi_up'] and row['poly_up'] for row in pairs)
    gaps = [abs(Decimal(row['move_difference_bp'])) for row in pairs]
    return {'pairs': n, 'disagreements': up_down + down_up,
            'disagreement_rate': (up_down + down_up) / n if n else None,
            'kalshi_up_poly_down': up_down, 'kalshi_down_poly_up': down_up,
            'median_abs_move_difference_bp': str(median(gaps)) if n else None,
            'max_abs_move_difference_bp': str(max(gaps)) if n else None}


def compare(week: Path, folder: Path) -> dict:
    """Offline read of the exact week, retaining each failed or missing observation."""
    training = verify(week)
    first = timestamp(training['first_open'])
    plan = json.loads((folder / 'plan.json').read_bytes())
    raw = (week / 'markets.json').read_bytes()
    if (plan['schema_version'] != 1 or plan['kalshi_sha256'] != training['markets_sha256']
            or _hash(raw) != plan['kalshi_sha256'] or plan['first_open'] != first.isoformat()
            or plan['windows'] != COUNT or plan['batch'] != BATCH or plan['rule_sha256'] != RULE_HASH):
        raise ModelError('Inputs disagree with the recorded comparison plan')
    kalshi = {timestamp(row['open_time']): row for row in json.loads(raw, parse_float=Decimal)['markets']}
    poly, issues, inputs = _load_batches(folder, first)
    rows, pairs, earlier_pairs = [], [], []
    for i in range(COUNT):
        start = first + STEP * i
        slug = _slug(start)
        row = {'start': start.isoformat(), 'slug': slug, 'paired': False,
               'kalshi_error': None if start in kalshi else 'missing market',
               'poly_error': issues.get(slug)}
        rows.append(row)
        if start in kalshi:
            k = kalshi[start]
            move = _move(Decimal(k['floor_strike']), Decimal(k['expiration_value']))
            band = BANDS[sum(abs(move) > threshold for threshold in (1, 5, 10))]
            row.update(ticker=k['ticker'], kalshi_up=k['result'] == 'yes', kalshi_move_bp=str(move), band=band)
        if slug in issues:
            continue
        try:
            earlier = _hash(' '.join(poly[slug]['description'].split()).encode()) == EARLIER_RULE
            opening, closing = _poly_market(poly[slug], start, earlier=earlier)
            pmove = _move(opening, closing)
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError) as exc:
            row['poly_error'] = str(exc) or type(exc).__name__
            continue
        if earlier:
            row['poly_error'] = 'earlier wording excluded from primary sample'
        row.update(condition_id=poly[slug]['conditionId'], poly_up=closing >= opening, poly_move_bp=str(pmove))
        if start in kalshi:
            row.update(paired=not earlier, earlier_diagnostic=earlier, disagree=row['kalshi_up'] != row['poly_up'],
                       move_difference_bp=str(pmove - move))
            (earlier_pairs if earlier else pairs).append(row)
    summary = _summary(pairs)
    missing = len(kalshi) - len(pairs)
    d = summary['disagreements']
    summary.update(expected=COUNT, kalshi_windows=len(kalshi), missing_kalshi=COUNT-len(kalshi),
                   poly_issues=dict(Counter(row['poly_error'] for row in rows if row['poly_error'] is not None)),
                   unpaired_kalshi=missing, kalshi_disagreement_bounds=[d/len(kalshi), (d+missing)/len(kalshi)])
    days = sorted({row['start'][:10] for row in rows})
    return {'schema_version': 1, 'plan': plan, 'batches': inputs, 'summary': summary,
            'earlier_rule_diagnostic': {
                'rule_sha256': EARLIER_RULE, 'summary': _summary(earlier_pairs),
                'by_abs_kalshi_move_bp': {b: _summary([r for r in earlier_pairs if r['band'] == b]) for b in BANDS}},
            'by_utc_day': {day: _summary([r for r in pairs if r['start'][:10] == day]) for day in days},
            'by_abs_kalshi_move_bp': {band: _summary([r for r in pairs if r['band'] == band]) for band in BANDS},
            'windows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('fetch', 'report'))
    parser.add_argument('week', type=Path, help='verified window_volatility directory')
    parser.add_argument('folder', type=Path, help='Gamma capture directory')
    parser.add_argument('--output', type=Path, help='new report path (offline report only)')
    args = parser.parse_args()
    if args.action == 'fetch' and args.output:
        parser.error('--output applies only to report')
    try:
        if args.action == 'fetch':
            return fetch(args.week, args.folder)
        result = compare(args.week, args.folder)
        if args.output:
            _write(args.output, result)
        print(json.dumps(result['summary'], allow_nan=False))
        return int(bool(result['summary']['poly_issues']) or not result['summary']['pairs'])
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        parser.exit(1, f'Window comparison failed: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
