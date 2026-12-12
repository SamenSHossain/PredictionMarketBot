"""Bounded public recording of both books of one audited Kalshi game."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import quote

from kalshiquant.capture import PRODUCTION_URL, collect_markets
from kalshiquant.fees import parse_fee_record
from kalshiquant.market_data import MarketDataClient
from kalshiquant.models import ModelError
from market_match import REFERENCE_PATH, _parse_kalshi, load_reference


def game_markets(event):
    """Only the same two-team winner families used by the cross-venue matcher."""
    markets = event.get('markets')
    if not isinstance(markets, list) or len(markets) != 2 or not all(isinstance(m, dict) for m in markets):
        raise ModelError('Expected two game markets')
    reference = load_reference()
    for market in markets:
        parsed = _parse_kalshi(event, market, reference)
        if isinstance(parsed, str):
            raise ModelError(parsed)
        if market['status'] != 'active' or market['price_level_structure'] != 'linear_cent':
            raise ModelError('Only active cent-grid games are supported')
    return {market['ticker']: market for market in sorted(markets, key=lambda m: m['ticker'])}


def write_json(path, data):
    with path.open('x', encoding='utf-8') as handle:
        json.dump(data, handle, allow_nan=False, indent=2)
        handle.write('\n')


def record(event_id: str, directory: Path, samples=90, *, client=None, wait=None):
    if not isinstance(event_id, str) or not re.fullmatch(r'KX(?:NBA|NHL|NFL)GAME-[A-Z0-9]{8,32}', event_id):
        raise ModelError('Expected an audited game event ticker')
    if type(samples) is not int or not 2 <= samples <= 1000:
        raise ModelError('Use 2 to 1000 rounds')
    client = client or MarketDataClient(PRODUCTION_URL)
    if client.base_url != PRODUCTION_URL:
        raise ModelError('Unexpected public host')
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / 'plan.json', {'schema_version': 1, 'event': event_id, 'samples': samples,
               'interval': 2, 'started_at': datetime.now(timezone.utc).isoformat(),
               'reference_sha256': hashlib.sha256(REFERENCE_PATH.read_bytes()).hexdigest()})
    try:
        payload = client._get('/events/' + quote(event_id, safe=''), {'with_nested_markets': 'true'})
        write_json(directory / 'event.json', payload)
        event = payload['event']
        if event['event_ticker'] != event_id:
            raise ModelError('Event lookup returned a different game')
        markets = game_markets(event)
        fees = [client.fee_metadata(ticker) for ticker in markets]
        write_json(directory / 'fees.json', {'schema_version': 1, 'records': fees})
        for ticker, fee in zip(markets, fees):
            if parse_fee_record(fee).ticker != ticker or fee['market']['event_ticker'] != event_id:
                raise ModelError('Fee metadata disagrees with game')
        result = collect_markets(list(markets), directory, samples=samples, interval=2, client=client,
                                 **({} if wait is None else {'wait': wait}))
        write_json(directory / 'collection.json', result)
        return result
    except (OSError, ValueError, KeyError, TypeError) as exc:
        write_json(directory / 'failure.json', {'error': str(exc)})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('event')
    parser.add_argument('directory', type=Path)
    parser.add_argument('--samples', type=int, default=90)
    args = parser.parse_args()
    try:
        result = record(args.event, args.directory, args.samples)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f'Game capture failed: {exc}\n')
    print(json.dumps(result))
    return 130 if result['interrupted'] else int(not result['complete'] or any(
        row['failed'] for row in result['captures']))


if __name__ == '__main__':
    raise SystemExit(main())
