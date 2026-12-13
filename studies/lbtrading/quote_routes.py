"""Challenge 3 controlled, synthetic comparison of event inventory and quote routes."""

from dataclasses import asdict
import json
from statistics import fmean

from complement_quotes import simulate


SETTINGS = dict(arrivals=3000, fair_a=0.5, half_spread=0.01, skew=0.0005,
                elasticity=60.0, market_limit=None, min_edge=0.0025)
CASES = [('per_market', 0.0), ('event_two_sided', 0.0), ('event', 0.0), ('event', 0.5), ('event', 1.0)]
COSTS_CENTS = (0, 0.5, 1)


def comparison():
    rows = []
    for share in (0.5, 0.728, 0.9):
        for policy, reroute in CASES:
            runs = [simulate(policy, yes_buyer_share=share, reroute=reroute, seed=seed, **SETTINGS)
                    for seed in range(12)]
            rows.append({
                'yes_buyer_share': share, 'policy': policy,
                'reroute': reroute if policy == 'event' else None,
                'mean_fills': fmean(run.fills for run in runs),
                'mean_peak_imbalance': fmean(run.peak_abs_imbalance for run in runs),
                'mean_peak_gross': fmean(run.peak_gross_position for run in runs),
                'cost_scenarios': [
                    {'cost_cents_per_fill': cost,
                     'mean_expected_pnl_usd': fmean(run.expected_pnl - run.fills * cost / 100 for run in runs),
                     'mean_worst_outcome_usd': fmean(run.worst_case_pnl - run.fills * cost / 100 for run in runs)}
                    for cost in COSTS_CENTS],
                'runs_by_seed': [asdict(run) for run in runs],
            })
    return {'schema_version': 1, 'synthetic': True, 'settings': SETTINGS, 'seeds': list(range(12)), 'cases': rows}


if __name__ == '__main__':
    print(json.dumps(comparison(), indent=2, allow_nan=False))
