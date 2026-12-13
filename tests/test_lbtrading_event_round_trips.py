"""Offline checks of the event round-trip study (hand-built synthetic two-leg tapes only)."""

from pathlib import Path
import random
import sys
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from taker_flow import Print  # noqa: E402
from round_trips import HOLD, SOLD, BOUGHT, THROUGH, TOUCH, Window, maker_fee, pair_net, queue_rule, smallest_threshold  # noqa: E402
from event_round_trips import PairError, replay_pair  # noqa: E402

# A game with two tickers, A and B. Each leg's tape is seeded with one early trade so the
# devigged fair value is defined (not None) before the print under test. Seeds that sum to
# 1 pass through devig unchanged, which keeps the arithmetic in each test easy to check by hand.
WINDOW_A = Window("A", close=1000.0, settlement=1.0)
WINDOW_B = Window("B", close=1000.0, settlement=0.0)


def _print(seconds, yes, price, contracts=1.0, ticker="T"):
    return Print(0, seconds, ticker, yes, contracts, price)


class _RowCase(TestCase):
    def assert_row(self, row, expected):
        self.assertEqual(len(row), len(expected))
        for value, wanted in zip(row, expected):
            self.assertAlmostEqual(value, wanted)


class SellEntryTests(_RowCase):
    """Entry is a maker sale (taker bought YES_A); the exit rests as a sale on leg B too."""

    SEED_A, SEED_B = 0.45, 0.55          # devig([0.45, 0.55]) == [0.45, 0.55]: fair_a = 0.45

    def _cells(self, rate, exit_price=0.52, queues=(), fee_quantum=0.0, contracts=1.0, lot=1.0):
        tape_a = [_print(-2.0, True, self.SEED_A, contracts), _print(0.0, True, 0.50, contracts)]
        tape_b = [_print(-1.0, True, self.SEED_B, contracts), _print(1.0, True, exit_price, contracts)]
        return replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=lot,
                           delay=0.1, queues=queues, fee_rate_a=rate, fee_rate_b=rate, fee_quantum=fee_quantum)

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

    def test_fee_quantum_rounds_each_fill_up_separately(self):
        # 0.4375 and 0.437325 cents each round up to 0.44 cents at the package's $0.0001 quantum.
        self.assertAlmostEqual(self._cells(0.0175, fee_quantum=0.0001)[(0.01, THROUGH, SOLD)][3], 0.01 - 0.0044 - 0.0044)
        # At a cent per fill, each leg's fee rounds up to a whole cent and the pair loses one.
        self.assertAlmostEqual(self._cells(0.0175, fee_quantum=0.01)[(0.01, THROUGH, SOLD)][3], -0.01)

    def test_each_leg_pays_its_own_rate_whichever_argument_it_is(self):
        entry_leg = [_print(-2.0, True, self.SEED_A), _print(0.0, True, 0.50)]
        exit_leg = [_print(-1.0, True, self.SEED_B), _print(1.0, True, 0.52)]
        wanted = 0.01 - maker_fee(0.50, 0.0175) - maker_fee(0.51, 0.07)        # the entry leg's rate, then the exit leg's
        first = replay_pair(entry_leg, exit_leg, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1,
                            fee_rate_a=0.0175, fee_rate_b=0.07)
        second = replay_pair(exit_leg, entry_leg, WINDOW_B, WINDOW_A, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1,
                             fee_rate_a=0.07, fee_rate_b=0.0175)
        for cells in (first, second):
            self.assertAlmostEqual(cells[(0.01, THROUGH, SOLD)][3], wanted)
            self.assertAlmostEqual(cells[(None, HOLD, SOLD)][3], -(1.0 - 0.50) - maker_fee(0.50, 0.0175))

    def test_lot_caps_each_entry_and_its_fees(self):
        cells = self._cells(0.0175, contracts=5.0, lot=2.0)
        self.assert_row(cells[(0.01, THROUGH, SOLD)], [1.0, 2.0, 2.0, 2 * pair_net(0.50, 0.51, 0.0175)])
        self.assert_row(cells[(None, HOLD, SOLD)], [1.0, 2.0, 0.0, -2 * (1.0 - 0.50) - 2 * 0.0175 * 0.50 * 0.50])


class BuyEntryTests(_RowCase):
    """Entry is a maker purchase (taker sold YES_A); the exit rests as a purchase on leg B too."""

    def _cells(self, exit_price=0.48, queues=()):
        tape_a = [_print(-2.0, True, 0.55), _print(0.0, False, 0.50)]        # fair_a = 0.55; taker sells YES_A: maker bought
        tape_b = [_print(-1.0, True, 0.45), _print(1.0, False, exit_price)]  # taker sells YES_B
        return replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0,
                           delay=0.1, queues=queues, fee_rate_a=0.0175, fee_rate_b=0.0175)

    def test_profit_matches_pair_net_and_equals_the_sell_case(self):
        row = self._cells()[(0.01, THROUGH, BOUGHT)]                         # 0.48 is under the exit at 0.49: fills
        self.assertEqual(row[:3], [1.0, 1.0, 1.0])
        self.assertAlmostEqual(row[3], pair_net(0.50, 1 - 0.49, 0.0175))
        self.assertAlmostEqual(row[3], pair_net(0.50, 0.51, 0.0175))      # same fixture as the sell case, by symmetry

    def test_queue_rules_distinguish_at_level_from_through(self):
        cells = self._cells(exit_price=0.49)          # takers sell exactly at the resting buy's price
        self.assertEqual(cells[(0.01, THROUGH, BOUGHT)][2], 0.0)
        self.assertEqual(cells[(0.01, TOUCH, BOUGHT)][2], 1.0)

    def test_queue_n_counts_only_beyond_the_assumed_ahead_contracts(self):
        cells = self._cells(exit_price=0.49, queues=(0.5,))
        self.assertAlmostEqual(cells[(0.01, queue_rule(0.5), BOUGHT)][2], 0.5)

    def test_takers_selling_above_the_resting_buy_do_not_fill_it(self):
        cells = self._cells(exit_price=0.495)
        self.assertEqual(cells[(0.01, TOUCH, BOUGHT)][2], 0.0)

    def test_an_exit_price_off_by_float_rounding_still_fills_at_its_level(self):
        tape_a = [_print(-2.0, True, 0.60), _print(0.0, False, 0.56)]       # fair_a 0.60: the maker buys at 0.56
        tape_b = [_print(-1.0, True, 0.40), _print(1.0, False, 0.43)]       # takers sell YES_B at the exit's 0.43
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        self.assertEqual((cells[(0.01, THROUGH, BOUGHT)][2], cells[(0.01, TOUCH, BOUGHT)][2]), (0.0, 1.0))


class SimultaneousPrintTests(_RowCase):
    """Prints of one instant are judged on the prices from before it, whichever leg or argument they came from."""

    TAPE_A = [_print(-10.0, True, 0.50), _print(0.0, True, 0.70)]      # taker buys YES_A at 0.70: maker sold
    TAPE_B = [_print(-10.0, True, 0.50), _print(0.0, False, 0.46)]     # same instant, taker sells YES_B at 0.46

    def _cells(self, first, second, window_first, window_second):
        return replay_pair(first, second, window_first, window_second, thresholds=(0.01,), half_spread=0.03, lot=1.0, delay=0.1)

    def test_both_legs_of_one_instant_see_only_earlier_prices(self):
        cells = self._cells(self.TAPE_A, self.TAPE_B, WINDOW_A, WINDOW_B)
        # Leg B's 0.46 is 4 cents under the 0.50 both legs implied before the instant; it must not see A's 0.70.
        self.assert_row(cells[(None, HOLD, BOUGHT)], [1.0, 1.0, 0.0, 0.0 - 0.46])
        self.assert_row(cells[(None, HOLD, SOLD)], [1.0, 1.0, 0.0, -(1.0 - 0.70)])

    def test_result_does_not_depend_on_which_tape_is_passed_first(self):
        self.assertEqual(self._cells(self.TAPE_A, self.TAPE_B, WINDOW_A, WINDOW_B),
                         self._cells(self.TAPE_B, self.TAPE_A, WINDOW_B, WINDOW_A))

    def assert_same_cells(self, cells, other):
        # Entries, contracts and fills are counts and must agree exactly; results are sums taken in another order.
        self.assertEqual(set(cells), set(other))
        for key, row in cells.items():
            self.assertEqual(row[:3], other[key][:3], key)
            self.assertAlmostEqual(row[3], other[key][3], places=9, msg=key)

    def test_a_busy_pair_gives_the_same_entries_and_fills_in_either_argument_order_and_any_print_order(self):
        rng = random.Random(7)

        def tape(count, step):      # prints on a coarse clock, so instants repeat across and within legs
            return [_print(step * rng.randrange(200), rng.random() < 0.5, rng.randrange(5, 96) / 100, float(rng.randrange(1, 6)))
                    for _ in range(count)]

        def cells(first, second, window_first, window_second, rate_first, rate_second, lag):
            return replay_pair(first, second, window_first, window_second, thresholds=(0.01, 0.02), half_spread=0.02, lot=3.0,
                               delay=0.25, lag=lag, queues=(2.0,), fee_rate_a=rate_first, fee_rate_b=rate_second, fee_quantum=0.0001)

        tape_a, tape_b = sorted(tape(60, 0.5), key=lambda item: item.seconds), sorted(tape(60, 0.5), key=lambda item: item.seconds)
        for lag in (0.0, 0.25, 2.0):
            with self.subTest(lag=lag):
                straight = cells(tape_a, tape_b, WINDOW_A, WINDOW_B, 0.0175, 0.07, lag)
                self.assertTrue(straight)
                self.assert_same_cells(straight, cells(tape_b, tape_a, WINDOW_B, WINDOW_A, 0.07, 0.0175, lag))
        distinct_a = [_print(index + 0.001 * rng.random(), item.yes, item.price, item.contracts) for index, item in enumerate(tape_a)]
        shuffled = list(distinct_a)
        rng.shuffle(shuffled)               # times all distinct, so file order cannot matter
        self.assert_same_cells(cells(distinct_a, tape_b, WINDOW_A, WINDOW_B, 0.0175, 0.07, 0.25),
                               cells(shuffled, tape_b, WINDOW_A, WINDOW_B, 0.0175, 0.07, 0.25))

    def test_prints_of_one_instant_on_one_leg_share_the_earlier_fair_value(self):
        tape_a = [_print(-2.0, True, 0.50), _print(0.0, True, 0.90), _print(0.0, True, 0.56)]     # one sweep at t = 0
        tape_b = [_print(-1.0, True, 0.50)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.05, lot=1.0, delay=0.1)
        # Both fills hit quotes resting before the sweep: each is judged on fair 0.50, not on the sweep's own 0.90.
        self.assert_row(cells[(None, HOLD, SOLD)], [2.0, 2.0, 0.0, -(1.0 - 0.90) - (1.0 - 0.56)])

    def test_after_an_instant_a_legs_price_is_its_last_print_of_that_instant(self):
        tape_a = [_print(-2.0, True, 0.50), _print(0.0, True, 0.56), _print(0.0, True, 0.90)]     # A ends the instant at 0.90
        tape_b = [_print(-1.0, True, 0.50), _print(1.0, False, 0.40)]                            # a taker sells YES_B at 0.40
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.05, lot=1.0, delay=0.1)
        # fair_b = 0.50 / (0.90 + 0.50) = 0.357, so buying at 0.40 is no entry; with A at 0.56 it would be (fair_b 0.472).
        self.assertNotIn((None, HOLD, BOUGHT), cells)


class LagTests(TestCase):
    """The maker's quotes follow the tape ``lag`` seconds late: a stale quote's fill still counts as an entry."""

    A_SETTLES_NO, B_SETTLES_YES = Window("A", close=1000.0, settlement=0.0), Window("B", close=1000.0, settlement=1.0)

    def _cells(self, gap, lag):
        tape_a = [_print(-10.0, True, 0.50), _print(gap, False, 0.45)]      # a taker sells YES_A at 0.45, gap seconds after B moves
        tape_b = [_print(-10.0, True, 0.50), _print(0.0, True, 0.60)]       # B trades up at 0: fair_a falls to 0.5 / 1.1 = 0.4545
        return replay_pair(tape_a, tape_b, self.A_SETTLES_NO, self.B_SETTLES_YES, thresholds=(0.01,), half_spread=0.03, lot=1.0,
                           delay=0.25, lag=lag)

    def test_a_fill_within_the_lag_after_the_other_leg_moves_is_judged_on_the_stale_quote(self):
        for gap in (0.0, 1e-6, 0.001, 0.2, 0.25):           # 0.25 itself: the move has not yet reached the quotes
            with self.subTest(gap=gap):
                self.assertEqual(self._cells(gap, lag=0.25)[(None, HOLD, BOUGHT)], [1.0, 1.0, 0.0, -0.45])
        self.assertNotIn((None, HOLD, BOUGHT), self._cells(0.3, lag=0.25))

    def test_with_no_lag_only_a_print_of_the_same_instant_is_unseen(self):
        self.assertIn((None, HOLD, BOUGHT), self._cells(0.0, lag=0.0))
        self.assertNotIn((None, HOLD, BOUGHT), self._cells(1e-6, lag=0.0))

    def test_the_default_lag_is_the_default_delay(self):
        self.assertEqual(self._cells(0.2, lag=0.25), replay_pair(
            [_print(-10.0, True, 0.50), _print(0.2, False, 0.45)], [_print(-10.0, True, 0.50), _print(0.0, True, 0.60)],
            self.A_SETTLES_NO, self.B_SETTLES_YES, thresholds=(0.01,), half_spread=0.03, lot=1.0))


class ExitTimingTests(TestCase):
    """The exit fills from prints strictly later than ``delay`` after the entry, as ``round_trips.replay``'s does."""

    def _filled(self, fill_seconds, delay):
        tape_a = [_print(-2.0, True, 0.45), _print(0.0, True, 0.50)]
        tape_b = [_print(-1.0, True, 0.55), _print(fill_seconds, True, 0.52)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=delay)
        return cells[(0.01, TOUCH, SOLD)][2]

    def test_a_print_of_the_entry_instant_cannot_fill_with_no_delay(self):
        self.assertEqual(self._filled(0.0, delay=0.0), 0.0)

    def test_a_print_strictly_after_the_entry_fills_with_no_delay(self):
        self.assertEqual(self._filled(0.001, delay=0.0), 1.0)

    def test_a_print_exactly_delay_after_the_entry_is_baseline_not_fill(self):
        self.assertEqual(self._filled(0.1, delay=0.1), 0.0)


class SettlementTests(TestCase):
    """A filled pair is valued at both legs' recorded settlements, not assumed locked."""

    TIE_A, TIE_B = Window("A", close=1000.0, settlement=0.0), Window("B", close=1000.0, settlement=0.0)

    def test_short_on_both_legs_keeps_both_premiums_when_both_settle_no(self):
        tape_a = [_print(-2.0, True, 0.45), _print(0.0, True, 0.50)]
        tape_b = [_print(-1.0, True, 0.55), _print(1.0, True, 0.52)]
        cells = replay_pair(tape_a, tape_b, self.TIE_A, self.TIE_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        self.assertAlmostEqual(cells[(0.01, THROUGH, SOLD)][3], 0.50 + 0.51)

    def test_long_on_both_legs_loses_both_prices_when_both_settle_no(self):
        tape_a = [_print(-2.0, True, 0.55), _print(0.0, False, 0.50)]
        tape_b = [_print(-1.0, True, 0.45), _print(1.0, False, 0.48)]
        cells = replay_pair(tape_a, tape_b, self.TIE_A, self.TIE_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        self.assertAlmostEqual(cells[(0.01, THROUGH, BOUGHT)][3], -(0.50 + 0.49))


class GateAndShapeTests(_RowCase):
    def test_print_inside_the_half_spread_is_not_an_entry(self):
        tape_a = [_print(-1.0, True, 0.50), _print(0.0, True, 0.50)]      # equal seeds: fair_a == 0.50, no edge
        tape_b = [_print(-1.0, True, 0.50)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01)
        self.assertEqual(cells, {})

    def test_print_exactly_half_spread_from_fair_is_an_entry(self):
        tape_a = [_print(-2.0, True, 0.50), _print(0.0, False, 0.48)]     # fair_a == 0.50: edge exactly 0.02
        tape_b = [_print(-1.0, True, 0.50)]
        self.assertIn((None, HOLD, BOUGHT), replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.02))
        self.assertEqual(replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.021), {})

    def test_an_edge_short_of_the_half_spread_only_by_float_rounding_is_an_entry(self):
        tape_a = [_print(-2.0, True, 0.58), _print(0.0, False, 0.56)]     # 0.58 - 0.56 is 0.019999999999999907 in floats
        tape_b = [_print(-1.0, True, 0.42)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.02)
        self.assertEqual(cells[(None, HOLD, BOUGHT)][:2], [1.0, 1.0])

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

    def test_an_exit_price_zero_but_for_float_rounding_is_left_out(self):
        tape_a = [_print(-2.0, True, 0.80), _print(0.0, False, 0.70)]     # the maker buys at 0.70: other = 1 - 0.7 - 0.3 = 5.6e-17
        tape_b = [_print(-1.0, True, 0.20)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.3,), half_spread=0.05)
        self.assertEqual(set(cells), {(None, HOLD, BOUGHT)})

    def test_one_print_both_fills_the_other_legs_exit_and_enters_on_its_own(self):
        tape_a = [_print(-2.0, True, 0.45), _print(0.0, True, 0.56)]      # fair 0.50 at t = 0: A sells at 0.56
        tape_b = [_print(-1.0, True, 0.45), _print(1.0, True, 0.56)]      # fills A's exit sale at 0.45, and enters itself
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.05, lot=1.0, delay=0.1)
        # A's pair: short both legs, keeps 0.56 + 0.45 - 1. B's entry has no later print on A, so it settles: 0.56.
        self.assert_row(cells[(0.01, THROUGH, SOLD)], [2.0, 2.0, 1.0, (0.56 + 0.45 - 1) + 0.56])
        self.assert_row(cells[(None, HOLD, SOLD)], [2.0, 2.0, 0.0, -(1.0 - 0.56) + 0.56])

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

    def test_rejects_malformed_prints_with_its_own_error(self):
        for bad in (_print(0.0, True, 1.5), _print(0.0, True, 0.5, contracts=0.0), _print(float("nan"), True, 0.5),
                    _print(0.0, True, 0.5, contracts=float("inf")), _print(0.0, True, -0.01)):
            with self.subTest(bad=bad), self.assertRaises(PairError):
                replay_pair([_print(-1.0, True, 0.5), bad], [_print(-1.0, True, 0.5)], WINDOW_A, WINDOW_B,
                            thresholds=(0.01,), half_spread=0.01)

    def test_accepts_prints_at_prices_of_zero_and_one(self):
        cells = replay_pair([_print(-2.0, True, 0.50), _print(0.0, True, 1.0)], [_print(-1.0, True, 0.0)], WINDOW_A, WINDOW_B,
                            thresholds=(0.01,), half_spread=0.01)
        self.assertEqual(cells, {})

    def test_rejects_no_thresholds_or_one_named_twice(self):
        for thresholds in ((), (0.01, 0.01)):
            with self.subTest(thresholds=thresholds), self.assertRaises(PairError):
                replay_pair([], [], WINDOW_A, WINDOW_B, thresholds=thresholds, half_spread=0.01)

    def test_rejects_a_settlement_that_is_not_a_number_in_the_unit_interval(self):
        for settlement in (float("nan"), 1.5, -0.5, None):
            with self.subTest(settlement=settlement), self.assertRaises(PairError):
                replay_pair([], [], WINDOW_A, Window("B", close=1000.0, settlement=settlement), thresholds=(0.01,), half_spread=0.01)

    def test_rejects_a_negative_or_infinite_lag(self):
        for lag in (-0.1, float("inf"), float("nan")):
            with self.subTest(lag=lag), self.assertRaises(PairError):
                replay_pair([], [], WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lag=lag)


# Gaps found by mutation testing of the first fixes (each test kills at least one surviving mutant).
SELL_A = [_print(-2.0, True, 0.45), _print(0.0, True, 0.50)]     # fair_a 0.45; taker buys YES_A at 0.50: maker sold
SELL_B = [_print(-1.0, True, 0.55), _print(1.0, True, 0.52)]     # taker buys YES_B at 0.52: fills the exit sale at 0.51


class LegSymmetryTests(_RowCase):
    def test_an_entry_on_the_second_tape_exits_on_the_first(self):
        forward = replay_pair(SELL_A, SELL_B, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        backward = replay_pair(SELL_B, SELL_A, WINDOW_B, WINDOW_A, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        self.assert_row(backward[(0.01, THROUGH, SOLD)], [1.0, 1.0, 1.0, 0.01])
        self.assertEqual(forward, backward)

    def test_each_leg_pays_its_own_fee_rate(self):
        entry_fee = 0.0175 * 0.50 * 0.50
        forward = replay_pair(SELL_A, SELL_B, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1,
                              fee_rate_a=0.0175, fee_rate_b=0.0)
        self.assert_row(forward[(None, HOLD, SOLD)], [1.0, 1.0, 0.0, -0.50 - entry_fee])
        self.assert_row(forward[(0.01, THROUGH, SOLD)], [1.0, 1.0, 1.0, 0.01 - entry_fee])     # leg B's exit is fee-free
        backward = replay_pair(SELL_B, SELL_A, WINDOW_B, WINDOW_A, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1,
                               fee_rate_a=0.0, fee_rate_b=0.0175)
        self.assertEqual(forward, backward)

    def test_returns_a_plain_dict(self):
        cells = replay_pair(SELL_A, SELL_B, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        self.assertIs(type(cells), dict)


class GateTests(_RowCase):
    def test_a_print_on_the_wrong_side_of_fair_is_not_an_entry(self):
        tape_b = [_print(-1.0, True, 0.50)]
        for print_ in (_print(0.0, True, 0.40), _print(0.0, False, 0.60)):     # maker sold 10c cheap / bought 10c dear
            with self.subTest(print_=print_):
                cells = replay_pair([_print(-2.0, True, 0.50), print_], tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.05)
                self.assertEqual(cells, {})

    def test_gate_tolerates_binary_residue_at_the_boundary(self):
        tape_a = [_print(-2.0, True, 0.50), _print(0.0, True, 0.57)]       # 0.57 - 0.50 is 0.06999999999999995 in binary
        tape_b = [_print(-1.0, True, 0.50)]
        self.assertIn((None, HOLD, SOLD), replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.07))

    def test_a_skipped_print_does_not_end_the_leg(self):
        tape_a = [_print(-3.0, True, 0.50), _print(0.0, True, 0.50), _print(1.0, True, 0.60)]   # inside the spread, then 10c over
        tape_b = [_print(-1.0, True, 0.50)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.05, lot=1.0)
        self.assert_row(cells[(None, HOLD, SOLD)], [1.0, 1.0, 0.0, -(1.0 - 0.60)])


class SizeAndFeeTests(_RowCase):
    def test_an_entry_smaller_than_the_lot_keeps_its_own_size(self):
        tape_b = [_print(-1.0, True, 0.55), _print(1.0, True, 0.52, contracts=5.0)]     # the exit print is bigger than the entry
        cells = replay_pair(SELL_A, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, delay=0.1)   # lot 100
        self.assert_row(cells[(0.01, THROUGH, SOLD)], [1.0, 1.0, 1.0, 0.01])
        self.assert_row(cells[(None, HOLD, SOLD)], [1.0, 1.0, 0.0, -0.50])

    def test_fee_quantum_rounds_each_fills_total_not_each_contract(self):
        tape_a = [_print(-2.0, True, 0.45, 2.0), _print(0.0, True, 0.50, 2.0)]
        tape_b = [_print(-1.0, True, 0.55, 2.0), _print(1.0, True, 0.52, 2.0)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=2.0, delay=0.1,
                            fee_rate_a=0.0175, fee_rate_b=0.0175, fee_quantum=0.01)
        # 2 x 0.4375 and 2 x 0.437325 cents each round up to one cent as one fill, not to a cent per contract.
        self.assert_row(cells[(None, HOLD, SOLD)], [1.0, 2.0, 0.0, -2 * 0.50 - 0.01])
        self.assert_row(cells[(0.01, THROUGH, SOLD)], [1.0, 2.0, 2.0, 2 * 0.01 - 0.01 - 0.01])

    def test_an_unfilled_exit_pays_no_exit_fee(self):
        tape_b = [_print(-1.0, True, 0.55), _print(1.0, True, 0.51)]       # only at the exit's level: through stays unfilled
        cells = replay_pair(SELL_A, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1,
                            fee_rate_a=0.0175, fee_rate_b=0.0175)
        self.assert_row(cells[(0.01, THROUGH, SOLD)], [1.0, 1.0, 0.0, -0.50 - 0.0175 * 0.50 * 0.50])


class ExitPriceTests(_RowCase):
    def test_an_exit_on_the_unit_interval_edge_is_left_out_despite_residue(self):
        tape_a = [_print(-2.0, True, 0.999), _print(0.0, False, 0.99)]     # fair_a 0.999: the maker buys at 0.99
        tape_b = [_print(-1.0, True, 0.001)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.005)
        self.assertIn((None, HOLD, BOUGHT), cells)
        self.assertNotIn((0.01, THROUGH, BOUGHT), cells)                   # other = 1 - 0.99 - 0.01 is 8.7e-18, not a price

    def test_a_threshold_left_out_does_not_drop_later_thresholds(self):
        cells = replay_pair(SELL_A, SELL_B, WINDOW_A, WINDOW_B, thresholds=(0.6, 0.01), half_spread=0.01, lot=1.0, delay=0.1)
        self.assertNotIn((0.6, THROUGH, SOLD), cells)                      # other = 1.1
        self.assert_row(cells[(0.01, THROUGH, SOLD)], [1.0, 1.0, 1.0, 0.01])


class ExitFillTests(_RowCase):
    def test_prints_on_the_other_side_before_the_fill_are_skipped(self):
        buy = replay_pair([_print(-2.0, True, 0.55), _print(0.0, False, 0.50)],
                          [_print(-1.0, True, 0.45), _print(0.5, True, 0.47), _print(1.0, False, 0.48)],
                          WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        self.assertEqual(buy[(0.01, THROUGH, BOUGHT)][2], 1.0)
        sell = replay_pair(SELL_A, [_print(-1.0, True, 0.55), _print(0.5, False, 0.53), _print(1.0, True, 0.52)],
                           WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
        self.assertEqual(sell[(0.01, THROUGH, SOLD)][2], 1.0)

    def test_exit_level_tolerates_binary_residue(self):
        cases = (   # (leg A tape, leg B tape, side): B prints exactly at the exit's decimal price, which binary misses slightly
            ([_print(-2.0, True, 0.60), _print(0.0, False, 0.57)], [_print(-1.0, True, 0.40), _print(1.0, False, 0.42)], BOUGHT),
            ([_print(-2.0, True, 0.56), _print(0.0, False, 0.53)], [_print(-1.0, True, 0.44), _print(1.0, False, 0.46)], BOUGHT),
            ([_print(-2.0, True, 0.50), _print(0.0, True, 0.55)], [_print(-1.0, True, 0.50), _print(1.0, True, 0.46)], SOLD),
            ([_print(-2.0, True, 0.50), _print(0.0, True, 0.57)], [_print(-1.0, True, 0.50), _print(1.0, True, 0.44)], SOLD),
        )
        for tape_a, tape_b, side in cases:
            with self.subTest(entry=tape_a[1].price, side=side):
                cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1)
                self.assertEqual(cells[(0.01, THROUGH, side)][2], 0.0)     # at the level, not through it
                self.assertEqual(cells[(0.01, TOUCH, side)][2], 1.0)

    def test_a_queue_longer_than_the_volume_at_the_level_fills_nothing(self):
        tape_b = [_print(-1.0, True, 0.55), _print(1.0, True, 0.51)]
        cells = replay_pair(SELL_A, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1, queues=(5.0,))
        self.assert_row(cells[(0.01, queue_rule(5.0), SOLD)], [1.0, 1.0, 0.0, -0.50])

    def test_a_trade_through_does_not_clear_the_queue(self):
        cells = replay_pair(SELL_A, SELL_B, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, lot=1.0, delay=0.1, queues=(0.5,))
        self.assertEqual(cells[(0.01, queue_rule(0.5), SOLD)][2], 1.0)


class FairTrackTests(_RowCase):
    def test_the_running_fair_value_follows_the_last_print_of_each_instant(self):
        tape_a = [_print(-2.0, True, 0.50), _print(0.0, True, 0.90), _print(0.0, True, 0.56), _print(1.0, True, 0.60),
                  _print(2.0, True, 0.56)]
        tape_b = [_print(-1.0, True, 0.50)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.05, lot=1.0)
        # After t = 0 leg A's latest price is 0.56, the sweep's last print, so fair_a at t = 1 is 0.56 / 1.06: 0.60 enters.
        # After t = 1 it is 0.60, so fair_a at t = 2 is 0.60 / 1.10 = 0.545: 0.56 stays inside the half spread.
        self.assert_row(cells[(None, HOLD, SOLD)], [3.0, 3.0, 0.0, -(1.0 - 0.90) - (1.0 - 0.56) - (1.0 - 0.60)])

    def test_prices_exactly_zero_and_one_are_accepted_and_clamped(self):
        tape_a = [_print(-2.0, True, 1.0), _print(0.0, False, 0.90)]
        tape_b = [_print(-1.0, True, 0.0)]
        cells = replay_pair(tape_a, tape_b, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.05, lot=1.0)
        # devig needs prices inside (0, 1); clamped, fair_a is 1 - 1e-9 and the maker's buy at 0.90 clears it by 0.1.
        self.assert_row(cells[(None, HOLD, BOUGHT)], [1.0, 1.0, 0.0, 1.0 - 0.90])


class MoreValidationTests(TestCase):
    def test_rejects_each_invalid_argument(self):
        for bad in (dict(half_spread=float("inf")), dict(thresholds=(0.0,)), dict(queues=(0.0,)), dict(queues=(-5.0,)),
                    dict(lot=0.0), dict(delay=-0.1), dict(fee_rate_a=-0.01), dict(fee_rate_b=-0.01), dict(fee_quantum=-0.0001)):
            with self.subTest(**{key: str(value) for key, value in bad.items()}), self.assertRaises(PairError):
                replay_pair([], [], WINDOW_A, WINDOW_B, **{"thresholds": (0.01,), "half_spread": 0.01, **bad})

    def test_rejects_malformed_prints_on_either_tape(self):
        seed = _print(-1.0, True, 0.5)
        for bad in (_print(0.0, True, 1.5), _print(0.0, True, -0.1), _print(0.0, True, 0.5, contracts=0.0),
                    _print(0.0, True, 0.5, contracts=float("inf")), _print(float("nan"), True, 0.5)):
            for tapes in (([seed, bad], [seed]), ([seed], [seed, bad])):
                with self.subTest(bad=bad, on_tape_b=len(tapes[1]) == 2), self.assertRaises(PairError):
                    replay_pair(*tapes, WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01)


class QueueNameTests(TestCase):
    def test_rejects_two_queues_that_would_share_one_rule_name(self):
        self.assertEqual(queue_rule(10.00001), queue_rule(10.000049))      # both print as one name
        with self.assertRaises(PairError):
            replay_pair([], [], WINDOW_A, WINDOW_B, thresholds=(0.01,), half_spread=0.01, queues=(10.00001, 10.000049))
