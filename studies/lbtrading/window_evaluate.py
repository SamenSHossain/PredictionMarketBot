"""Compare index forecasts with a book-based maker on labelled window captures, offline."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from datetime import timezone
import hashlib
import json
import math
import kalshiquant
from pathlib import Path

from kalshiquant.capture import read_capture
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.market_data import normalize_orderbook
from kalshiquant.market_maker import QuotePolicy, wire
from kalshiquant.models import ModelError, decimal_value, timestamp
from window_forecasts import LIMIT, build_forecasts, load_reference


DEFAULT_SIMULATION = SimulationPolicy(latency_seconds=Decimal('0.25'), quote_ttl_seconds=2,
                                      max_forecast_age_seconds=2)


def _json(path, value):
    raw = (json.dumps(wire(value), indent=2, allow_nan=False) + '\n').encode()
    with path.open('xb') as handle:
        handle.write(raw)
    return hashlib.sha256(raw).hexdigest()


def _source_files():
    package = Path(kalshiquant.__file__).parent
    files = {f'kalshiquant/{path.name}': path.read_bytes() for path in package.glob('*.py')}
    study = Path(__file__).parent
    for name in ('window_binary.py', 'window_forecasts.py', 'window_evaluate.py'):
        files['studies/lbtrading/' + name] = (study / name).read_bytes()
    return files


def _source_hashes(files):
    return {name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(files.items())}


def _manifest(path):
    with path.open('rb') as handle:
        raw = handle.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ModelError('Evaluation manifest exceeds the 5 MB limit')
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) != {'schema_version', 'windows'}
            or type(data['schema_version']) is not int or data['schema_version'] != 1
            or not isinstance(data['windows'], list) or not 1 <= len(data['windows']) <= 100):
        raise ModelError('Manifest requires schema_version 1 and one to 100 windows')
    ids, paths = set(), set()
    for row in data['windows']:
        if not isinstance(row, dict) or set(row) != {'id', 'reference', 'capture', 'outcome'}:
            raise ModelError('Each window needs id, reference, capture and outcome')
        if not isinstance(row['id'], str) or not row['id'].strip() or row['id'] in ids:
            raise ModelError('Window ids must be nonempty and unique')
        ids.add(row['id'])
        for name in ('reference', 'capture'):
            if not isinstance(row[name], str) or not row[name].strip():
                raise ModelError('Input paths must be nonempty strings')
        capture = (path.parent / row['capture']).resolve()
        if capture in paths:
            raise ModelError('Each capture may appear only once')
        paths.add(capture)
    return data, raw


def _outcome(value, close):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {'result', 'available_at', 'source'}
            or value['result'] not in ('yes', 'no') or not isinstance(value['source'], str)
            or not value['source'].strip()):
        raise ModelError('Outcome needs result yes/no, available_at and source')
    if timestamp(value['available_at']) < close:
        raise ModelError('Settlement outcome cannot be available before the final fixing')
    return dict(value)


def _primary_score(capture, forecasts, close, horizon, tolerance, outcome):
    """Select by clock time before checking quote quality or reading the result."""
    by_time = {timestamp(row['as_of']): row for row in forecasts['forecasts']}
    selected, best_remaining = None, math.inf
    digest = hashlib.sha256()
    for event in read_capture(capture, digest=digest):
        if event['type'] != 'market_frame':
            continue
        snapshot = event['snapshot']
        now = timestamp(snapshot['observed_at'])
        remaining = (close - now).total_seconds()
        if horizon <= remaining <= horizon + tolerance and remaining < best_remaining:
            best_remaining = remaining
            selected = snapshot
    if digest.hexdigest() != forecasts['provenance']['capture_sha256']:
        raise ModelError('Capture changed during scoring')
    if selected is None:
        return {'status': 'missing_horizon', 'seconds_to_close': None}
    now = timestamp(selected['observed_at'])
    book = normalize_orderbook(selected['orderbook_response'])
    if book['yes_bid'] is None or book['yes_ask'] is None or Decimal(book['yes_bid']) >= Decimal(book['yes_ask']):
        return {'status': 'unusable_book', 'as_of': now.isoformat(), 'seconds_to_close': best_remaining}
    probabilities = {
        'model': float(by_time[now]['model']['probability_yes']),
        'book_midpoint': float((Decimal(book['yes_bid']) + Decimal(book['yes_ask'])) / 2)}
    result = None if outcome is None else int(outcome['result'] == 'yes')
    return {'status': 'unlabelled' if result is None else 'scored',
            'as_of': now.isoformat(), 'seconds_to_close': best_remaining,
            'probabilities': probabilities, 'outcome_yes': result,
            'brier': {name: None if result is None else (p - result) ** 2
                      for name, p in probabilities.items()}}


def _calibration(rows, name):
    scored = [row['primary_score'] for row in rows if row['status'] == 'evaluated'
              and row['primary_score']['status'] == 'scored']
    bins = []
    for index in range(10):
        values = [row for row in scored if min(9, int(row['probabilities'][name] * 10)) == index]
        bins.append({'lower': index / 10, 'upper': (index + 1) / 10, 'windows': len(values),
                     'mean_probability': math.fsum(row['probabilities'][name] for row in values) / len(values) if values else None,
                     'observed_yes_rate': math.fsum(row['outcome_yes'] for row in values) / len(values) if values else None})
    return {'windows': len(scored),
            'mean_brier': math.fsum(row['brier'][name] for row in scored) / len(scored) if scored else None,
            'bins': bins}


def evaluate_windows(manifest_path: Path, output: Path, *, quotes: QuotePolicy | None = None,
                     simulation: SimulationPolicy = DEFAULT_SIMULATION, max_reference_age: float = 1,
                     score_seconds_to_close: float = 300, score_tolerance: float = 30) -> dict:
    quotes = quotes or QuotePolicy()
    if simulation.quote_ttl_seconds != simulation.max_forecast_age_seconds:
        raise ModelError('Use equal quote lifetime and forecast freshness for the paired comparison')
    if simulation.latency_seconds >= simulation.quote_ttl_seconds:
        raise ModelError('Placement latency must leave a usable quote lifetime')
    for value in (score_seconds_to_close, score_tolerance):
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
            raise ModelError('Scoring horizon and tolerance must be finite nonnegative seconds')
    if (isinstance(max_reference_age, bool) or not isinstance(max_reference_age, (float, int))
            or not math.isfinite(max_reference_age) or not 0 < max_reference_age <= 30):
        raise ModelError('Reference freshness must be between zero and thirty seconds')
    manifest_path = manifest_path.resolve()
    manifest, raw = _manifest(manifest_path)
    output.mkdir(parents=True, exist_ok=False)
    sources = _source_files()
    hashes = _source_hashes(sources)
    for name, contents in sources.items():
        destination = output / 'source' / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(contents)
    _json(output / 'source-manifest.json', hashes)
    (output / 'input-manifest.json').write_bytes(raw)
    _json(output / 'settings.json', {'manifest_sha256': hashlib.sha256(raw).hexdigest(),
          'original_manifest': str(manifest_path), 'quote_policy': asdict(quotes),
          'simulation_policy': asdict(simulation), 'max_reference_age': max_reference_age,
          'score_seconds_to_close': score_seconds_to_close, 'score_tolerance': score_tolerance,
          'accuracy_baseline': 'raw_book_midpoint', 'calibration_weight': 'one_prediction_per_market'})
    rows, tickers = [], set()
    for index, window in enumerate(manifest['windows']):
        directory = output / f'window-{index:03d}'
        directory.mkdir()
        try:
            reference_path = manifest_path.parent / window['reference']
            capture_path = manifest_path.parent / window['capture']
            with reference_path.open('rb') as handle:
                reference_raw = handle.read(LIMIT + 1)
            if len(reference_raw) > LIMIT:
                raise ModelError('Reference file exceeds the 5 MB limit')
            frozen_reference = directory / 'reference.json'
            frozen_reference.write_bytes(reference_raw)
            reference, expected_hash = load_reference(frozen_reference)
            if reference['ticker'] in tickers:
                raise ModelError('Each ticker may appear only once, including failed windows')
            tickers.add(reference['ticker'])
            close = reference['end_times'][-1]
            outcome = _outcome(window['outcome'], close)
            forecasts = build_forecasts(frozen_reference, capture_path, max_reference_age=max_reference_age)
            if forecasts['provenance']['reference_sha256'] != expected_hash:
                raise ModelError('Reference input changed during evaluation')
            forecast_path = directory / 'forecasts.json'
            forecast_hash = _json(forecast_path, forecasts)
            expected_capture = forecasts['provenance']['capture_sha256']
            reports = {}
            for name, supplied in (('model', forecast_path), ('book', None)):
                report = backtest_maker(capture_path, quotes, simulation, forecast_path=supplied)
                if report['input_sha256'] != expected_capture:
                    raise ModelError('Capture changed during paired backtests')
                if supplied is not None and report['forecast_sha256'] != forecast_hash:
                    raise ModelError('Forecasts changed between scoring input and backtest')
                _json(directory / f'{name}-backtest.json', report)
                reports[name] = {key: report[key] for key in (
                    'fill_count', 'contracts_filled', 'fees', 'simulated_midpoint_pnl',
                    'simulated_book_exit_pnl', 'max_midpoint_drawdown', 'net_yes_inventory',
                    'capture_complete', 'failed_frames', 'gaps_skipped', 'late_trades_excluded', 'trade_filters')}
                reports[name]['settlement_pnl'] = (None if outcome is None else report['settlement_pnl_if_' + outcome['result']])
            score = _primary_score(capture_path, forecasts, close, score_seconds_to_close, score_tolerance, outcome)
            paired = {}
            for key in ('settlement_pnl', 'simulated_book_exit_pnl'):
                a, b = reports['model'][key], reports['book'][key]
                paired[key] = None if a is None or b is None else str(Decimal(a) - Decimal(b))
            row = {'id': window['id'], 'status': 'evaluated', 'ticker': reference['ticker'],
                   'close_time': close.isoformat(), 'outcome': outcome,
                   'provenance': forecasts['provenance'], 'primary_score': score,
                   'backtests': reports, 'model_minus_book': paired}
        except (ValueError, OSError, KeyError, TypeError) as exc:
            row = {'id': window['id'], 'status': 'failed', 'error': str(exc)}
        _json(directory / 'result.json', row)
        rows.append(row)
    if _source_hashes(_source_files()) != hashes:
        raise ModelError('Implementation changed during evaluation; partial artifacts are preserved')
    failures = sum(row['status'] == 'failed' for row in rows)
    deltas = [Decimal(row['model_minus_book']['settlement_pnl']) for row in rows
              if row['status'] == 'evaluated' and row['model_minus_book']['settlement_pnl'] is not None]
    result = {'schema_version': 1, 'status': 'failed' if failures == len(rows) else 'partial' if failures else 'completed',
              'windows': rows, 'failed_windows': failures,
              'scoring_statuses': dict(Counter(row['primary_score']['status'] for row in rows if row['status'] == 'evaluated')),
              'calibration': {name: _calibration(rows, name) for name in ('model', 'book_midpoint')},
              'paired_settlement': {'windows': len(deltas), 'model_better': sum(x > 0 for x in deltas),
                                    'model_worse': sum(x < 0 for x in deltas), 'equal': sum(x == 0 for x in deltas),
                                    'mean_difference_dollars': str(sum(deltas) / len(deltas)) if deltas else None},
              'scope': {'distinct_closes': len({row['close_time'] for row in rows if row['status'] == 'evaluated'}),
                        'utc_close_days': sorted({timestamp(row['close_time']).astimezone(timezone.utc).date().isoformat()
                                                  for row in rows if row['status'] == 'evaluated'})},
              'interpretation': 'Descriptive comparisons. Repeated observations and shared closing windows are correlated. Each backtest starts with its own bankroll.'}
    _json(output / 'summary.json', result)
    return wire(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--score-seconds-to-close', type=float, default=300)
    parser.add_argument('--score-tolerance', type=float, default=30)
    parser.add_argument('--max-reference-age', type=float, default=1)
    parser.add_argument('--latency', default='0.25')
    parser.add_argument('--lifetime', type=int, default=2)
    args = parser.parse_args()
    try:
        simulation = SimulationPolicy(latency_seconds=decimal_value(args.latency, 'latency'), quote_ttl_seconds=args.lifetime,
                                      max_forecast_age_seconds=args.lifetime)
        result = evaluate_windows(args.manifest, args.output_dir, simulation=simulation,
                                  score_seconds_to_close=args.score_seconds_to_close,
                                  score_tolerance=args.score_tolerance, max_reference_age=args.max_reference_age)
    except (ValueError, OSError) as exc:
        parser.exit(1, f'Window evaluation failed: {exc}\n')
    print(json.dumps({'summary': str(args.output_dir / 'summary.json'), 'status': result['status'],
                      'windows': len(result['windows']), 'failed_windows': result['failed_windows']}))
    return 1 if result['failed_windows'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
