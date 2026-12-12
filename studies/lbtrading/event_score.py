"""Score a frozen paired replay against a separate finalized public game record."""

import argparse
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path

from event_capture import write_json
from event_replay import MODES, STRESSES
from kalshiquant.market_maker import wire
from kalshiquant.models import ModelError, decimal_value, timestamp
from market_match import REFERENCE_PATH, _parse_kalshi, load_reference


def _outcome(event, summary):
    plan = summary['plan']
    if (event['event_ticker'] != plan['event']
            or hashlib.sha256(REFERENCE_PATH.read_bytes()).hexdigest() != plan['reference_sha256']):
        raise ModelError('Settlement belongs to another event or reference')
    reference = load_reference()
    markets = event['markets']
    if len(markets) != 2 or {m['ticker'] for m in markets} != set(summary['effective_maker_rates']):
        raise ModelError('Settlement tickers disagree with replay')
    for market in markets:
        parsed = _parse_kalshi(event, market, reference)
        if isinstance(parsed, str):
            raise ModelError(parsed)
        if (market['status'] != 'finalized' or market['result'] not in ('yes', 'no')
                or decimal_value(market['notional_value_dollars'], 'payout') != 1
                or decimal_value(market['settlement_value_dollars'], 'settlement') != int(market['result'] == 'yes')
                or not timestamp(plan['started_at']) < timestamp(market['close_time']) <= timestamp(market['settlement_ts'])):
            raise ModelError('Expected final binary winner payouts after capture started')
    winners = [m['ticker'] for m in markets if m['result'] == 'yes']
    if len(winners) != 1:
        raise ModelError('Expected exactly one winner')
    return winners[0], min(timestamp(m['close_time']) for m in markets)


def _score_case(case, winner, close, summary):
    tickers = sorted(summary['effective_maker_rates'])
    cash = bankroll = D(case['simulation']['bankroll'])
    holdings = dict.fromkeys(tickers, D(0))
    fees = D(0)
    seen = set()
    previous = timestamp(summary['plan']['started_at'])
    for fill in case['fills']:
        at = timestamp(fill['executed_at'])
        qty, px, fee = (decimal_value(fill[key], key) for key in ('quantity', 'price', 'fee'))
        if (not previous <= at < close or fill['trade_id'] in seen or fill['ticker'] not in holdings
                or fill['side'] not in ('yes', 'no') or not 0 < qty <= 1 or not 0 < px < 1 or fee < 0):
            raise ModelError('Invalid, repeated or out-of-session fill')
        previous = at
        seen.add(fill['trade_id'])
        pays = tickers.index(fill['ticker']) if fill['side'] == 'yes' else 1 - tickers.index(fill['ticker'])
        holdings[tickers[pays]] += qty
        cash -= qty * px + fee
        fees += fee
        exposure = holdings[tickers[0]] - holdings[tickers[1]]
        if (cash < 0 or cash != D(fill['cash']) or exposure != D(fill['net_first'])
                or abs(exposure) > D(summary['inventory_cap'])):
            raise ModelError('Fill ledger failed reconciliation')
    qty = sum(holdings.values())
    pnl = {t: cash + paid - bankroll for t, paid in holdings.items()}
    if (qty != D(case['contracts']) or fees != D(case['fees']) or cash != D(case['cash'])
            or len(seen) != case['fill_count'] or sum(case['filters'].values()) != summary['prints_after_initial_round']
            or any(pnl[t] != D(case['winner_pnl'][t]) for t in tickers)):
        raise ModelError('Replay totals failed reconciliation')
    net = pnl[winner]
    return wire({'mode': case['mode'], 'stress': case['stress'], 'contracts': qty, 'fees': fees,
                 'before_fees': net + fees, 'settled_pnl': net,
                 'net_cents_per_contract': 100 * net / qty if qty else None,
                 'break_even_credit_cents_per_contract': 100 * max(D(0), -net) / qty if qty else None})


def score(report, outcome_path, output):
    raw = (report / 'summary.json').read_bytes()
    summary = json.loads(raw)
    outcome = outcome_path.read_bytes()
    winner, close = _outcome(json.loads(outcome)['event'], summary)
    pending = {(stress, mode) for stress in STRESSES for mode in MODES}
    rows = []
    hashes = {}
    for row in summary['cases']:
        key = (row['stress'], row['mode'])
        if key not in pending:
            raise ModelError('Unexpected or duplicate case')
        pending.remove(key)
        name = '-'.join(key) + '.json'
        ledger = (report / name).read_bytes()
        hashes[name] = hashlib.sha256(ledger).hexdigest()
        case = json.loads(ledger)
        if {k: v for k, v in case.items() if k not in ('simulation', 'quotes', 'decisions', 'fills')} != row:
            raise ModelError('Ledger differs from summary')
        rows.append(_score_case(case, winner, close, summary))
    if pending:
        raise ModelError('Missing replay cases')
    result = {'schema_version': 1, 'event': summary['plan']['event'], 'winner': winner,
              'earliest_close': close.isoformat(), 'complete': summary['complete'],
              'capture_quality': summary['capture_quality'], 'summary_sha256': hashlib.sha256(raw).hexdigest(),
              'outcome_sha256': hashlib.sha256(outcome).hexdigest(), 'ledger_sha256': hashes,
              'scorer_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), 'cases': rows,
              'interpretation': 'Simulated fills held to settlement. No rebates credited.'}
    write_json(output, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    parser.add_argument('outcome', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = score(args.report, args.outcome, args.output)
    except (ValueError, OSError, KeyError, TypeError, ArithmeticError) as exc:
        parser.exit(1, f'Settlement scoring failed: {exc}\n')
    print(json.dumps({k: result[k] for k in ('event', 'winner', 'complete', 'outcome_sha256')}))
    return int(not result['complete'])


if __name__ == '__main__':
    raise SystemExit(main())
