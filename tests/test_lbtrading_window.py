"""Offline checks of the Challenge 01 window-contract model (synthetic paths only)."""

from math import sqrt
from pathlib import Path
import random
import sys
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from window_binary import (  # noqa: E402
    WindowContract, WindowModelError, fair_yes_point, opening_dispersion, probit_spread, sensitivity_point,
    settlement_disagreement, share_inside, shift_point, variance_time_continuous,
)

SIGMA = 0.5 / sqrt(365 * 86400)  # 50% annualised, per square-root second


class PointFixingTests(TestCase):
    def test_at_the_money_symmetry_and_expiry(self):
        self.assertAlmostEqual(fair_yes_point(0.0, 900, SIGMA), 0.5)
        up, down = fair_yes_point(0.001, 300, SIGMA), fair_yes_point(-0.001, 300, SIGMA)
        self.assertAlmostEqual(up + down, 1.0)
        self.assertGreater(up, 0.5)
        self.assertEqual(fair_yes_point(0.0, 0, SIGMA), 1.0)   # a tie pays YES
        self.assertEqual(fair_yes_point(-1e-9, 0, SIGMA), 0.0)
        # A lognormal price with no expected return opens a hair below one half.
        self.assertTrue(0.499 < fair_yes_point(0.0, 900, SIGMA, drift=-SIGMA ** 2 / 2) < 0.5)

    def test_same_move_matters_more_near_expiry(self):
        early = fair_yes_point(0.0002, 800, SIGMA) - 0.5
        late = fair_yes_point(0.0002, 20, SIGMA) - 0.5
        self.assertGreater(late, 4 * early)

    def test_shift_needs_no_strike_and_matches_direct_pricing(self):
        rng = random.Random(7)
        for _ in range(200):
            tau1 = rng.uniform(30, 900)
            tau2 = rng.uniform(1, tau1)
            x1 = rng.gauss(0, 1.5) * SIGMA * sqrt(tau1)
            move = rng.gauss(0, 1) * SIGMA * sqrt(tau1 - tau2 + 1)
            direct = fair_yes_point(x1 + move, tau2, SIGMA)
            shifted = shift_point(fair_yes_point(x1, tau1, SIGMA), move, tau1, tau2, SIGMA)
            self.assertAlmostEqual(shifted, direct, places=7)
        self.assertEqual(shift_point(0.6, -1.0, 10, 0, SIGMA), 0.0)
        self.assertEqual(shift_point(0.4, 1.0, 10, 0, SIGMA), 1.0)

    def test_sensitivity_matches_finite_differences_and_latency_rule(self):
        tau, x = 240.0, 0.0004
        p = fair_yes_point(x, tau, SIGMA)
        greeks = sensitivity_point(p, tau, SIGMA, horizon=0.25)
        bump = (fair_yes_point(x + 1e-6, tau, SIGMA) - fair_yes_point(x - 1e-6, tau, SIGMA)) / 2e-6 * 1e-4
        self.assertAlmostEqual(greeks.delta_per_bp, bump, places=6)
        decay = fair_yes_point(x, tau - 0.01, SIGMA) - fair_yes_point(x, tau, SIGMA)
        self.assertAlmostEqual(greeks.theta_per_second, decay / 0.01, places=6)
        # The one-sigma probability move over a latency does not depend on volatility.
        calm = sensitivity_point(0.5, tau, SIGMA / 3, horizon=0.25).one_sigma_move
        wild = sensitivity_point(0.5, tau, SIGMA * 3, horizon=0.25).one_sigma_move
        self.assertAlmostEqual(calm, wild)
        self.assertAlmostEqual(calm, 0.3989422804 * sqrt(0.25 / tau))

    def test_invalid_inputs_fail(self):
        for call in (lambda: fair_yes_point(0.0, -1, SIGMA), lambda: fair_yes_point(0.0, 10, 0),
                     lambda: shift_point(1.0, 0.0, 10, 5, SIGMA), lambda: shift_point(0.5, 0.0, 5, 10, SIGMA),
                     lambda: WindowContract((0, 0), (10,)), lambda: WindowContract((5,), (1,)),
                     lambda: WindowContract.trailing_average(60, 60)):
            with self.assertRaises(WindowModelError):
                call()


class AveragedFixingTests(TestCase):
    def setUp(self):
        self.contract = WindowContract.trailing_average(900, 60)

    def test_point_contract_is_a_special_case(self):
        point = WindowContract((0,), (900,))
        self.assertEqual(point.variance_time(100), 800)
        self.assertEqual(point.remaining_weight(100), 1.0)
        price0, price = 100_000.0, 100_045.0
        general = point.fair_yes(600, price, SIGMA, start_seen=[price0])
        direct = fair_yes_point(price / price0 - 1, 300, SIGMA)
        self.assertAlmostEqual(general, direct, delta=2e-4)  # price-space versus log-space model

    def test_variance_time_matches_closed_forms(self):
        c = self.contract
        # 59 ramp steps on each side contribute sum((j/60)^2) and the flat part 841 seconds.
        ramp = sum((j / 60) ** 2 for j in range(1, 60))
        self.assertAlmostEqual(c.variance_time(-100), 841 + 2 * ramp)
        self.assertAlmostEqual(c.variance_time(0), 841 + ramp)
        self.assertAlmostEqual(c.variance_time(400), 441 + ramp)
        self.assertEqual(c.variance_time(900), 0.0)
        fine = WindowContract.trailing_average(900, 6000, spacing=0.01)
        for t in (-80, -30, 0, 300, 840, 870, 890, 899):
            self.assertAlmostEqual(fine.variance_time(t), variance_time_continuous(t, 900, 60), delta=0.02)
        self.assertAlmostEqual(variance_time_continuous(-60, 900, 60), 880.0)
        self.assertAlmostEqual(variance_time_continuous(0, 900, 60), 860.0)
        self.assertAlmostEqual(variance_time_continuous(870, 900, 60), 30 ** 3 / (3 * 3600))

    def test_delta_weight_fades_through_the_final_average(self):
        c = self.contract
        self.assertEqual(c.remaining_weight(-100), 0.0)   # before any fixing a level shift cancels
        self.assertEqual(c.remaining_weight(100), 1.0)
        self.assertAlmostEqual(c.remaining_weight(870), 30 / 60)
        self.assertEqual(c.remaining_weight(900), 0.0)

    def test_observation_counts_are_validated(self):
        with self.assertRaises(WindowModelError):
            self.contract.fair_yes(100, 100.0, SIGMA, start_seen=[100.0] * 59)
        with self.assertRaises(WindowModelError):
            self.contract.fair_yes(100, 100.0, SIGMA, start_seen=[100.0] * 60, end_seen=[100.0])

    def test_headline_numbers(self):
        self.assertAlmostEqual(settlement_disagreement(900, 60), 0.0675, places=3)
        self.assertAlmostEqual(opening_dispersion(900, 60), 0.0608, places=3)
        self.assertLess(settlement_disagreement(900, 5), settlement_disagreement(900, 60))

    def test_share_of_undecided_windows_needs_no_volatility(self):
        self.assertEqual(probit_spread(0, 900), 0.0)
        self.assertEqual(share_inside(0.4, 0.6, 0, 900), 1.0)        # a point contract opens at exactly one half
        self.assertEqual(share_inside(0.6, 0.7, 0, 900), 0.0)
        self.assertAlmostEqual(probit_spread(450, 900), 1.0)
        self.assertAlmostEqual(0.3989422804 * probit_spread(0, 900, 60), opening_dispersion(900, 60))
        # Fifteen seconds from the end: 13% of point contracts are still inside 10-90%, 2% of averaged ones.
        self.assertAlmostEqual(share_inside(0.1, 0.9, 885, 900), 0.1325, places=3)
        self.assertAlmostEqual(share_inside(0.1, 0.9, 885, 900, 60), 0.0193, places=3)
        for call in (lambda: share_inside(0.9, 0.1, 100, 900), lambda: share_inside(0.0, 0.5, 100, 900),
                     lambda: probit_spread(900, 900), lambda: probit_spread(-1, 900), lambda: probit_spread(100, 900, 900)):
            with self.assertRaises(WindowModelError):
                call()

    def test_simulated_paths_are_calibrated_at_every_stage(self):
        """Model probabilities match realised frequencies before, during and after each fixing."""
        rng = random.Random(20261210)
        c = self.contract
        checkpoints = (-30.0, 0.0, 450.0, 870.0, 890.0)
        grid = sorted(set(c.start_times) | set(c.end_times) | set(checkpoints))
        paths = 3000
        records = {t: [] for t in checkpoints}
        point_yes = averaged_yes = disagree = 0
        opening, naive, point_late = [], [], []
        for _ in range(paths):
            price, previous, level = 100_000.0, grid[0] - 1.0, {}
            for t in grid:
                price += rng.gauss(0.0, SIGMA * 100_000.0 * sqrt(t - previous))
                level[t], previous = price, t
            start_fix = sum(level[t] for t in c.start_times) / 60
            end_fix = sum(level[t] for t in c.end_times) / 60
            yes = end_fix >= start_fix
            averaged_yes += yes
            point_yes += level[900.0] >= level[0.0]
            disagree += yes != (level[900.0] >= level[0.0])
            for now in checkpoints:
                seen_start = [level[t] for t in c.start_times if t <= now]
                seen_end = [level[t] for t in c.end_times if t <= now]
                p = c.fair_yes(now, level[now], SIGMA, seen_start, seen_end)
                records[now].append((p, yes))
                if now == 0.0:
                    opening.append(p)
                if now == 870.0:  # the same instant priced as if only the final print mattered
                    naive.append((fair_yes_point(level[now] / start_fix - 1, 30, SIGMA), yes))
                    point_late.append(fair_yes_point(level[now] / level[0.0] - 1, 30, SIGMA))
        for now, rows in records.items():
            rows.sort()
            third = len(rows) // 3
            for bucket in (rows[:third], rows[third:2 * third], rows[2 * third:]):
                predicted = sum(p for p, _ in bucket) / len(bucket)
                realised = sum(y for _, y in bucket) / len(bucket)
                self.assertAlmostEqual(predicted, realised, delta=0.045, msg=f"checkpoint {now}")
        # Ignoring the averaging thirty seconds from the end is measurably worse (Brier score).
        def brier(rows):
            return sum((p - y) ** 2 for p, y in rows) / len(rows)
        self.assertLess(brier(records[870.0]), 0.75 * brier(naive))
        self.assertAlmostEqual(disagree / paths, settlement_disagreement(900, 60), delta=0.02)
        mean_open = sum(opening) / paths
        spread_open = sqrt(sum((p - mean_open) ** 2 for p in opening) / paths)
        self.assertAlmostEqual(spread_open, opening_dispersion(900, 60), delta=0.008)
        self.assertAlmostEqual(averaged_yes / paths, 0.5, delta=0.04)
        self.assertAlmostEqual(point_yes / paths, 0.5, delta=0.04)
        # Thirty seconds from the end the averaged contract is still undecided far less often.
        undecided = sum(0.1 <= p <= 0.9 for p, _ in records[870.0]) / paths
        self.assertAlmostEqual(undecided, share_inside(0.1, 0.9, 870, 900, 60), delta=0.02)
        self.assertAlmostEqual(sum(0.1 <= p <= 0.9 for p in point_late) / paths, share_inside(0.1, 0.9, 870, 900), delta=0.03)
        self.assertLess(undecided, 0.5 * sum(0.1 <= p <= 0.9 for p in point_late) / paths)
