"""Offline checks of the event round-trip study (hand-built synthetic two-leg tapes only)."""

from pathlib import Path
import sys
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from taker_flow import Print  # noqa: E402
from round_trips import HOLD, SOLD, BOUGHT, THROUGH, TOUCH, Window, pair_net, queue_rule, smallest_threshold  # noqa: E402
from event_round_trips import PairError, replay_pair  # noqa: E402

# A game with two tickers, A and B. Each leg's tape is seeded with one early trade so the
# devigged fair value is defined (not None) before the print under test. Seeds that sum to
# 1 pass through devig unchanged, which keeps the arithmetic in each test easy to check by hand.
WINDOW_A = Window("A", close=1000.0, settlement=1.0)
WINDOW_B = Window("B", close=1000.0, settlement=0.0)


def _print(seconds, yes, price, contracts=1.0, ticker="T"):
    return Print(0, seconds, ticker, yes, contracts, price)


class SellEntryTests(TestCase):
    """Entry is a maker sale (taker bought YES_A); the exit rests as a sale on leg B too."""

    SEED_A, SEED_B = 0.45, 0.55          # devig([0.45, 0.55]) == [0.45, 0.55]: fair_a = 0.45

    def _cells(self, rate, exit_price=0.52, queues=()):
        tape_a = [_print(-2.0, True, self.SEED_A), _print(0.0, True, 0.50)]
        tape_b = [_print(-1.0, True, self.SEED_B), _print(1.0, True, exit_price)]
        return replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0,
                           delay=0.1, queues=queues, fee_rate_a=rate, fee_rate_b=rate)

    def test_profit_matches_pair_net_with_maker_fees(self):
        row = self._cells(0.0175)[(0.01, THROUGH, SOLD)]
        self.assertEqual(row[:3], [1.0, 1.0, 1.0])
        self.assertAlmostEqual(row[3], pair_net(1 - 0.50, 0.51, 0.0175))
        self.assertAlmostEqual(100 * row[3], 0.1252, places=4)

    def test_profit_matches_pair_net_fee_free(self):
        row = self._cells(0.0)[(0.01, THROUGH, SOLD)]
        self.assertAlmostEqual(row[3], pair_net(1 - 0.50, 0.51, 0.0))
        self.assertAlmostEqual(row[3], 0.01)

    def test_theta_from_smallest_threshold_unmodified(self):
        theta = smallest_threshold(0.50, 0.0175, tick=0.01)
        self.assertEqual(theta, 0.01)
        tape_a = [_print(-2.0, True, self.SEED_A), _print(0.0, True, 0.50)]
        tape_b = [_print(-1.0, True, self.SEED_B), _print(1.0, True, 0.52)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(theta,), half_spread=0.01, lot=1.0,
                            delay=0.1, fee_rate_a=0.0175, fee_rate_b=0.0175)
        self.assertAlmostEqual(cells[(theta, THROUGH, SOLD)][3], pair_net(1 - 0.50, 0.51, 0.0175))

    def test_queue_rules_distinguish_at_level_from_through(self):
        cells = self._cells(0.0175, exit_price=0.51)       # trades exactly at the exit level, not through it
        self.assertEqual(cells[(0.01, THROUGH, SOLD)][2], 0.0)       # through: nothing cleared past the price
        self.assertEqual(cells[(0.01, TOUCH, SOLD)][2], 1.0)         # touch: first in an empty queue, fills fully

    def test_queue_n_counts_only_beyond_the_assumed_ahead_contracts(self):
        cells = self._cells(0.0175, exit_price=0.51, queues=(0.5,))
        self.assertAlmostEqual(cells[(0.01, queue_rule(0.5), SOLD)][2], 0.5)


class BuyEntryTests(TestCase):
    """Entry is a maker purchase (taker sold YES_A); the exit rests as a purchase on leg B too."""

    def test_profit_matches_pair_net_and_equals_the_sell_case(self):
        tape_a = [_print(-2.0, True, 0.55), _print(0.0, False, 0.50)]     # taker sells YES_A: maker bought
        tape_b = [_print(-1.0, True, 0.45), _print(1.0, False, 0.48)]     # taker sells YES_B at/under 0.49: fills
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0,
                            delay=0.1, fee_rate_a=0.0175, fee_rate_b=0.0175)
        row = cells[(0.01, THROUGH, BOUGHT)]
        self.assertEqual(row[:3], [1.0, 1.0, 1.0])
        self.assertAlmostEqual(row[3], pair_net(0.50, 1 - 0.49, 0.0175))
        self.assertAlmostEqual(row[3], pair_net(0.50, 0.51, 0.0175))      # same fixture as the sell case, by symmetry


class GateAndShapeTests(TestCase):
    def test_print_inside_the_half_spread_is_not_an_entry(self):
        tape_a = [_print(-1.0, True, 0.50), _print(0.0, True, 0.50)]      # equal seeds: fair_a == 0.50, no edge
        tape_b = [_print(-1.0, True, 0.50)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01)
        self.assertEqual(cells, {})

    def test_no_entry_before_both_legs_have_traded(self):
        tape_a = [_print(0.0, True, 0.99)]            # far past any plausible fair value, but leg B is silent
        tape_b: list[Print] = []
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01)
        self.assertEqual(cells, {})

    def test_exit_outside_the_unit_interval_is_left_out(self):
        tape_a = [_print(-2.0, True, 0.001), _print(0.0, True, 0.005)]    # fair_a == 0.001; a sell entry near zero
        tape_b = [_print(-1.0, True, 0.999)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.001)
        self.assertNotIn((0.01, THROUGH, SOLD), cells)                   # other = 1 - 0.005 + 0.01 > 1: skipped
        self.assertIn((None, HOLD, SOLD), cells)                         # the entry itself still counts, unexited

    def test_row_shape_is_tuple_keyed_four_float_lists(self):
        tape_a = [_print(-2.0, True, 0.45), _print(0.0, True, 0.50)]
        tape_b = [_print(-1.0, True, 0.55), _print(1.0, True, 0.52)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0,
                            delay=0.1, fee_rate_a=0.0175, fee_rate_b=0.0175)
        self.assertTrue(cells)
        for key, row in cells.items():
            self.assertEqual(len(key), 3)
            self.assertEqual(len(row), 4)
            self.assertTrue(all(isinstance(value, float) for value in row))
        self.assertIn((None, HOLD, SOLD), cells)


class InputValidationTests(TestCase):
    def test_rejects_non_positive_half_spread(self):
        with self.assertRaises(PairError):
            replay_pair([], [], WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.0)

    def test_rejects_repeated_queue(self):
        with self.assertRaises(PairError):
            replay_pair([], [], WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, queues=(10.0, 10.0))
