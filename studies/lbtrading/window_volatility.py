"""Estimate BRTI volatility from a prior UTC week of settled KXBTC15M markets."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from kalshiquant.models import ModelError, decimal_value, timestamp
from window_binary import WindowContract
from window_forecasts import LIMIT as REFERENCE_LIMIT, load_reference


SERIES = 'KXBTC15M'
STEP = timedelta(minutes=15)
WEEK = timedelta(days=7)
COUNT = WEEK // STEP
CONTRACT = WindowContract.trailing_average(900, 60)
VARIANCE_TIME = CONTRACT.variance_time(CONTRACT.start_times[0])
LIMIT = 10_000_000


def _now():
    return datetime.now(timezone.utc)


def _url(end):
    # Include the final midnight close, exclude the previous week's midnight close.
    params = {'series_ticker': SERIES, 'min_close_ts': int((end - WEEK).timestamp()) + 1,
              'max_close_ts': int(end.timestamp()) + 1, 'limit': 1000}
    return 'https://external-api.kalshi.com/trade-api/v2/markets?' + urlencode(params)


def _price(value):
    if type(value) is int:
        value = str(value)
    price = decimal_value(value, 'fixing')
    if price <= 0 or not math.isfinite(float(price)) or price.as_tuple().exponent < -2:
        raise ModelError('Expected a positive BTC fixing rounded to cents')
    return price


def _market(row, received):
    ticker = row['ticker']
    if (not isinstance(ticker, str) or not ticker.startswith(SERIES + '-')
            or row['market_type'] != 'binary' or row['status'] != 'finalized'
            or row['strike_type'] != 'greater_or_equal'):
        raise ModelError('Unexpected series, status, or contract type')
    rule = row['rules_primary']
    average = r"the simple average of the sixty seconds of CF Benchmarks' BRTI before [\w :,]+"
    match = re.fullmatch(rf"If {average} is at least (?:{average}|([0-9]+(?:\.[0-9]+)?)), "
                         r"then the market resolves to Yes\.", rule)
    if not match or row['custom_strike']['round_digits'] != '2':
        raise ModelError('Unrecognized BRTI fixing convention')
    close = timestamp(row['close_time']).astimezone(timezone.utc)
    if close - timestamp(row['open_time']) != STEP or not close <= timestamp(row['settlement_ts']) <= received:
        raise ModelError('Invalid duration or unavailable settlement')
    opening = _price(row['floor_strike'])
    closing = _price(row['expiration_value'])
    if match[1] and _price(match[1]) != opening:
        raise ModelError('Numeric rule disagrees with opening strike')
    result = 'yes' if closing >= opening else 'no'
    if row['result'] != result or decimal_value(row['settlement_value_dollars'], 'payout') != int(result == 'yes'):
        raise ModelError('Settlement disagrees with the fixing pair')
    return ticker, close, opening, closing, bool(match[1])


def estimate(raw: bytes, end: datetime, received: datetime, *, allow_gaps=False) -> dict:
    """Never splice across missing settlements or drop outliers."""
    if type(allow_gaps) is not bool:
        raise ModelError('Gap policy must be a boolean')
    if (end.tzinfo is None or end.utcoffset() != timedelta(0) or end.time() != datetime.min.time()
            or received.tzinfo is None or end > received):
        raise ModelError('Training must end at a completed UTC midnight')
    if len(raw) > LIMIT:
        raise ModelError('Market response exceeds 10 MB')
    payload = json.loads(raw, parse_float=Decimal)
    if not isinstance(payload, dict) or payload.get('cursor') != '' or not isinstance(payload.get('markets'), list):
        raise ModelError('Expected a complete single page of markets with empty cursor')
    start = end - WEEK
    expected = [start + STEP * i for i in range(1, COUNT + 1)]
    slots, tickers = {}, set()
    for index, row in enumerate(payload['markets']):
        try:
            ticker, close, opening, closing, numeric = _market(row, received)
            if ticker in tickers or close in slots:
                raise ModelError('Duplicate market or close')
            if not start < close <= end or (close - start) % STEP:
                raise ModelError('Close outside the expected grid')
            tickers.add(ticker)
            slots[close] = opening, closing, numeric
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise ModelError(f'Invalid market at row {index}: {exc}') from None
    missing = [close for close in expected if close not in slots]
    if missing and (not allow_gaps or not slots):
        raise ModelError(f'Missing {len(missing)} closes, first at {missing[0].isoformat()}')
    squared = []
    numeric_targets = []
    for close in sorted(slots):
        opening, closing, numeric = slots[close]
        previous = slots.get(close - STEP)
        if numeric:
            if previous is None:
                raise ModelError(f'Cannot corroborate numeric target for close {close.isoformat()}')
            numeric_targets.append(close.isoformat())
        if previous is not None and opening != previous[1]:
            raise ModelError(f'Discontinuous opening fixing for close {close.isoformat()}')
        change = float((closing - opening) / opening)
        squared.append(change * change)
    sigma = math.sqrt(math.fsum(squared) / (len(slots) * VARIANCE_TIME))
    if not math.isfinite(sigma) or sigma <= 0:
        raise ModelError('Estimated volatility must be finite and positive')
    return {'schema_version': 1, 'method': 'rms_fractional_average_change_v1',
            'series': SERIES, 'index': 'BRTI', 'first_open': start.isoformat(), 'last_close': end.isoformat(),
            'expected_windows': COUNT, 'windows': len(slots), 'allow_gaps': allow_gaps,
            'missing_closes': [t.isoformat() for t in missing], 'numeric_target_closes': numeric_targets,
            'variance_seconds': VARIANCE_TIME, 'sigma': str(sigma),
            'received_at': received.isoformat(), 'url': _url(end),
            'markets_sha256': hashlib.sha256(raw).hexdigest(),
            'max_squared_move_share': max(squared) / math.fsum(squared)}


def _save(path, value):
    with path.open('x', encoding='utf-8') as handle:
        json.dump(value, handle, indent=2, allow_nan=False)
        handle.write('\n')


def fetch(directory: Path, end_date: date, *, allow_gaps=False, opener=urlopen, now=_now) -> dict:
    end = datetime.combine(end_date, datetime.min.time(), timezone.utc)
    started = now()
    if end > started:
        raise ModelError('Training end is in the future')
    directory.mkdir(parents=True, exist_ok=False)
    _save(directory / 'request.json', {'url': _url(end), 'started_at': started.isoformat(),
                                      'allow_gaps': allow_gaps})
    try:
        try:
            with opener(_url(end), timeout=40) as response:
                raw = response.read(LIMIT + 1)
                received = now()
        except HTTPError as exc:
            exc.close()
            raise ModelError(f'Market request returned HTTP {exc.code}') from None
        (directory / 'markets.json').write_bytes(raw)
        report = estimate(raw, end, received, allow_gaps=allow_gaps)
        available = now()
        if not started <= received <= available:
            raise ModelError('Local clock moved backwards')
        report['sigma_as_of'] = available.isoformat()
        _save(directory / 'estimate.json', report)
        return report
    except (OSError, HTTPException, ValueError) as exc:
        _save(directory / 'failure.json', {'error': str(exc), 'failed_at': now().isoformat()})
        raise


def verify(directory: Path) -> dict:
    """Recompute the saved estimate without changing the original availability."""
    report = json.loads((directory / 'estimate.json').read_bytes())
    request = json.loads((directory / 'request.json').read_bytes())
    with (directory / 'markets.json').open('rb') as handle:
        raw = handle.read(LIMIT + 1)
    received = timestamp(report['received_at'])
    replay = estimate(raw, timestamp(report['last_close']), received, allow_gaps=request['allow_gaps'])
    started = timestamp(request['started_at'])
    if (request['url'] != replay['url']
            or not timestamp(report['last_close']) <= started <= received <= timestamp(report['sigma_as_of'])):
        raise ModelError('Inconsistent request or availability')
    replay['sigma_as_of'] = report['sigma_as_of']
    if replay != report:
        raise ModelError('Saved volatility does not match the market response')
    return replay


def prepare(directory: Path, template: Path, output: Path) -> dict:
    """Attach the verified estimate only to a later BTC window with matching fixings."""
    report = verify(directory)
    with template.open('rb') as handle:
        raw = handle.read(REFERENCE_LIMIT + 1)
    if len(raw) > REFERENCE_LIMIT:
        raise ModelError('Reference template exceeds the 5 MB limit')
    data = json.loads(raw)
    if not isinstance(data, dict) or 'sigma' in data or 'sigma_as_of' in data:
        raise ModelError('Expected a reference template without sigma or sigma_as_of')
    data.update(sigma=report['sigma'], sigma_as_of=report['sigma_as_of'])
    with TemporaryDirectory(dir=output.parent) as stage:
        path = Path(stage) / 'reference.json'
        _save(path, data)
        reference, digest = load_reference(path)
        if not reference['ticker'].startswith(SERIES + '-') or 'BRTI' not in reference['source'].split():
            raise ModelError('Expected a KXBTC15M ticker and BRTI source')
        start = reference['start_times'][0]
        if reference['sigma_as_of'] >= start:
            raise ModelError('Volatility must be available before the first opening fixing')
        for key, offset in (('start_times', timedelta()), ('end_times', STEP)):
            expected = [start + offset + timedelta(seconds=i) for i in range(60)]
            if reference[key] != expected:
                raise ModelError('Expected 60 one-second fixings at each boundary, 15 minutes apart')
        os.link(path, output)
    return {**report, 'reference_sha256': digest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    download = actions.add_parser('fetch', help='one public GET for the seven days ending at UTC midnight')
    download.add_argument('directory', type=Path)
    download.add_argument('--end', required=True, type=date.fromisoformat, metavar='YYYY-MM-DD')
    download.add_argument('--allow-gaps', action='store_true',
                          help='exploratory estimate using only available windows, listing missing closes')
    actions.add_parser('verify', help='replay from disk').add_argument('directory', type=Path)
    bind = actions.add_parser('prepare', help='add verified volatility to a later BTC reference template')
    bind.add_argument('directory', type=Path)
    bind.add_argument('template', type=Path)
    bind.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.action == 'fetch':
            report = fetch(args.directory, args.end, allow_gaps=args.allow_gaps)
        elif args.action == 'prepare':
            report = prepare(args.directory, args.template, args.output)
        else:
            report = verify(args.directory)
    except (OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError) as exc:
        parser.exit(1, f'Volatility study failed: {exc}\n')
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
