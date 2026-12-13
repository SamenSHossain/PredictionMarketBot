"""Build Challenge 01 forecasts from reference prices available at each captured book."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from kalshiquant.capture import read_capture
from kalshiquant.models import Forecast, ForecastSeries, ModelError, decimal_value, timestamp
from window_binary import WindowContract
import window_binary


LIMIT = 5_000_000


def load_reference(path: Path) -> tuple[dict, str]:
    with path.open('rb') as handle:
        raw = handle.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ModelError('Reference file exceeds the 5 MB limit')
    try:
        data = json.loads(raw)
        expected = {'schema_version', 'ticker', 'source', 'rule_source', 'sigma',
                    'sigma_as_of', 'start_times', 'end_times', 'observations'}
        if (set(data) != expected or type(data['schema_version']) is not int
                or data['schema_version'] != 1):
            raise ModelError('Unsupported reference schema or fields')
        for name in ('ticker', 'source', 'rule_source'):
            if not isinstance(data[name], str) or not data[name].strip():
                raise ModelError(f'{name} must be a nonempty string')
        for name in ('start_times', 'end_times'):
            values = data[name]
            if not isinstance(values, list) or not 1 <= len(values) <= 600:
                raise ModelError('Fixing schedules need one to 600 timestamps')
            data[name] = [timestamp(value) for value in values]
        origin = data['start_times'][0]
        # WindowContract checks ordering, uniqueness and separation of the schedules.
        data['contract'] = WindowContract(
            tuple((at - origin).total_seconds() for at in data['start_times']),
            tuple((at - origin).total_seconds() for at in data['end_times']))
        data['sigma'] = float(decimal_value(data['sigma'], 'sigma'))
        if not math.isfinite(data['sigma']) or data['sigma'] <= 0:
            raise ModelError('Sigma must be finite and positive, per square-root second')
        data['sigma_as_of'] = timestamp(data['sigma_as_of'])
        observations = data['observations']
        if not isinstance(observations, list) or not 1 <= len(observations) <= 20000:
            raise ModelError('Reference needs one to 20,000 observations')
        parsed = []
        for row in observations:
            if set(row) != {'observed_at', 'available_at', 'price'}:
                raise ModelError('Invalid reference observation fields')
            observed = timestamp(row['observed_at'])
            available = timestamp(row['available_at'])
            price = float(decimal_value(row['price'], 'price'))
            if available < observed or not math.isfinite(price) or price <= 0:
                raise ModelError('Reference prices must be positive and available after observation')
            if parsed and observed <= parsed[-1][0]:
                raise ModelError('Reference observation times must be strictly increasing')
            parsed.append((observed, available, price))
        data['observations'] = sorted(parsed, key=lambda row: row[1])
        return data, hashlib.sha256(raw).hexdigest()
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise ModelError(f'Invalid reference file: {exc}') from None


def build_forecasts(reference_path: Path, capture_path: Path, *, max_reference_age: float = 1) -> dict:
    """Require fresh prices and every due fixing for every successful capture frame.

    Availability is the local receipt time. Delayed past observations never replace a
    newer price. Sigma is predeclared and must already be available at each decision.
    Missing inputs fail the whole export instead of bridging them with old forecasts.
    """
    if (isinstance(max_reference_age, bool) or not isinstance(max_reference_age, (int, float))
            or not math.isfinite(max_reference_age) or not 0 < max_reference_age <= 30):
        raise ModelError('Reference freshness must be between zero and thirty seconds')
    reference, reference_hash = load_reference(reference_path)
    pending = reference['observations']
    index = 0
    known, latest, previous = {}, None, None
    forecasts = []
    digest = hashlib.sha256()
    complete = False
    for event in read_capture(capture_path, digest=digest):
        if event['type'] == 'capture_start':
            if event['ticker'] != reference['ticker']:
                raise ModelError('Reference ticker does not match capture')
        elif event['type'] == 'capture_end':
            complete = event['summary']['complete']
        elif event['type'] == 'market_frame':
            snapshot = event['snapshot']
            now = timestamp(snapshot['observed_at'])
            if previous is not None and now <= previous:
                raise ModelError('Capture observation times must be strictly increasing')
            previous = now
            if not reference['start_times'][-1] <= now < reference['end_times'][-1]:
                raise ModelError('Capture frame falls outside the supported pricing window')
            if timestamp(snapshot['market']['close_time']) != reference['end_times'][-1]:
                raise ModelError('Last fixing must match the captured market close')
            if reference['sigma_as_of'] > now:
                raise ModelError('Volatility assumption was unavailable at the decision')
            while index < len(pending) and pending[index][1] <= now:
                observed, available, price = pending[index]
                known[observed] = price
                if latest is None or observed > latest[0]:
                    latest = (observed, available, price)
                index += 1
            if latest is None or (now - latest[0]).total_seconds() > max_reference_age:
                raise ModelError(f'Missing or stale reference at {now.isoformat()}')
            seen = []
            for schedule in (reference['start_times'], reference['end_times']):
                due = [at for at in schedule if at <= now]
                if any(at not in known for at in due):
                    raise ModelError(f'An exact fixing observation is unavailable at {now.isoformat()}')
                seen.append([known[at] for at in due])
            seconds = (now - reference['start_times'][0]).total_seconds()
            contract = reference['contract']
            mean = contract.expected_difference(seconds, latest[2], *seen)
            scale = reference['sigma'] * latest[2] * math.sqrt(contract.variance_time(seconds))
            if not math.isfinite(mean) or not math.isfinite(scale) or scale <= 0:
                raise ModelError('Model inputs exceed the supported numeric range')
            probability = contract.fair_yes(seconds, latest[2], reference['sigma'], *seen)
            forecasts.append({'as_of': now.isoformat(), 'source': reference['source'],
                              'model': {'type': 'probability', 'probability_yes': str(probability)},
                              'reference_observed_at': latest[0].isoformat(),
                              'reference_available_at': latest[1].isoformat(),
                              'fixings_seen': {'start': len(seen[0]), 'end': len(seen[1])}})
    ForecastSeries(reference['ticker'], [
        # Validate through the package's public representation before exporting.
        Forecast(
            timestamp(row['as_of']), row['source'], decimal_value(row['model']['probability_yes'], 'probability'))
        for row in forecasts])
    return {'schema_version': 1, 'ticker': reference['ticker'], 'forecasts': forecasts,
            'provenance': {'reference_sha256': reference_hash, 'capture_sha256': digest.hexdigest(),
                           'capture_complete': complete, 'rule_source': reference['rule_source'],
                           'sigma': str(reference['sigma']), 'sigma_as_of': reference['sigma_as_of'].isoformat(),
                           'max_reference_age_seconds': max_reference_age,
                           'bridge_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                           'model_sha256': hashlib.sha256(Path(window_binary.__file__).read_bytes()).hexdigest()}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reference', type=Path)
    parser.add_argument('capture', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--max-reference-age', type=float, default=1)
    args = parser.parse_args()
    try:
        result = build_forecasts(args.reference, args.capture, max_reference_age=args.max_reference_age)
        raw = json.dumps(result, indent=2, allow_nan=False) + '\n'
        if len(raw.encode()) > LIMIT:
            raise ModelError('Generated forecast exceeds the package 5 MB limit')
        # Publish a complete file exclusively, including when two exporters race.
        with TemporaryDirectory(dir=args.output.parent, prefix='.window-forecast-') as directory:
            staged = Path(directory) / 'forecasts.json'
            staged.write_text(raw, encoding='utf-8')
            os.link(staged, args.output)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(1, f'Forecast export failed: {exc}\n')
    print(json.dumps({'output': str(args.output), 'forecasts': len(result['forecasts']),
                      'reference_sha256': result['provenance']['reference_sha256']}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
