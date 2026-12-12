"""Offline checks of the round-trip study (synthetic tapes and a fake reader)."""

import contextlib
import csv
from datetime import datetime, timezone
import inspect
import io
import json
import math
from pathlib import Path
import random
import sys
import tempfile
from unittest import TestCase, mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from taker_flow import FlowError, Print, read_prints  # noqa: E402
import round_trips  # noqa: E402
from round_trips import (  # noqa: E402
    BOUGHT, EARLY, HOLD, LAST, LATE, LEAST_WINDOWS, MARK_SIDES, MIDDLE, SOLD, TAIL, THROUGH, TOUCH, TripError, Window, book_top,
    break_even_completion, charged_fee, choose_windows, crossings, depth_summary, event_ticker, exit_order, fetch_tapes, list_settled, listed_windows,
    main, maker_account, maker_fee, no_edge_completion, pair_net, queue_rule, read_depth, read_windows, replay, report, required_completion,
    sample_depth, smallest_threshold, tapes, terms, trip_value,
)

# Columns of a replay cell: entries, contracts, no-edge contracts, then (filled, result) at 1 s, 5 s, 30 s and the
# close, then what the same contracts were worth with no exit at those four times.
FILLED, RESULT, HELD = (3, 5, 7, 9), (4, 6, 8, 10), (11, 12, 13, 14)
TIMES = ("1s", "5s", "30s", "close")


def resampled(tops, bottoms, resamples, seed=0):
    """What the report takes its intervals from, written out: ratios of sums in cents over whole rows drawn with replacement, sorted."""
    count = len(tops)
    rng = random.Random(seed * 1_000_003 + count)
    return sorted(100 * sum(tops[index] for index in draw) / sum(bottoms[index] for index in draw)
                  for draw in (rng.choices(range(count), k=count) for _ in range(resamples)))


def percentile_interval(tops, bottoms, resamples, seed=0):
    """The report's interval: the 2.5th and 97.5th percentile of the resampled ratios, at rounded positions."""
    values = resampled(tops, bottoms, resamples, seed)
    return values[round(0.025 * (resamples - 1))], values[round(0.975 * (resamples - 1))]


def pr(seconds, yes, contracts, price, ticker="M"):
    return Print(0, float(seconds), ticker, yes, float(contracts), float(price))


def reach_probability(start, target):
    """Chance that a fair +/-1 walk on 0..target reaches ``target`` before 0, by relaxation."""
    chance = [0.0] * target + [1.0]
    for _ in range(40_000):
        for level in range(1, target):
            chance[level] = (chance[level - 1] + chance[level + 1]) / 2
    return chance[start]


class ArithmeticTests(TestCase):
    def test_pair_keeps_the_gap_minus_both_maker_fees(self):
        self.assertAlmostEqual(maker_fee(0.5, 0.0175), 0.004375)
        self.assertAlmostEqual(pair_net(0.50, 0.51), 0.01)
        self.assertAlmostEqual(pair_net(0.50, 0.51, 0.0175), 0.01 - 0.004375 - 0.0175 * 0.51 * 0.49)
        self.assertLess(pair_net(0.50, 0.51, 0.035), 0)
        self.assertAlmostEqual(pair_net(0.10, 0.11, 0.0175), 0.01 - 0.0175 * 0.09 - 0.0175 * 0.11 * 0.89)
        for bad in ((1.2, 0.0), (0.5, -0.1), (float("nan"), 0.0)):
            with self.assertRaises(TripError):
                maker_fee(*bad)

    def test_smallest_threshold_counts_whole_ticks(self):
        self.assertAlmostEqual(smallest_threshold(0.50, 0.0), 0.01)
        self.assertAlmostEqual(smallest_threshold(0.50, 0.0175), 0.01)
        self.assertAlmostEqual(smallest_threshold(0.50, 0.035), 0.02)
        self.assertAlmostEqual(smallest_threshold(0.50, 0.0175, keep=0.005), 0.02)
        self.assertAlmostEqual(smallest_threshold(0.95, 0.0175, tick=0.001), 0.002)
        self.assertIsNone(smallest_threshold(0.995, 0.0))
        with self.assertRaises(TripError):
            smallest_threshold(0.5, 0.0, tick=0.0)

    def test_no_edge_completion_is_the_fair_walk_hitting_chance(self):
        self.assertAlmostEqual(no_edge_completion(0.50, 0.01), 50 / 51)
        self.assertAlmostEqual(no_edge_completion(0.20, 0.05), reach_probability(20, 25), places=9)
        # After a sale the walk has to fall: mirror the price.
        self.assertAlmostEqual(no_edge_completion(0.20, 0.05, bought=False), reach_probability(80, 85), places=9)
        self.assertAlmostEqual(no_edge_completion(0.20, 0.05, bought=False), 0.80 / 0.85)
        # Completing exactly that often and settling the rest at zero earns nothing.
        chance = no_edge_completion(0.20, 0.05)
        self.assertAlmostEqual(chance * 0.05 - (1 - chance) * 0.20, 0.0)
        for bad in ((0.0, 0.01, True), (0.5, 0.0, True), (0.98, 0.02, True), (0.02, 0.02, False), (0.5, 0.01, True, -0.001)):
            with self.assertRaises(TripError):
                no_edge_completion(*bad)

    def test_a_fair_price_that_jumps_reaches_the_exit_less_often(self):
        # A fair walk that falls one step with chance 2/3 and rises two with chance 1/3, from 20 until it is at 0 or
        # at 25 or beyond: it stops at 25 or at 26. Chances of each by relaxation.
        stops = {}
        for stop in (25, 26):
            chance = [0.0] * 27
            chance[stop] = 1.0
            for _ in range(20_000):
                for level in range(1, 25):
                    chance[level] = (2 * chance[level - 1] + chance[level + 2]) / 3
            stops[stop] = chance[20]
        reached = stops[25] + stops[26]
        overshoot = stops[26] / reached                 # steps beyond 25, per time it gets there
        self.assertGreater(overshoot, 0.3)
        self.assertAlmostEqual(no_edge_completion(0.20, 0.05, overshoot=overshoot / 100), reached, places=9)
        self.assertLess(reached, no_edge_completion(0.20, 0.05) - 0.01)
        self.assertAlmostEqual(no_edge_completion(0.80, 0.05, bought=False, overshoot=overshoot / 100), reached, places=9)

    def test_trip_value_is_entry_edge_plus_exit_edge_times_completion(self):
        chance, value = trip_value(0.50, 0.0, 0.0, 0.01)
        self.assertAlmostEqual(chance, 50 / 51)
        self.assertAlmostEqual(value, 0.0)
        # Half-cent grid: fair 100, bought at 99, exit rests at 105 and fills once fair reaches 104.
        chance, value = trip_value(0.50, 0.005, 0.005, 0.03)
        walk = reach_probability(100, 104)
        self.assertAlmostEqual(chance, walk, places=9)
        self.assertAlmostEqual(value, walk * 0.03 - (1 - walk) * 0.495, places=9)
        self.assertAlmostEqual(value, 0.005 + 0.005 * chance)
        # A wider threshold lowers the chance of collecting the exit edge and adds nothing.
        self.assertLess(trip_value(0.50, 0.005, 0.005, 0.06)[1], value)
        # An exit already inside what takers pay fills at once and earns the threshold.
        self.assertEqual(trip_value(0.50, 0.005, 0.005, 0.01), (1.0, 0.01))
        for bad in ((0.5, -0.01, 0.0, 0.01), (0.5, 0.0, 0.0, 0.0), (0.5, 0.6, 0.0, 0.01), (0.5, 0.0, 0.0, 0.6)):
            with self.assertRaises(TripError):
                trip_value(*bad)

    def test_break_even_completion_and_terms(self):
        self.assertAlmostEqual(break_even_completion(0.01, 0.05), 5 / 6)
        self.assertAlmostEqual(break_even_completion(0.01, 0.05, cost=0.002), 0.052 / 0.06)
        self.assertEqual(break_even_completion(0.01, 0.05, cost=0.5), 1.0)
        with self.assertRaises(TripError):
            break_even_completion(0.0, 0.05)
        table = terms()
        self.assertEqual(table["pair_net_cents"]["quadratic"]["0.01"]["0.50"], 1.0)
        self.assertAlmostEqual(table["pair_net_cents"]["quadratic_with_maker_fees"]["0.01"]["0.50"], 0.1252)
        self.assertLess(table["pair_net_cents"]["quadratic_with_combo_maker_fees"]["0.01"]["0.50"], 0)
        self.assertAlmostEqual(table["no_edge_completion"]["0.01"]["0.50"], 0.9804)
        self.assertAlmostEqual(table["break_even_completion"]["lose_0.50"], 0.9804)
        self.assertEqual(table["completion_for_0.31_cents"], {"traded_out": {"lose_0.02": 0.8733, "lose_0.05": 0.9367, "lose_0.10": 0.9655},
                                                               "settles_from_0.50": 0.9925})

    def test_required_completion_counts_fills_per_trip(self):
        # Traded out: every trip is two fills. 94 of 100 one-cent trips, 6 losing five cents, over 200 contracts.
        rate = required_completion(0.01, 0.05, 0.0031)
        self.assertAlmostEqual((rate * 0.01 - (1 - rate) * 0.05) / 2, 0.0031)
        # Left to settle: a failed trip is one fill, so the result is spread over 1 + rate fills.
        rate = required_completion(0.01, 0.50, 0.0031, settles=True)
        self.assertAlmostEqual((rate * 0.01 - (1 - rate) * 0.50) / (1 + rate), 0.0031)
        for settles in (False, True):
            self.assertAlmostEqual(required_completion(0.01, 0.05, settles=settles), break_even_completion(0.01, 0.05))
        self.assertIsNone(required_completion(0.01, 0.05, 0.006))                      # more than half the threshold per contract
        self.assertIsNone(required_completion(0.01, 0.05, 0.006, settles=True))
        self.assertIsNone(required_completion(0.01, 0.00, 0.02, settles=True))
        self.assertIsNone(required_completion(0.01, 0.00, 0.01, settles=True))        # nothing left to divide by
        self.assertAlmostEqual(required_completion(0.01, 0.0, 0.005), 1.0)
        for bad in ((0.0, 0.05, 0.0), (0.01, -0.01, 0.0), (0.01, 0.05, -0.001), (0.01, float("inf"), 0.0)):
            with self.assertRaises(TripError):
                required_completion(*bad)

    def test_exit_order_is_a_floor_under_the_fair_value_quote(self):
        self.assertEqual(exit_order(0.50, True, 0.01), {"yes_price": 0.51, "bid_side": "no", "bid_price": 0.49, "basis": "threshold", "locks": 0.01})
        self.assertEqual(exit_order(0.50, False, 0.01),
                         {"yes_price": 0.49, "bid_side": "yes", "bid_price": 0.49, "basis": "threshold", "locks": 0.01})
        # Fair value above the floor: ask what a fresh quote would, rounded up to the tick.
        self.assertEqual(exit_order(0.50, True, 0.01, fair=0.53, edge=0.005),
                         {"yes_price": 0.54, "bid_side": "no", "bid_price": 0.46, "basis": "fair", "locks": 0.04})
        self.assertEqual(exit_order(0.50, False, 0.01, fair=0.47, edge=0.005)["yes_price"], 0.46)
        # A fair-value quote exactly on the floor leaves the floor in charge.
        self.assertEqual(exit_order(0.50, True, 0.01, fair=0.505, edge=0.005)["basis"], "threshold")
        # Fair value below the entry: the floor holds until the release distance is passed.
        self.assertEqual(exit_order(0.50, True, 0.01, fair=0.45, edge=0.005)["yes_price"], 0.51)
        self.assertEqual(exit_order(0.50, True, 0.01, fair=0.47, edge=0.005, release=0.03)["basis"], "threshold")
        self.assertEqual(exit_order(0.50, True, 0.01, fair=0.45, edge=0.005, release=0.03),
                         {"yes_price": 0.46, "bid_side": "no", "bid_price": 0.54, "basis": "released", "locks": -0.04})
        self.assertEqual(exit_order(0.50, False, 0.01, fair=0.56, edge=0.005, release=0.03),
                         {"yes_price": 0.55, "bid_side": "yes", "bid_price": 0.55, "basis": "released", "locks": -0.05})
        # Sums that binary fractions put a hair off the grid land on their own tick: 0.13 + 0.01 is just above 14 ticks,
        # 0.06 - 0.01 just below 5, and 57 ticks of 0.01 are not exactly 0.57.
        self.assertEqual(exit_order(0.13, True, 0.01)["yes_price"], 0.14)
        self.assertEqual(exit_order(0.06, False, 0.01)["yes_price"], 0.05)
        self.assertEqual(exit_order(0.56, True, 0.01), {"yes_price": 0.57, "bid_side": "no", "bid_price": 0.43, "basis": "threshold", "locks": 0.01})
        # Tapered grid near the ends, and no price left inside (0, 1).
        self.assertEqual(exit_order(0.985, True, 0.002, tick=0.001)["yes_price"], 0.987)
        self.assertIsNone(exit_order(0.985, True, 0.01))
        self.assertIsNone(exit_order(0.015, False, 0.01))
        for bad in ({"entry": 0.0}, {"threshold": 0.0}, {"edge": -0.01}, {"tick": 0.0}, {"fair": 1.5}, {"release": 0.03},
                    {"fair": 0.5, "release": -1.0}):
            with self.assertRaises(TripError):
                exit_order(**{"entry": 0.5, "bought": True, "threshold": 0.01, **bad})


class AccountTests(TestCase):
    TAPE = [pr(0, False, 10, 0.50),      # maker buys 10 at 50
            pr(1, False, 5, 0.48),       # maker buys 5 at 48
            pr(2, True, 8, 0.51),        # maker sells 8
            pr(30, True, 12, 0.47)]      # maker sells 12: 7 close the rest, 5 open a short

    def test_newest_first_pairs_quick_round_trips(self):
        account = maker_account(self.TAPE, 1.0)
        # 8 sold at 51: 5 against the 48 lot, 3 against the 50 lot. Then 7 sold at 47 against the 50 lot.
        self.assertAlmostEqual(account["margin"], 5 * 0.03 + 3 * 0.01 + 7 * -0.03)
        self.assertEqual((account["contracts"], account["paired"], account["open"]), (35.0, 15.0, 5.0))
        self.assertAlmostEqual(account["open_result"], 5 * (0.47 - 1.0))
        self.assertEqual(account["paired_within"], {"1s": 5.0, "10s": 8.0, "60s": 15.0})

    def test_fees_are_reported_apart_from_the_result(self):
        free, charged = maker_account(self.TAPE, 1.0), maker_account(self.TAPE, 1.0, fee_rate=0.0175)
        self.assertEqual(free["fees"], 0.0)
        self.assertAlmostEqual(charged["fees"], sum(item.contracts * 0.0175 * item.price * (1 - item.price) for item in self.TAPE))
        self.assertEqual({key: value for key, value in charged.items() if key != "fees"},
                         {key: value for key, value in free.items() if key != "fees"})

    def test_oldest_first_moves_result_between_the_parts_only(self):
        first, last = maker_account(self.TAPE, 1.0, oldest_first=True), maker_account(self.TAPE, 1.0)
        # 8 sold at 51 against the 50 lot; 12 sold at 47: 2 against 50, 5 against 48, 5 open.
        self.assertAlmostEqual(first["margin"], 8 * 0.01 + 2 * -0.03 + 5 * -0.01)
        self.assertEqual(first["paired_within"], {"1s": 0.0, "10s": 8.0, "60s": 15.0})
        self.assertAlmostEqual(first["margin"] + first["open_result"], last["margin"] + last["open_result"])

    def test_pairs_are_counted_by_how_long_the_contract_was_held(self):
        # One lot bought at time 0 is sold off after exactly 1, 10 and 60 seconds, and the last contract after 60.5.
        tape = [pr(0, False, 4, 0.50), pr(1, True, 1, 0.51), pr(10, True, 1, 0.51), pr(60, True, 1, 0.51), pr(60.5, True, 1, 0.51)]
        self.assertEqual(maker_account(tape, 0.0)["paired_within"], {"1s": 1.0, "10s": 2.0, "60s": 3.0})

    def test_total_is_minus_the_takers_result(self):
        rng = random.Random(7)
        tape = [pr(index, rng.random() < 0.5, rng.randrange(1, 4000) / 100, rng.randrange(1, 1000) / 1000) for index in range(400)]
        for settlement in (0.0, 1.0):
            direct = sum(item.contracts * ((item.price - settlement) if item.yes else (settlement - item.price)) for item in tape)
            for oldest in (False, True):
                account = maker_account(tape, settlement, oldest_first=oldest)
                self.assertAlmostEqual(account["margin"] + account["open_result"], direct, places=6)
                self.assertAlmostEqual(2 * account["paired"] + account["open"], account["contracts"], places=6)

    def test_grids_finer_than_published_are_refused(self):
        with self.assertRaises(TripError):
            maker_account([pr(0, True, 1, 0.12345)], 1.0)
        with self.assertRaises(TripError):
            maker_account([pr(0, True, 1.005, 0.5)], 1.0)
        # A value that is not a number at all is refused the same way, not with an error from the rounding.
        for price, settlement in ((float("inf"), 1.0), (float("nan"), 1.0), (0.5, float("inf")), (0.5, float("nan"))):
            with self.assertRaisesRegex(TripError, "is not on the published grid"):
                maker_account([pr(0, True, 1, price)], settlement)


class ReplayTests(TestCase):
    WINDOW = Window("KXTEST15M", 1000.0, 1.0)
    TAPE = [pr(0.0, False, 10, 0.50),     # maker buys 10 at 50: exit is a sale at 51
            pr(0.1, True, 4, 0.51),       # before the exit rests (delay 0.25): never counts for it
            pr(1.0, True, 3, 0.51),       # at the exit price: touch, or a queue shorter than 3
            pr(2.0, True, 5, 0.52),       # above it: every rule
            pr(10.0, True, 20, 0.55),
            pr(20.0, False, 2, 0.53)]     # maker buys 2 at 53: fills resting buys above 53

    def cell(self, cells, rule, side, threshold=0.01, band=MIDDLE, bucket=EARLY):
        return cells[(threshold, rule, side, band, bucket)]

    def check(self, cell, head, filled, results):
        for got, want in zip(cell[:3], head):
            self.assertAlmostEqual(got, want)
        self.assertEqual([cell[index] for index in FILLED], list(filled))
        for index, want in zip(RESULT, results):
            self.assertAlmostEqual(cell[index], want)

    def test_exit_fills_and_marks_under_each_rule(self):
        cells = replay(self.TAPE, self.WINDOW, (0.01,), queues=(2, 5))
        bought = (2, 12, 10 * 0.50 / 0.51 + 2 * 0.53 / 0.54)
        # The 10 bought at 50 are marked at 51, 52 and 53 after 1, 5 and 30 seconds; the 2 bought at 53 only settle.
        self.check(self.cell(cells, THROUGH, BOUGHT), bought, (0, 5, 10, 10), (10 * 0.01, 5 * 0.01 + 5 * 0.02, 0.10, 0.10 + 2 * 0.47))
        self.check(self.cell(cells, queue_rule(5), BOUGHT), bought, (0, 5, 10, 10), (0.10, 0.15, 0.10, 1.04))
        self.check(self.cell(cells, queue_rule(2), BOUGHT), bought, (1, 6, 10, 10), (0.10, 6 * 0.01 + 4 * 0.02, 0.10, 1.04))
        self.check(self.cell(cells, TOUCH, BOUGHT), bought, (3, 8, 10, 10), (0.10, 8 * 0.01 + 2 * 0.02, 0.10, 1.04))
        self.check(self.cell(cells, HOLD, BOUGHT, threshold=None), (2, 12, 0), (0, 0, 0, 0), (0.10, 0.20, 0.30, 10 * 0.50 + 2 * 0.47))
        # Every rule also carries what its contracts were worth with no exit.
        for rule, threshold in ((THROUGH, 0.01), (queue_rule(2), 0.01), (TOUCH, 0.01), (HOLD, None)):
            for index, want in zip(HELD, (0.10, 0.20, 0.30, 10 * 0.50 + 2 * 0.47)):
                self.assertAlmostEqual(self.cell(cells, rule, BOUGHT, threshold=threshold)[index], want)
        # Sales at 51, 51, 52 and 55 rest buys at 50, 50, 51 and 54; only the last is reached, by the 2 that takers sold at 53.
        sold = (4, 32, 4 * 0.49 / 0.50 + 3 * 0.49 / 0.50 + 5 * 0.48 / 0.49 + 20 * 0.45 / 0.46)
        results = (-0.03, -0.04 - 0.03, -0.08 - 0.06 - 0.05 + 2 * 0.01 + 18 * 0.02, -1.96 - 1.47 - 2.40 + 2 * 0.01 - 18 * 0.45)
        for rule in (THROUGH, queue_rule(5), queue_rule(2), TOUCH):
            self.check(self.cell(cells, rule, SOLD), sold, (0, 0, 2, 2), results)
        self.check(self.cell(cells, HOLD, SOLD, threshold=None), (4, 32, 0), (0, 0, 0, 0), (-0.03, -0.07, -0.19 + 20 * 0.02, -5.83 - 20 * 0.45))
        self.assertEqual(sorted({key[1] for key in cells}), sorted([HOLD, THROUGH, TOUCH, "queue_2", "queue_5"]))

    def test_touch_needs_the_exit_price_itself(self):
        tape = [pr(0, True, 5, 0.40), pr(5, False, 9, 0.39)]      # sale at 40 rests a buy at 39; takers sell at 39
        cells = replay(tape, self.WINDOW, (0.01,), queues=(4,))
        self.assertEqual([self.cell(cells, rule, SOLD)[FILLED[3]] for rule in (THROUGH, queue_rule(4), TOUCH)], [0, 5, 5])
        self.assertAlmostEqual(self.cell(cells, THROUGH, SOLD)[RESULT[3]], 5 * (0.40 - 1.0))
        self.assertAlmostEqual(self.cell(cells, TOUCH, SOLD)[RESULT[3]], 5 * 0.01)
        # Four ahead of it: the first four of the nine sold at 39 go to the queue.
        self.assertEqual(self.cell(replay(tape, self.WINDOW, (0.01,), queues=(6,)), queue_rule(6), SOLD)[FILLED[3]], 3)

    def test_lot_caps_the_entry_and_partial_fills_count(self):
        cells = replay(self.TAPE[:4], self.WINDOW, (0.01,), lot=6)
        self.check(self.cell(cells, THROUGH, BOUGHT), (1, 6, 6 * 0.50 / 0.51), (0, 5, 5, 5), (0.06, 0.07, 0.07, 5 * 0.01 + 1 * 0.50))

    def test_delay_decides_what_counts(self):
        without = replay(self.TAPE, self.WINDOW, (0.01,), delay=0.0)
        self.assertEqual(self.cell(without, TOUCH, BOUGHT)[FILLED[0]], 7)      # the print at 0.1 s now counts
        tied = replay([pr(0, False, 1, 0.5), pr(0, True, 1, 0.6)], self.WINDOW, (0.01,), delay=0.0)
        self.assertEqual(self.cell(tied, TOUCH, BOUGHT)[FILLED[3]], 0)         # the same instant never fills

    def test_open_contracts_settle_once_the_market_has_closed(self):
        # Bought 20 seconds before the close: the 30-second value is the settlement, the earlier ones the last print.
        tape = [pr(980, False, 4, 0.60), pr(982, True, 1, 0.58)]
        cells = replay(tape, self.WINDOW, (0.05,))
        hold = cells[(None, HOLD, BOUGHT, MIDDLE, LAST)]
        for index, want in zip(RESULT, (0.0, 4 * -0.02, 4 * 0.40, 4 * 0.40)):
            self.assertAlmostEqual(hold[index], want)

    def test_bands_buckets_and_unreachable_exits(self):
        tape = [pr(100, False, 1, 0.05), pr(800, False, 1, 0.50), pr(950, False, 1, 0.995), pr(960, True, 1, 0.004)]
        cells = replay(tape, self.WINDOW, (0.01, 0.002))
        self.assertEqual(self.cell(cells, TOUCH, BOUGHT, band=TAIL, bucket=EARLY)[0], 1)
        self.assertEqual(self.cell(cells, TOUCH, BOUGHT, bucket=LATE)[0], 1)
        # At 99.5 a one-cent exit lies above 1 and is left out; a 0.2-cent exit is kept, and the entry is still valued.
        self.assertNotIn((0.01, TOUCH, BOUGHT, TAIL, LAST), cells)
        self.assertEqual(self.cell(cells, TOUCH, BOUGHT, threshold=0.002, band=TAIL, bucket=LAST)[0], 1)
        self.assertNotIn((0.01, TOUCH, SOLD, TAIL, LAST), cells)
        self.assertEqual(self.cell(cells, TOUCH, SOLD, threshold=0.002, band=TAIL, bucket=LAST)[0], 1)
        self.assertEqual(cells[(None, HOLD, BOUGHT, TAIL, LAST)][0], 1)
        firsts = crossings(tape, self.WINDOW, (0.01, 0.002))
        self.assertEqual(sorted(key for key in firsts if key[2:4] == (TAIL, LAST)),
                         [(0.002, BOUGHT, TAIL, LAST, 0.995), (0.002, SOLD, TAIL, LAST, 0.004)])
        # An exit exactly at 0 or at 1 is no exit either.
        ends = [pr(100, False, 1, 0.99), pr(101, True, 1, 0.01)]
        self.assertEqual(crossings(ends, self.WINDOW, (0.01,)), {})
        self.assertEqual({key[1] for key in replay(ends, self.WINDOW, (0.01,))}, {HOLD})
        for bad in ({"thresholds": ()}, {"thresholds": (0.0,)}, {"thresholds": (0.01,), "lot": 0}, {"thresholds": (0.01,), "delay": -1},
                    {"thresholds": (0.01,), "queues": (0,)}, {"thresholds": (0.01,), "horizons": (0.0,)},
                    {"thresholds": (0.01, 0.01)}, {"thresholds": (0.01,), "queues": (5, 5)}, {"thresholds": (0.01,), "marks": "mid"},
                    {"thresholds": (0.01,), "delay": float("inf")}, {"thresholds": (0.01,), "lot": float("inf")}):
            with self.assertRaises(TripError):
                replay(tape, self.WINDOW, **bad)
        for bad in ({"thresholds": ()}, {"thresholds": (0.01, 0.01)}, {"thresholds": (0.01,), "lot": 0}, {"thresholds": (0.01,), "delay": -1},
                    {"thresholds": (0.01,), "delay": float("inf")}, {"thresholds": (0.01,), "lot": float("inf")}):
            with self.assertRaises(TripError):
                crossings(tape, self.WINDOW, **bad)
        # A tape out of time order would be replayed against the wrong later prints.
        for measure in (replay, crossings):
            with self.assertRaises(TripError):
                measure(tape[::-1], self.WINDOW, (0.01,))

    def test_bands_and_buckets_at_their_edges(self):
        # 10 and 90 cents belong to the middle; 300 seconds left is no longer early and 60 no longer late.
        # The time that counts is the entry's: the two entries just before an edge are less than the delay away from it.
        tape = [pr(699.9, False, 1, 0.10), pr(700, False, 1, 0.099), pr(700, True, 1, 0.90), pr(700, True, 1, 0.901),
                pr(939.9, False, 1, 0.50), pr(940, False, 1, 0.50)]
        cells = replay(tape, self.WINDOW, (0.002,))
        count = lambda side, band, bucket: cells.get((None, HOLD, side, band, bucket), [0])[0]  # noqa: E731
        self.assertEqual((count(BOUGHT, MIDDLE, EARLY), count(BOUGHT, TAIL, LATE), count(SOLD, MIDDLE, LATE), count(SOLD, TAIL, LATE)), (1, 1, 1, 1))
        self.assertEqual((count(BOUGHT, MIDDLE, LATE), count(BOUGHT, MIDDLE, LAST)), (1, 1))
        self.assertEqual(sum(cell[0] for key, cell in cells.items() if key[1] == HOLD), 6)
        firsts = crossings(tape, self.WINDOW, (0.002,))
        self.assertEqual(sorted(key[1:] for key in firsts),
                         sorted([(BOUGHT, MIDDLE, EARLY, 0.10), (BOUGHT, TAIL, LATE, 0.099), (SOLD, MIDDLE, LATE, 0.90), (SOLD, TAIL, LATE, 0.901),
                                 (BOUGHT, MIDDLE, LATE, 0.50), (BOUGHT, MIDDLE, LAST, 0.50)]))

    def test_a_value_due_exactly_at_the_close_is_the_settlement(self):
        # Delay 0.25 and 30 seconds: bought 30.25 seconds before the close, the last value falls on the close itself.
        for seconds, due in ((969.75, True), (969.5, False)):
            cells = replay([pr(seconds, False, 2, 0.60), pr(seconds + 1, True, 1, 0.58)], self.WINDOW, (0.05,))
            self.assertAlmostEqual(cells[(None, HOLD, BOUGHT, MIDDLE, LAST)][RESULT[2]], 2 * (0.40 if due else -0.02))

    def test_marks_between_the_two_sides(self):
        cells = replay(self.TAPE, self.WINDOW, (0.01,), marks=MARK_SIDES)
        # The 10 bought at 50: takers last sold at 50 and bought at 51, then 52, then 55 against a sale at 53.
        # The 2 bought at 53 stand between that 53 and the 55 before it.
        hold = self.cell(cells, HOLD, BOUGHT, threshold=None)
        for index, want in zip(RESULT, (10 * 0.005 + 2 * 0.01, 10 * 0.01 + 2 * 0.01, 10 * 0.04 + 2 * 0.01, 10 * 0.50 + 2 * 0.47)):
            self.assertAlmostEqual(hold[index], want)
        self.check(self.cell(cells, TOUCH, BOUGHT), (2, 12, 10 * 0.50 / 0.51 + 2 * 0.53 / 0.54), (3, 8, 10, 10),
                   (3 * 0.01 + 7 * 0.005 + 0.02, 8 * 0.01 + 2 * 0.01 + 0.02, 10 * 0.01 + 0.02, 10 * 0.01 + 2 * 0.47))
        # Sold 4 and 3 at 51, 5 at 52 and 20 at 55, marked at 50.5, 51, 52.5 (after the 55 traded) and 54.
        sold = self.cell(cells, HOLD, SOLD, threshold=None)
        for index, want in zip(RESULT, (4 * 0.005 + 0 + 5 * 0.01 + 20 * 0.025, 0 + 0 + 5 * 0.01 + 20 * 0.025,
                                        -4 * 0.03 - 3 * 0.03 - 5 * 0.02 + 20 * 0.01, -5.83 - 20 * 0.45)):
            self.assertAlmostEqual(sold[index], want)
        # Fills, and values at settlement, do not depend on the marks.
        last = replay(self.TAPE, self.WINDOW, (0.01,))
        self.assertEqual(sorted(cells, key=repr), sorted(last, key=repr))
        for key, cell in cells.items():
            for index in (0, 1, 2) + FILLED + (RESULT[3], HELD[3]):
                self.assertEqual(cell[index], last[key][index])
        # Until both kinds of taker have traded there is only the last print to go by.
        one_sided = [pr(0, False, 1, 0.50), pr(1, False, 1, 0.48), pr(40, False, 1, 0.45)]
        self.assertEqual(replay(one_sided, self.WINDOW, (0.01,), marks=MARK_SIDES), replay(one_sided, self.WINDOW, (0.01,)))

    def test_prices_are_read_to_the_fourth_decimal(self):
        # Takers sold at 50.01 and bought at 50.02: halfway is 50.015, which is not a price on the grid.
        tape = [pr(0, False, 1, 0.5001), pr(0.5, True, 1, 0.5002)]
        cells = replay(tape, self.WINDOW, (0.01,), marks=MARK_SIDES)
        for side, held in ((BOUGHT, (0.00005, 0.00005, 0.00005, 0.4999)), (SOLD, (0.00005, 0.00005, 0.00005, -0.4998))):
            for index, want in zip(RESULT, held):
                self.assertAlmostEqual(cells[(None, HOLD, side, MIDDLE, EARLY)][index], want, places=9)
        last = replay(tape, self.WINDOW, (0.01,))
        self.assertAlmostEqual(last[(None, HOLD, BOUGHT, MIDDLE, EARLY)][RESULT[0]], 0.0001, places=9)
        self.assertAlmostEqual(last[(None, HOLD, SOLD, MIDDLE, EARLY)][RESULT[0]], 0.0, places=9)
        self.assertEqual(sorted(key[4] for key in crossings(tape, self.WINDOW, (0.01,))), [0.5001, 0.5002])
        # Off the grid by a tenth of a step, by almost half a step, from below, and by far less than any price moves.
        for bad in (0.50001, 0.500049, 0.49996, 0.5000000002):
            with self.assertRaises(TripError):
                replay([pr(0, False, 1, bad)], self.WINDOW, (0.01,))

    def test_replay_equals_a_print_by_print_recount(self):
        # Random tape on a one-cent grid with tied instants; every cell is recomputed by walking all later prints.
        rng = random.Random(5)
        level, tape = 50, []
        for seconds in sorted(rng.randrange(0, 7200) / 8 for _ in range(400)):
            level = min(97, max(3, level + rng.choice((-2, -1, -1, 0, 0, 1, 1, 2))))
            tape.append(pr(seconds, rng.random() < 0.5, rng.randrange(1, 30_000) / 100, level / 100))
        window = Window("S", 900.0, float(rng.random() < 0.5))
        thresholds, queues, lot, delay, horizons = (0.01, 0.03), (50.0, 500.0), 100.0, 0.25, (1.0, 5.0, 30.0)
        for marks in ("last", MARK_SIDES):
            expected = self.recount(tape, window, thresholds, queues, lot, delay, horizons, marks)
            cells = replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues, marks=marks)
            self.assertEqual(sorted(cells, key=repr), sorted(expected, key=repr))
            for key, want in expected.items():
                self.assertEqual(len(cells[key]), len(want))
                for got, value in zip(cells[key], want):
                    self.assertAlmostEqual(got, value, places=6, msg=key)
            self.assertGreater(len(expected), 40)

    def test_replay_with_a_maker_fee_equals_the_recount_and_none_changes_nothing(self):
        # Same kind of tape, now with fractional cents; the fee is paid on every entry contract and on every filled exit contract.
        rng = random.Random(11)
        level, tape = 5000, []
        for seconds in sorted(rng.randrange(0, 7200) / 8 for _ in range(300)):
            level = min(9700, max(300, level + rng.choice((-150, -100, -10, 0, 0, 10, 100, 150))))
            tape.append(pr(seconds, rng.random() < 0.5, rng.randrange(1, 30_000) / 100, level / 10_000))
        window = Window("S", 900.0, float(rng.random() < 0.5))
        thresholds, queues, lot, delay, horizons = (0.01, 0.03), (50.0, 500.0), 100.0, 0.25, (1.0, 5.0, 30.0)
        expected = self.recount(tape, window, thresholds, queues, lot, delay, horizons, "last", fee_rate=0.0175)
        cells = replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues, fee_rate=0.0175)
        self.assertEqual(sorted(cells, key=repr), sorted(expected, key=repr))
        for key, want in expected.items():
            for got, value in zip(cells[key], want):
                self.assertAlmostEqual(got, value, places=6, msg=key)
        free = replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues)
        self.assertEqual(replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues, fee_rate=0.0), free)
        # The fee lowers every result column and leaves the counts and fills alone.
        for key, cell in cells.items():
            self.assertEqual([cell[index] for index in (0, 1, 2, *FILLED)], [free[key][index] for index in (0, 1, 2, *FILLED)])
            for index in (*RESULT, *HELD):
                self.assertLess(cell[index], free[key][index] + 1e-12)

    def test_a_negative_or_unreadable_fee_rate_is_refused(self):
        for bad in (-0.01, float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises(TripError):
                replay(self.TAPE, self.WINDOW, (0.01,), fee_rate=bad)
            with self.subTest(bad=bad), self.assertRaises(TripError):
                maker_account(self.TAPE, 1.0, fee_rate=bad)
            with self.subTest(bad=bad), self.assertRaises(TripError):
                replay(self.TAPE, self.WINDOW, (0.01,), fee_rate=0.0175, fee_quantum=bad)
            with self.subTest(bad=bad), self.assertRaises(TripError):
                maker_account(self.TAPE, 1.0, fee_rate=0.0175, fee_quantum=bad)

    def test_a_fill_fee_is_rounded_up_to_its_quantum(self):
        # 0.0175 * 0.5 * 0.5 = $0.004375 a contract: one contract pays $0.0044 at a centicent and $0.01 at a cent.
        self.assertAlmostEqual(charged_fee(0.004375, 0.0001), 0.0044)
        self.assertAlmostEqual(charged_fee(0.004375, 0.01), 0.01)
        self.assertEqual(charged_fee(0.004375), 0.004375)
        self.assertEqual(charged_fee(0.0, 0.01), 0.0)
        # A fee that is already a whole number of quanta is not raised by binary rounding.
        for whole in (0.0044, 0.0003, 0.07, 1.23):
            with self.subTest(whole=whole):
                self.assertAlmostEqual(charged_fee(whole, 0.0001), whole)
        self.assertAlmostEqual(charged_fee(100 * 0.004375, 0.01), 0.44)
        # Computed fees land a hair above a whole number of quanta; the tolerance keeps them there.
        for raw, whole in ((1 * 0.0175 * 0.2 * 0.8, 0.0028), (100 * 0.0175 * 0.2 * 0.8, 0.28), (1 * 0.0175 * 0.4 * 0.6, 0.0042)):
            with self.subTest(raw=raw):
                self.assertAlmostEqual(charged_fee(raw, 0.0001), whole, places=12)

    def test_replay_rounds_each_fill_fee_up_and_a_zero_quantum_changes_nothing(self):
        # An exit that several prints fill by one valuation time is billed as one fill there (ADR-036 amendment).
        rng = random.Random(23)
        level, tape = 5000, []
        for seconds in sorted(rng.randrange(0, 7200) / 8 for _ in range(250)):
            level = min(9700, max(300, level + rng.choice((-150, -100, -10, 0, 0, 10, 100, 150))))
            tape.append(pr(seconds, rng.random() < 0.5, rng.choice((1, 2, 3, 7, 50, 120)) + rng.randrange(0, 100) / 100, level / 10_000))
        window = Window("S", 900.0, float(rng.random() < 0.5))
        thresholds, queues, lot, delay, horizons = (0.01, 0.03), (50.0, 500.0), 100.0, 0.25, (1.0, 5.0, 30.0)
        unrounded = replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues, fee_rate=0.0175)
        self.assertEqual(replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues, fee_rate=0.0175,
                                fee_quantum=0.0), unrounded)
        for quantum in (0.0001, 0.01):
            with self.subTest(quantum=quantum):
                expected = self.recount(tape, window, thresholds, queues, lot, delay, horizons, "last", fee_rate=0.0175, quantum=quantum)
                cells = replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues, fee_rate=0.0175,
                               fee_quantum=quantum)
                self.assertEqual(sorted(cells, key=repr), sorted(expected, key=repr))
                for key, want in expected.items():
                    for got, value in zip(cells[key], want):
                        self.assertAlmostEqual(got, value, places=6, msg=key)
                    # Rounding up only lowers results; counts and fills stay as they were.
                    self.assertEqual([cells[key][index] for index in (0, 1, 2, *FILLED)], [unrounded[key][index] for index in (0, 1, 2, *FILLED)])
                    for index in (*RESULT, *HELD):
                        self.assertLess(cells[key][index], unrounded[key][index] + 1e-12)
        # With no fee rate there is nothing to round.
        free = replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues)
        self.assertEqual(replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues, fee_quantum=0.01), free)

    def test_the_account_rounds_each_print_fee_up(self):
        free = maker_account(self.TAPE, 1.0, fee_rate=0.0175)
        self.assertEqual(maker_account(self.TAPE, 1.0, fee_rate=0.0175, fee_quantum=0.0), free)
        cent = maker_account(self.TAPE, 1.0, fee_rate=0.0175, fee_quantum=0.01)
        want = sum(charged_fee(item.contracts * 0.0175 * item.price * (1 - item.price), 0.01) for item in self.TAPE)
        self.assertAlmostEqual(cent["fees"], want)
        self.assertGreater(cent["fees"], free["fees"])
        self.assertEqual({key: value for key, value in cent.items() if key != "fees"}, {key: value for key, value in free.items() if key != "fees"})

    def recount(self, tape, window, thresholds, queues, lot, delay, horizons, marks, fee_rate=0.0, quantum=0.0):
        expected = {}
        fee = lambda price: fee_rate * price * (1 - price)  # noqa: E731
        bill = lambda raw: (math.ceil(raw / quantum - 1e-9) * quantum if quantum and raw else raw)  # noqa: E731
        for item in tape:
            bought, size = not item.yes, min(item.contracts, lot)
            sign = 1 if bought else -1
            left = window.close - item.seconds
            where = (BOUGHT if bought else SOLD, MIDDLE if 0.10 <= item.price <= 0.90 else TAIL, EARLY if left > 300 else LATE if left > 60 else LAST)
            states = []         # per valuation time: value of an open contract, prints that came while the exit rested
            for offset in [delay + horizon for horizon in horizons] + [float("inf")]:
                until = item.seconds + offset
                seen = [other for other in tape if other.seconds <= until]
                mark = seen[-1].price
                if marks == MARK_SIDES and {other.yes for other in seen} == {True, False}:
                    mark = sum([other.price for other in seen if other.yes == kind][-1] for kind in (True, False)) / 2
                if until >= window.close:
                    mark = window.settlement
                states.append((sign * (mark - item.price), [other for other in seen if other.seconds > item.seconds + delay]))
            hold = expected.setdefault((None, HOLD, *where), [0.0] * 15)
            hold[0] += 1
            hold[1] += size
            entry_fee = bill(size * fee(item.price))
            for position, (value, _) in enumerate(states):
                hold[RESULT[position]] += size * value - entry_fee
                hold[HELD[position]] += size * value - entry_fee
            for threshold in thresholds:
                level = round(item.price + sign * threshold, 4)
                if not 0 < level < 1:
                    continue
                room = item.price if bought else 1 - item.price
                for rule, ahead in ((THROUGH, None), (queue_rule(500), 500.0), (queue_rule(50), 50.0), (TOUCH, 0.0)):
                    cell = expected.setdefault((threshold, rule, *where), [0.0] * 15)
                    cell[0] += 1
                    cell[1] += size
                    cell[2] += size * room / (room + threshold)
                    for position, (value, resting) in enumerate(states):
                        takers = [other for other in resting if other.yes == bought]     # a resting sale meets takers who buy
                        through = sum(other.contracts for other in takers if sign * (round(other.price, 4) - level) > 1e-9)
                        at = sum(other.contracts for other in takers if abs(other.price - level) < 1e-9)
                        filled = min(size, through if ahead is None else through + max(0.0, at - ahead))
                        cell[FILLED[position]] += filled
                        cell[RESULT[position]] += filled * threshold - bill(filled * fee(level)) + (size - filled) * value - entry_fee
                        cell[HELD[position]] += size * value - entry_fee
        return expected

    def test_first_print_at_or_beyond_each_exit(self):
        firsts = crossings(self.TAPE, self.WINDOW, (0.01,))
        # Columns: entries, contracts, reached, first print beyond the price, overshoot, sold at the exit price, sold at that print's price.
        want = {
            # Bought 10 at 50: the first taker buy once the sale at 51 rests is at 51 itself. Bought 2 at 53: nothing follows.
            (BOUGHT, 0.50): (1, 10, 10, 0, 0.0, 10 * 0.01, 10 * 0.01),
            (BOUGHT, 0.53): (1, 2, 0, 0, 0.0, 2 * 0.47, 2 * 0.47),
            # Sold at 51 and 52: takers never sell that low again. Sold 20 at 55: the buy at 54 is met by a sale at 53.
            (SOLD, 0.51): (2, 7, 0, 0, 0.0, 7 * -0.49, 7 * -0.49),
            (SOLD, 0.52): (1, 5, 0, 0, 0.0, 5 * -0.48, 5 * -0.48),
            (SOLD, 0.55): (1, 20, 20, 20, 20 * 0.01, 20 * 0.01, 20 * 0.02),
        }
        self.assertEqual(sorted(firsts), sorted((0.01, side, MIDDLE, EARLY, price) for side, price in want))
        for (side, price), cell in want.items():
            for got, value in zip(firsts[(0.01, side, MIDDLE, EARLY, price)], cell):
                self.assertAlmostEqual(got, value, msg=(side, price))
        # A print that came before the exit rested does not count: with no delay the 53 is the first, two cents beyond.
        tape = [pr(0, False, 6, 0.50), pr(0.1, True, 1, 0.53), pr(1, True, 1, 0.51)]
        self.assertEqual(crossings(tape, self.WINDOW, (0.01,))[(0.01, BOUGHT, MIDDLE, EARLY, 0.50)][2:], [6, 0, 0.0, 0.06, 0.06])
        cell = crossings(tape, self.WINDOW, (0.01,), delay=0.0, lot=4)[(0.01, BOUGHT, MIDDLE, EARLY, 0.50)]
        for got, value in zip(cell, (1, 4, 4, 4, 4 * 0.02, 4 * 0.01, 4 * 0.03)):
            self.assertAlmostEqual(got, value)

    def test_crossings_equal_a_print_by_print_search(self):
        rng = random.Random(9)
        level, tape = 50, []
        for seconds in sorted(rng.randrange(0, 7200) / 8 for _ in range(500)):
            level = min(97, max(3, level + rng.choice((-3, -2, -1, -1, 0, 0, 1, 1, 2, 3))))
            tape.append(pr(seconds, rng.random() < 0.5, rng.randrange(1, 30_000) / 100, level / 100))
        window = Window("S", 900.0, float(rng.random() < 0.5))
        thresholds, lot, delay = (0.01, 0.03), 100.0, 0.25
        expected = {}
        for item in tape:
            bought, size = not item.yes, min(item.contracts, lot)
            sign = 1 if bought else -1
            left = window.close - item.seconds
            for threshold in thresholds:
                level = round(item.price + sign * threshold, 4)
                if not 0 < level < 1:
                    continue
                cell = expected.setdefault((threshold, BOUGHT if bought else SOLD, MIDDLE if 0.10 <= item.price <= 0.90 else TAIL,
                                            EARLY if left > 300 else LATE if left > 60 else LAST, item.price), [0.0] * 7)
                first = next((other for other in tape if other.seconds > item.seconds + delay and other.yes == bought
                              and sign * (other.price - level) > -1e-9), None)
                cell[0] += 1
                cell[1] += size
                if first is None:
                    cell[5] += size * sign * (window.settlement - item.price)
                    cell[6] += size * sign * (window.settlement - item.price)
                else:
                    over = sign * (first.price - level)
                    cell[2] += size
                    cell[3] += size * (over > 1e-9)
                    cell[4] += size * over
                    cell[5] += size * threshold
                    cell[6] += size * (threshold + over)
        firsts = crossings(tape, window, thresholds, lot=lot, delay=delay)
        self.assertEqual(sorted(firsts), sorted(expected))
        for key, want in expected.items():
            for got, value in zip(firsts[key], want):
                self.assertAlmostEqual(got, value, places=6, msg=key)
        self.assertGreater(sum(cell[3] for cell in firsts.values()), 0)
        self.assertGreater(sum(cell[1] - cell[2] for cell in firsts.values()), 0)
        # Reached contracts are the ones an exit at the front of its queue fills at least in part by the close.
        cells = replay(tape, window, thresholds, lot=lot, delay=delay)
        for threshold in thresholds:
            reached = sum(cell[2] for key, cell in firsts.items() if key[0] == threshold)
            filled = sum(cell[FILLED[3]] for key, cell in cells.items() if key[:2] == (threshold, TOUCH))
            self.assertLessEqual(filled, reached + 1e-9)

    def test_fairly_priced_tape_earns_nothing_at_the_touch(self):
        # Fair value walks in 5-cent steps from 50 until it settles; at every step one taker
        # buys and one sells at fair value, so maker fills carry no edge and no news.
        rng = random.Random(11)
        rules = (HOLD, THROUGH, queue_rule(1), TOUCH)
        totals = {rule: [0.0] * 15 for rule in rules}
        for _ in range(300):
            level, tape, clock = 10, [], 0.0
            while 0 < level < 20:
                tape += [pr(clock, True, 1, level / 20), pr(clock, False, 1, level / 20)]
                level += rng.choice((-1, 1))
                clock += 1.0
            for key, cell in replay(tape, Window("S", clock, level / 20), (0.05,), lot=1, delay=0.0, queues=(1,)).items():
                totals[key[1]] = [have + more for have, more in zip(totals[key[1]], cell)]
        contracts = totals[TOUCH][1]
        self.assertLess(contracts, totals[HOLD][1])      # entries at 5 and 95 have no five-cent exit inside (0, 1)
        # No exit, or an exit at the front of its queue: nothing is earned at any valuation time.
        for rule in (HOLD, TOUCH):
            for index in RESULT:
                self.assertLess(abs(totals[rule][index] / totals[rule][1]), 0.02, (rule, index))
        self.assertLess(abs(totals[TOUCH][FILLED[3]] / contracts - totals[TOUCH][2] / contracts), 0.03)
        # So the exit changes nothing against holding the same contracts, and the hold columns repeat the result.
        for result, held in zip(RESULT, HELD):
            self.assertLess(abs(totals[TOUCH][result] - totals[TOUCH][held]) / contracts, 0.02)
            self.assertEqual(totals[HOLD][result], totals[HOLD][held])
        # Behind one contract the fill needs a second print at the price; through needs the next level.
        for index in FILLED + RESULT:
            self.assertLessEqual(totals[THROUGH][index], totals[queue_rule(1)][index] + 1e-9)
            self.assertLessEqual(totals[queue_rule(1)][index], totals[TOUCH][index] + 1e-9)
        self.assertLess(totals[THROUGH][RESULT[3]] / contracts, totals[TOUCH][RESULT[3]] / contracts - 0.03)


class ReportTests(TestCase):
    def write(self, directory, markets):
        with open(directory / "windows.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(("ticker", "series", "close_ts", "open_time", "close_time", "result", "settlement_value_dollars", "prints", "pages"))
            for ticker, series, close, settlement, _ in markets:
                writer.writerow((ticker, series, close, "", "", "yes" if settlement else "no", f"{settlement:.4f}", 0, 1))
        with open(directory / "trades.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(("slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price", "trade_id"))
            number = 0
            for ticker, _, close, _, rows in markets:
                for seconds, side, count, price in rows:
                    stamp = datetime.fromtimestamp(close - 900 + seconds, timezone.utc).isoformat().replace("+00:00", "Z")
                    writer.writerow((close, stamp, ticker, side, f"{count:.2f}", f"{price:.4f}", f"id{number}"))
                    number += 1

    def markets(self, windows=12):
        """Two series in every clock window and a third in the first six only."""
        rng = random.Random(3)
        markets = []
        for index in range(windows):
            close = 1_796_000_400 + 900 * index
            for series in ("KXAAA15M", "KXBBB15M", "KXCCC15M")[:3 if index < 6 else 2]:
                rows = [(10 + step * 5.0, rng.choice(("yes", "no")), rng.randrange(100, 900) / 100, rng.randrange(20, 80) / 100)
                        for step in range(40)]
                markets.append((f"{series}-{index}", series, close, float(index % 2), rows))
        return markets

    def test_report_sums_markets_and_resamples_clock_windows(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            self.write(directory, self.markets())
            result = report(directory, thresholds=(0.01, 0.05), queues=(50,), resamples=200)
            again = report(directory, thresholds=(0.01, 0.05), queues=(50,), resamples=200)
        self.assertEqual(result, again)
        self.assertEqual((result["markets"], result["clock_windows"], result["prints"], result["queues"]), (30, 12, 1200, [50]))
        self.assertEqual(sorted(result["maker_account"]), ["KXAAA15M", "KXBBB15M", "KXCCC15M", "all"])
        account = result["maker_account"]["all"]
        self.assertEqual(account["clock_windows"], 12)
        self.assertAlmostEqual(account["contracts"], sum(row[2] for _, _, _, _, rows in self.markets() for row in rows), places=6)
        self.assertAlmostEqual(account["paired_share_of_contracts"] + account["open_share_of_contracts"], 1.0)
        total = account["total_cents_per_contract"]
        self.assertAlmostEqual(total["value"], account["margin_cents_per_contract"]["value"] + account["open_result_cents_per_contract"]["value"])
        self.assertLess(total["low"], total["value"])
        self.assertLess(total["value"], total["high"])
        # Six clock windows are too few for an interval.
        self.assertLess(6, LEAST_WINDOWS)
        short = result["maker_account"]["KXCCC15M"]["total_cents_per_contract"]
        self.assertEqual((result["maker_account"]["KXCCC15M"]["clock_windows"], short["low"], short["high"]), (6, None, None))
        rows = {(row["threshold"], row["rule"], row["band"], row["seconds_left"], row["maker"], row["series"]): row
                for row in result["threshold_exits"]}
        self.assertEqual({key[1] for key in rows}, {THROUGH, "queue_50", TOUCH})
        whole = rows[(0.01, TOUCH, MIDDLE, "all", "both", "all")]
        self.assertEqual(whole["entries"], 1200)
        self.assertEqual(whole["entries"],
                         sum(rows[(0.01, TOUCH, MIDDLE, "all", "both", name)]["entries"] for name in ("KXAAA15M", "KXBBB15M", "KXCCC15M")))
        self.assertEqual(whole["entries"], sum(rows[(0.01, TOUCH, MIDDLE, "all", side, "all")]["entries"] for side in (BOUGHT, SOLD)))
        self.assertEqual(whole["entries"], rows[(0.01, TOUCH, MIDDLE, EARLY, "both", "all")]["entries"])
        self.assertEqual(list(whole["completed_share"]), ["1s", "5s", "30s", "close"])
        self.assertEqual(list(whole["result_cents_per_contract"]), ["1s", "5s", "30s", "close"])
        for name in ("1s", "5s", "30s", "close"):
            shares = [rows[(0.01, rule, MIDDLE, "all", "both", "all")]["completed_share"][name] for rule in (THROUGH, "queue_50", TOUCH)]
            self.assertEqual(shares, sorted(shares))
            value = whole["result_cents_per_contract"][name]
            self.assertLessEqual(value["low"], value["value"])
            self.assertLessEqual(value["value"], value["high"])
        self.assertLess(whole["result_cents_per_contract"]["close"]["low"], whole["result_cents_per_contract"]["close"]["high"])
        self.assertLessEqual(whole["completed_share"]["1s"], whole["completed_share"]["close"])
        # Entries with no exit: one row per grouping, valued at the same times.
        holds = {(row["band"], row["seconds_left"], row["maker"], row["series"]): row for row in result["entry_markout"]}
        self.assertEqual(holds[(MIDDLE, "all", "both", "all")]["entries"], 1200)
        self.assertNotIn("completed_share", holds[(MIDDLE, "all", "both", "all")])
        direct = 100 * sum(count * ((price - settlement) if side == "yes" else (settlement - price))
                           for _, _, _, settlement, rows_ in self.markets() for _, side, count, price in rows_)
        held_at_close = holds[(MIDDLE, "all", "both", "all")]["result_cents_per_contract"]["close"]["value"]
        self.assertAlmostEqual(held_at_close * account["contracts"], direct, places=4)
        # The exit against holding the same contracts: between 20 and 80 cents every entry has both exits, so the
        # change is the difference of the two rows, with an interval of its own from the same resamples.
        for key, row in rows.items():
            held = holds[key[2:]]
            self.assertEqual(row["entries"], held["entries"])
            for name in ("1s", "5s", "30s", "close"):
                change = row["change_from_hold_cents_per_contract"][name]
                self.assertAlmostEqual(change["value"],
                                       row["result_cents_per_contract"][name]["value"] - held["result_cents_per_contract"][name]["value"])
                self.assertEqual(change["low"] is None, row["clock_windows"] < LEAST_WINDOWS)
                if change["low"] is not None:
                    self.assertLessEqual(change["low"], change["value"])
                    self.assertLessEqual(change["value"], change["high"])
        self.assertIsNone(rows[(0.01, TOUCH, MIDDLE, "all", "both", "KXCCC15M")]["change_from_hold_cents_per_contract"]["close"]["low"])

    def test_report_columns_on_hand_computed_tapes(self):
        # One market per series: the replay tape and the account tape, whose cells are worked out by hand above.
        rows = lambda tape: [(item.seconds, "yes" if item.yes else "no", item.contracts, item.price) for item in tape]  # noqa: E731
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            self.write(directory, [("R-1", "KXREP15M", 1_796_000_400, 1.0, rows(ReplayTests.TAPE)),
                                   ("A-1", "KXACC15M", 1_796_001_300, 1.0, rows(AccountTests.TAPE)),
                                   ("E-1", "KXREP15M", 1_796_002_200, 0.0, []),                     # listed, never traded
                                   ("O-1", "KXONE15M", 1_796_003_100, 0.0, [(10.0, "no", 3.0, 0.40)])])
            result = report(directory, thresholds=(0.01,), queues=(2, 5), resamples=100)
            with self.assertRaises(TripError):
                report(directory, resamples=-1)
        self.assertEqual((result["markets"], result["clock_windows"], result["prints"], result["marks"]), (3, 3, 11, "last"))
        self.assertEqual((result["markets_without_prints"], result["series"]), (["E-1"], ["KXACC15M", "KXONE15M", "KXREP15M"]))
        pick = lambda kind, **want: next(row for row in result[kind] if all(row[name] == value for name, value in want.items()))  # noqa: E731
        group = {"band": MIDDLE, "seconds_left": "all", "maker": "both", "series": "KXREP15M"}
        # Bought and sold cells of the replay tape at the front of the queue: filled, result, and value with no exit.
        filled = [3 + 0, 8 + 0, 10 + 2, 10 + 2]
        results = [0.10 - 0.03, 0.12 - 0.07, 0.10 + 0.19, 1.04 - 13.91]
        held = [0.10 - 0.03, 0.20 - 0.07, 0.30 + 0.21, 5.94 - 14.83]
        no_edge = 10 * 0.50 / 0.51 + 2 * 0.53 / 0.54 + 7 * 0.49 / 0.50 + 5 * 0.48 / 0.49 + 20 * 0.45 / 0.46
        touch = pick("threshold_exits", threshold=0.01, rule=TOUCH, **group)
        self.assertEqual((touch["entries"], touch["contracts"], touch["clock_windows"]), (6, 44.0, 1))
        self.assertAlmostEqual(touch["no_edge_completed_share"], no_edge / 44)
        for position, name in enumerate(TIMES):
            self.assertAlmostEqual(touch["completed_share"][name], filled[position] / 44)
            self.assertAlmostEqual(touch["result_cents_per_contract"][name]["value"], 100 * results[position] / 44)
            self.assertAlmostEqual(touch["change_from_hold_cents_per_contract"][name]["value"], 100 * (results[position] - held[position]) / 44)
            self.assertAlmostEqual(pick("entry_markout", **group)["result_cents_per_contract"][name]["value"], 100 * held[position] / 44)
            self.assertIsNone(touch["result_cents_per_contract"][name]["low"])
        through = pick("threshold_exits", threshold=0.01, rule=THROUGH, **group)
        self.assertEqual([through["completed_share"][name] for name in TIMES], [0.0, 5 / 44, 12 / 44, 12 / 44])
        # How the exits were first reached: 10 at the price, 20 by a print one cent beyond, 14 never.
        first = pick("exit_first_reached", threshold=0.01, **group)
        self.assertEqual((first["entries"], first["contracts"]), (6, 44.0))
        self.assertAlmostEqual(first["reached_share"], 30 / 44)
        self.assertAlmostEqual(first["first_print_beyond_share_of_reached"], 20 / 30)
        self.assertAlmostEqual(first["overshoot_cents"]["per_reached_contract"], 100 * 0.20 / 30)
        self.assertAlmostEqual(first["overshoot_cents"]["when_beyond"], 1.0)
        self.assertAlmostEqual(first["sold_at_exit_price_cents_per_contract"]["value"], 100 * (0.10 + 0.94 - 3.43 - 2.40 + 0.20) / 44)
        self.assertAlmostEqual(first["sold_at_first_print_cents_per_contract"]["value"], 100 * (0.10 + 0.94 - 3.43 - 2.40 + 0.40) / 44)
        self.assertAlmostEqual(first["given_away_cents_per_contract"]["value"], 100 * 0.20 / 44)
        self.assertAlmostEqual(first["no_edge_reached_share"]["continuous"], no_edge / 44)
        jump = 0.20 / 30
        rooms = ((10, 0.50), (2, 0.53), (7, 0.49), (5, 0.48), (20, 0.45))
        self.assertAlmostEqual(first["no_edge_reached_share"]["with_overshoot"], sum(size * room / (room + 0.01 + jump) for size, room in rooms) / 44)
        self.assertAlmostEqual(first["no_edge_reached_share"]["with_overshoot"],
                               sum(size * no_edge_completion(room, 0.01, overshoot=jump) for size, room in rooms) / 44)
        # One maker buy of 3 at 40 and nothing after it: the exit is never reached, so there is no jump to describe.
        never = pick("exit_first_reached", threshold=0.01, **{**group, "series": "KXONE15M"})
        self.assertEqual((never["contracts"], never["reached_share"], never["first_print_beyond_share_of_reached"]), (3.0, 0.0, None))
        self.assertEqual(never["overshoot_cents"], {"per_reached_contract": None, "when_beyond": None})
        self.assertAlmostEqual(never["no_edge_reached_share"]["with_overshoot"], 0.40 / 0.41)
        self.assertAlmostEqual(never["sold_at_exit_price_cents_per_contract"]["value"], -40.0)
        self.assertAlmostEqual(never["given_away_cents_per_contract"]["value"], 0.0)
        # The account tape: 35 contracts, 15 pairs (5 within a second, 8 within ten, all within a minute) for -0.03, 5 left open at 47.
        account = result["maker_account"]["KXACC15M"]
        self.assertEqual((account["clock_windows"], account["contracts"]), (1, 35.0))
        self.assertAlmostEqual(account["paired_share_of_contracts"], 30 / 35)
        self.assertAlmostEqual(account["open_share_of_contracts"], 5 / 35)
        self.assertAlmostEqual(account["margin_cents_per_pair"], 100 * -0.03 / 15)
        self.assertEqual(account["paired_within_share"], {"1s": 5 / 15, "10s": 8 / 15, "60s": 15 / 15})
        self.assertAlmostEqual(account["open_result_cents_per_open_contract"], -53.0)
        self.assertAlmostEqual(account["margin_cents_per_contract"]["value"], 100 * -0.03 / 35)
        self.assertAlmostEqual(account["open_result_cents_per_contract"]["value"], 100 * -2.65 / 35)
        self.assertAlmostEqual(account["total_cents_per_contract"]["value"], 100 * -2.68 / 35)

    def test_intervals_resample_clock_windows(self):
        # Ten windows get an interval and nine get none; the unit is the clock window, not the market.
        self.assertEqual(LEAST_WINDOWS, 10)
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            self.write(directory, self.markets(windows=12))
            twelve = report(directory, thresholds=(0.01,), queues=(), resamples=60, seed=4)
            windows, by_market = read_windows(directory / "windows.csv"), tapes(read_prints(directory / "trades.csv"))
            self.write(directory, self.markets(windows=10))
            ten = report(directory, thresholds=(0.01,), queues=(), resamples=60, seed=4)
            self.write(directory, self.markets(windows=9))
            nine = report(directory, thresholds=(0.01,), queues=(), resamples=60, seed=4)
        group = {"band": MIDDLE, "seconds_left": "all", "maker": "both", "series": "all"}
        pick = lambda result, kind="threshold_exits", **want: next(row for row in result[kind]  # noqa: E731
                                                                   if all(row[name] == value for name, value in {**group, **want}.items()))
        self.assertEqual((twelve["markets"], twelve["clock_windows"], ten["clock_windows"], nine["clock_windows"]), (30, 12, 10, 9))
        self.assertIsNotNone(pick(ten, rule=TOUCH)["result_cents_per_contract"]["close"]["low"])
        self.assertIsNotNone(pick(ten, "exit_first_reached")["given_away_cents_per_contract"]["low"])
        self.assertIsNone(pick(nine, rule=TOUCH)["result_cents_per_contract"]["close"]["low"])
        self.assertIsNone(pick(nine, "exit_first_reached")["given_away_cents_per_contract"]["low"])
        self.assertIsNone(nine["maker_account"]["all"]["total_cents_per_contract"]["high"])
        # The same sums per clock window, from each market's own measurements, and the percentiles written out. The
        # tickers that end in -10 and -11 sort before -2; the windows are drawn in time order all the same.
        sums, reach, accounts = {}, {}, {}

        def add(rows, close, cell):
            rows[close] = [have + more for have, more in zip(rows.get(close, [0.0] * len(cell)), cell)]

        for ticker, tape in by_market.items():
            window = windows[ticker]
            for (_, rule, _, band, _), cell in replay(tape, window, (0.01,)).items():
                if (rule, band) == (TOUCH, MIDDLE):
                    add(sums, window.close, cell)
            for (_, _, band, _, _), cell in crossings(tape, window, (0.01,)).items():
                if band == MIDDLE:
                    add(reach, window.close, cell)
            account = maker_account(tape, window.settlement)
            add(accounts, window.close, [account["contracts"], account["margin"] + account["open_result"]])
        per_window, reached, traded = ([rows[close] for close in sorted(rows)] for rows in (sums, reach, accounts))
        self.assertEqual((len(per_window), len(reached), len(traded)), (12, 12, 12))
        contracts = [row[1] for row in per_window]

        def same(got, tops, bottoms):
            low, high = percentile_interval(tops, bottoms, 60, seed=4)
            self.assertAlmostEqual(got["low"], low)
            self.assertAlmostEqual(got["high"], high)
            self.assertAlmostEqual(got["value"], 100 * sum(tops) / sum(bottoms))

        for position, name in enumerate(TIMES):
            same(pick(twelve, rule=TOUCH)["result_cents_per_contract"][name], [row[RESULT[position]] for row in per_window], contracts)
            same(pick(twelve, rule=TOUCH)["change_from_hold_cents_per_contract"][name],
                 [row[RESULT[position]] - row[HELD[position]] for row in per_window], contracts)
        close = pick(twelve, rule=TOUCH)["result_cents_per_contract"]["close"]
        self.assertLess(close["low"], close["high"])
        first = pick(twelve, "exit_first_reached", threshold=0.01)
        self.assertEqual((first["clock_windows"], first["contracts"]), (12, sum(row[1] for row in reached)))
        same(first["sold_at_exit_price_cents_per_contract"], [row[5] for row in reached], [row[1] for row in reached])
        same(first["sold_at_first_print_cents_per_contract"], [row[6] for row in reached], [row[1] for row in reached])
        same(first["given_away_cents_per_contract"], [row[6] - row[5] for row in reached], [row[1] for row in reached])
        same(twelve["maker_account"]["all"]["total_cents_per_contract"], [row[1] for row in traded], [row[0] for row in traded])
        # Another seed draws other windows; no resamples, no interval; one resample is its own low and high.
        self.assertNotEqual(round_trips._Resampler(60, 5).interval(per_window, RESULT[3], 1)["low"], close["low"])
        self.assertIsNone(round_trips._Resampler(0, 4).interval(per_window, RESULT[3], 1)["low"])
        closes = [row[RESULT[3]] for row in per_window]
        once = round_trips._Resampler(1, 4).interval(per_window, RESULT[3], 1)
        self.assertEqual((once["low"], once["high"]), percentile_interval(closes, contracts, 1, seed=4))
        self.assertEqual(once["low"], once["high"])
        # The positions are rounded, not cut off: 60 resamples put them at 1.475 and 57.525, 120 put the low one at 2.975.
        values = resampled(closes, contracts, 60, seed=4)
        self.assertTrue(values[1] < values[2] and values[57] < values[58])
        self.assertAlmostEqual(close["low"], values[1])
        self.assertAlmostEqual(close["high"], values[58])
        values = resampled(closes, contracts, 120, seed=4)
        more = round_trips._Resampler(120, 4).interval(per_window, RESULT[3], 1)
        self.assertLess(values[2], values[3])
        self.assertEqual((more["low"], more["high"]), (values[3], values[116]))
        # Rows that all have the same ratio leave nothing to resample.
        flat = round_trips._Resampler(50, 0).interval([[2.0 * size, size] for size in range(1, 12)], 0, 1)
        self.assertEqual((round(flat["low"], 9), round(flat["value"], 9), round(flat["high"], 9)), (200.0, 200.0, 200.0))

    def test_report_hands_its_options_to_both_measurements(self):
        # Bought 10 at 50; takers then buy 4 at 53 within the default delay and 3 at 52. Every option changes something here.
        options = {"thresholds": (0.02,), "lot": 6.0, "delay": 0.0, "queues": (3.0,), "marks": MARK_SIDES}
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            prints = [(0.0, "no", 10.0, 0.50), (0.1, "yes", 4.0, 0.53), (5.0, "yes", 3.0, 0.52)]
            self.write(directory, [("R-1", "KXREP15M", 1_796_000_400, 1.0, prints)])
            with mock.patch.object(round_trips, "replay", wraps=replay) as replayed, \
                    mock.patch.object(round_trips, "crossings", wraps=crossings) as crossed:
                result = report(directory, resamples=0, **options)
            tape, window = tapes(read_prints(directory / "trades.csv"))["R-1"], read_windows(directory / "windows.csv")["R-1"]
        for measure, called, names in ((replay, replayed, ("lot", "delay", "queues", "marks")), (crossings, crossed, ("lot", "delay"))):
            given = inspect.signature(measure).bind(*called.call_args.args, **called.call_args.kwargs).arguments
            self.assertEqual({name: given[name] for name in ("thresholds", *names)}, {name: options[name] for name in ("thresholds", *names)})
        self.assertEqual((result["lot"], result["delay_seconds"], result["queues"], result["marks"]), (6.0, 0.0, [3.0], "sides"))
        # The rows are those measurements: 6 + 4 + 3 contracts, the print at 0.1 s counting for the exit.
        group = {"band": MIDDLE, "seconds_left": "all", "maker": "both", "series": "all"}
        pick = lambda kind, **want: next(row for row in result[kind]  # noqa: E731
                                         if all(row[name] == value for name, value in {**group, **want}.items()))
        direct, firsts = replay(tape, window, **options), crossings(tape, window, (0.02,), lot=6.0, delay=0.0)
        total = lambda cells, index: sum(cell[index] for cell in cells)  # noqa: E731
        for rule in (TOUCH, "queue_3", THROUGH):
            row, cells = pick("threshold_exits", rule=rule), [cell for key, cell in direct.items() if key[1] == rule]
            self.assertEqual(row["contracts"], 13.0)
            for position, name in enumerate(TIMES):
                self.assertAlmostEqual(row["completed_share"][name], total(cells, FILLED[position]) / 13)
                self.assertAlmostEqual(row["result_cents_per_contract"][name]["value"], 100 * total(cells, RESULT[position]) / 13)
        held = [cell for key, cell in direct.items() if key[1] == HOLD]
        self.assertAlmostEqual(pick("entry_markout")["result_cents_per_contract"]["1s"]["value"], 100 * total(held, RESULT[0]) / 13)
        first = pick("exit_first_reached")
        self.assertEqual((first["contracts"], first["reached_share"]), (13.0, total(firsts.values(), 2) / 13))
        self.assertEqual(first["first_print_beyond_share_of_reached"], 1.0)
        for name, other in (("lot", 100.0), ("delay", 0.25), ("marks", "last")):
            self.assertNotEqual(direct, replay(tape, window, **{**options, name: other}))
        for name, other in (("lot", 100.0), ("delay", 0.25)):
            self.assertNotEqual(firsts, crossings(tape, window, (0.02,), **{"lot": 6.0, "delay": 0.0, name: other}))

    def test_report_can_be_limited_to_named_series(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            self.write(directory, self.markets())
            whole = report(directory, thresholds=(0.01,), queues=(), resamples=50)
            # Order-book samples in the same folder are summarised, for the named series only.
            (directory / "depth.csv").write_text(
                "observed_ts,ticker,series,seconds_left,yes_bid,bid_size,yes_ask,ask_size,bid_size_2c,ask_size_2c\n"
                "1,A,KXAAA15M,500,0.48,30,0.50,10,45,10\n2,B,KXBBB15M,400,0.50,7,0.51,9,7,9\n", encoding="utf-8")
            part = report(directory, thresholds=(0.01,), queues=(), resamples=50, series=("KXAAA15M", "KXCCC15M"))
            with self.assertRaises(TripError):
                report(directory, series=("KXZZZ15M",))
        self.assertIsNone(whole["order_books"])
        self.assertEqual(list(part["order_books"]), ["KXAAA15M"])
        books = part["order_books"]["KXAAA15M"][MIDDLE]
        self.assertEqual((books["median_spread_cents"], books["contracts_at_best"]["median"]), (2.0, 20.0))
        self.assertEqual((part["markets"], part["clock_windows"], part["prints"], part["series"]), (18, 12, 720, ["KXAAA15M", "KXCCC15M"]))
        self.assertEqual(sorted(part["maker_account"]), ["KXAAA15M", "KXCCC15M", "all"])
        self.assertEqual(part["maker_account"]["KXAAA15M"], whole["maker_account"]["KXAAA15M"])
        self.assertNotEqual(part["maker_account"]["all"]["contracts"], whole["maker_account"]["all"]["contracts"])
        self.assertEqual({row["rule"] for row in part["threshold_exits"]}, {THROUGH, TOUCH})

    def test_report_refuses_prints_of_unlisted_markets_and_reads_windows(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            markets = self.markets()
            self.write(directory, markets)
            self.assertEqual(read_windows(directory / "windows.csv")["KXAAA15M-1"], Window("KXAAA15M", 1_796_001_300.0, 1.0))
            with open(directory / "windows.csv", "w", newline="", encoding="utf-8") as handle:
                handle.write("ticker,series,close_ts,open_time,close_time,result,settlement_value_dollars,prints,pages\n"
                             "KXAAA15M-0,KXAAA15M,1796000400,,,no,0.0000,0,1\n")
            with self.assertRaises(TripError):
                report(directory)
            head = "ticker,series,close_ts,open_time,close_time,result,settlement_value_dollars,prints,pages\n"
            for text in ("ticker,series\nA,B\n", head + "A,B,x,,,no,0,0,1\n", head + "A,B,1,,,no,2,0,1\n"):
                (directory / "windows.csv").write_text(text, encoding="utf-8")
                with self.assertRaises(TripError):
                    read_windows(directory / "windows.csv")

    def test_prints_of_one_instant_keep_their_file_order(self):
        grouped = tapes([pr(5, True, 1, 0.5, "A"), pr(1, False, 2, 0.4, "A"), pr(1, True, 3, 0.4, "A"), pr(0, True, 1, 0.2, "B")])
        self.assertEqual([item.contracts for item in grouped["A"]], [2.0, 3.0, 1.0])
        self.assertEqual(list(grouped), ["A", "B"])


class FakeReader:
    """Markets by event ticker and trade pages by market ticker, newest print first."""

    def __init__(self, markets, pages, broken=()):
        self.markets, self.pages, self.broken, self.calls = markets, pages, set(broken), []

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        if path == "/markets":
            return {"markets": self.markets.get(params["event_ticker"], [])}
        ticker, cursor = params["ticker"], params.get("cursor")
        index = int(cursor) if cursor else 0
        if (ticker, index) in self.broken:
            raise FlowError("request kept failing")
        pages = self.pages[ticker]
        return {"trades": pages[index], "cursor": str(index + 1) if index + 1 < len(pages) else ""}


class ListingReader(FakeReader):
    """FakeReader that also lists a series' settled markets in pages, as the venue does with a cursor."""

    def __init__(self, listings, pages, broken=(), refused=()):
        super().__init__({}, pages, broken)
        self.listings, self.refused = listings, set(refused)

    def get(self, path, params=None):
        if path == "/markets" and "series_ticker" in (params or {}):
            self.calls.append((path, dict(params)))
            if params["series_ticker"] in self.refused:
                raise FlowError("request kept failing")
            listed, index = self.listings[params["series_ticker"]], int(params.get("cursor") or 0)
            return {"markets": listed[index], "cursor": str(index + 1) if index + 1 < len(listed) else ""}
        return super().get(path, params)


MISSING = object()         # a field the venue left out


def trade(ticker, stamp, side, count, price, identity):
    return {"created_time": stamp, "ticker": ticker, "taker_outcome_side": side, "taker_side": side, "count_fp": count,
            "yes_price_dollars": price, "trade_id": identity}


class FetchTests(TestCase):
    NOW = 1_797_000_000        # 2026-12-11T13:20:00Z

    def test_event_tickers_carry_eastern_close_times(self):
        winter = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc).timestamp()
        summer = datetime(2026, 7, 1, 13, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(event_ticker("KXBTC15M", winter), "KXBTC15M-26DEC100900")
        self.assertEqual(event_ticker("KXETH15M", summer), "KXETH15M-26JUL010900")
        self.assertEqual(event_ticker("KXETH15M", winter + 14 * 3600 + 900), "KXETH15M-26DEC102315")

    def test_windows_are_seeded_nested_and_settled(self):
        chosen = choose_windows(self.NOW, {"A": 5, "B": 2}, days=2, seed=4)
        self.assertEqual(chosen, choose_windows(self.NOW, {"A": 5, "B": 2}, days=2, seed=4))
        self.assertNotEqual(chosen, choose_windows(self.NOW, {"A": 5, "B": 2}, days=2, seed=5))
        self.assertEqual((len(chosen["A"]), len(chosen["B"])), (5, 2))
        self.assertTrue(set(chosen["B"]) <= set(chosen["A"]))
        for close in chosen["A"]:
            self.assertEqual(close % 900, 0)
            self.assertLessEqual(close, self.NOW - 3600)
            self.assertGreater(close, self.NOW - 3600 - 2 * 86400)
        self.assertEqual(len(choose_windows(self.NOW, {"A": 192}, days=2)["A"]), 192)
        for bad in ({"A": 193}, {"A": 0}, {}):
            with self.assertRaises(TripError):
                choose_windows(self.NOW, bad, days=2)

    def test_listed_windows_take_the_first_listed_windows_of_the_same_draw(self):
        everywhere = choose_windows(self.NOW, {"A": 192}, days=2, seed=4)["A"]
        self.assertEqual(listed_windows(self.NOW, {"A": 5, "B": 2}, {"A": everywhere, "B": set(everywhere)}, days=2, seed=4),
                         choose_windows(self.NOW, {"A": 5, "B": 2}, days=2, seed=4))
        last = (self.NOW - 3600) // 900 * 900
        order = list(range(last - 2 * 86400 + 900, last + 1, 900))
        random.Random(4).shuffle(order)                     # the draw of choose_windows, by hand
        some = set(order[::3])                              # listed in a third of the windows
        chosen = listed_windows(self.NOW, {"A": 5, "B": 5, "C": 2, "D": 80}, {"A": everywhere, "B": some, "C": some, "D": {}.fromkeys(some).keys()},
                                days=2, seed=4)
        self.assertEqual(chosen["B"], sorted([close for close in order if close in some][:5]))
        self.assertTrue(set(chosen["C"]) <= set(chosen["B"]))          # listed alike, fewer windows: a subset
        self.assertEqual((chosen["D"], len(some)), (sorted(some), 64))  # fewer listed than asked for: all of them
        self.assertEqual(listed_windows(self.NOW, {"E": 3}, {}, days=2, seed=4), {"E": []})
        for bad in ({"A": 193}, {"A": 0}, {}):
            with self.assertRaises(TripError):
                listed_windows(self.NOW, bad, {"A": everywhere}, days=2)

    def test_listed_fetch_lists_each_series_once_and_draws_only_listed_windows(self):
        last = (self.NOW - 3600) // 900 * 900
        first = last - 86400 + 900
        stamp = lambda close: datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
        closes = [first + 900 * step for step in (0, 10, 20, 40, 41, 95)]
        market = lambda close, **changes: {"ticker": f"{event_ticker('KXAAA15M', close)}-00", "close_time": stamp(close),  # noqa: E731
                                           "open_time": "o", "result": "yes", "settlement_value_dollars": "1.0000", **changes}
        good = [market(closes[0]), market(closes[1]), market(closes[5])]
        twice = [market(closes[2]), market(closes[2], ticker="other")]
        unsettled, torn = market(closes[3], settlement_value_dollars=None), market(closes[4])
        left_out = [market(closes[0], close_time="garbage"), market(closes[0], close_time=stamp(closes[0] + 60)),
                    market(first - 900), market(last + 900), market(closes[1], close_time=stamp(closes[1]).removesuffix("Z")),
                    {"ticker": "no close time"}, market(closes[1], close_time=None), market(closes[1], close_time=stamp(closes[1]).replace("Z", ".5Z"))]
        listings = {"KXAAA15M": [[good[0], *twice, left_out[0], unsettled, left_out[1]], [good[1], torn, *left_out[2:], good[2]]],
                    "KXBBB15M": [[]]}
        pages = {item["ticker"]: [[trade(item["ticker"], "2026-12-10T10:00:03Z", "yes", "2.00", "0.5100", item["ticker"])]] for item in good}
        pages[torn["ticker"]] = [[trade(torn["ticker"], "2026-12-10T10:00:03Z", "yes", "2.00", "0.5100", "t")], []]
        reader = ListingReader(listings, pages, broken={(torn["ticker"], 1)}, refused={"KXCCC15M"})
        with tempfile.TemporaryDirectory() as folder:
            meta = fetch_tapes(reader, Path(folder), {"KXAAA15M": 20, "KXBBB15M": 5, "KXCCC15M": 5}, days=1, seed=1, now=self.NOW, listed=True)
            saved = read_windows(Path(folder) / "windows.csv")
            measured = report(Path(folder), resamples=0)
        self.assertEqual(sorted(saved), sorted(item["ticker"] for item in good))
        self.assertEqual(sorted(window.close for window in saved.values()), [closes[0], closes[1], closes[5]])
        self.assertEqual({item["event"]: item["reason"] for item in meta["skipped"]},
                         {event_ticker("KXAAA15M", closes[2]): "more than one market", event_ticker("KXAAA15M", closes[3]): "not settled",
                          event_ticker("KXAAA15M", closes[4]): "request kept failing", "KXCCC15M": "listing failed: request kept failing"})
        self.assertEqual(meta["listed"], {"KXAAA15M": {"markets": 7, "left_out": 8}, "KXBBB15M": {"markets": 0, "left_out": 0},
                                          "KXCCC15M": {"markets": 0, "left_out": 0}})
        self.assertEqual((meta["markets_saved"], meta["prints"], meta["requests"], measured["markets"]), (3, 3, 4 + 5, 3))
        listing = [params for path, params in reader.calls if path == "/markets"]
        self.assertEqual(listing[:2], [{"series_ticker": "KXAAA15M", "status": "settled", "min_close_ts": first, "max_close_ts": last,
                                        "limit": 1000, "cursor": cursor} for cursor in (None, "1")])
        self.assertEqual([params["series_ticker"] for params in listing], ["KXAAA15M", "KXAAA15M", "KXBBB15M", "KXCCC15M"])
        # The same answers read one page at a time: the listing alone.
        markets, used, dropped = list_settled(ListingReader(listings, {}), "KXAAA15M", first, last)
        self.assertEqual((sorted(markets), [len(markets[close]) for close in sorted(markets)], used, dropped), (closes, [1, 1, 2, 1, 1, 1], 2, 8))
        # A page without markets ends the listing even when a cursor comes with it.
        self.assertEqual(list_settled(ListingReader({"KXDDD15M": [[], [good[0]]]}, {}), "KXDDD15M", first, last), ({}, 1, 0))
        # Nothing listed is an error that leaves the folder as it was.
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(TripError, r"no market could be saved \(0 skipped\)"):
            fetch_tapes(ListingReader({"KXBBB15M": [[]]}, {}), Path(folder), {"KXBBB15M": 5}, days=1, seed=1, now=self.NOW, listed=True)

    def test_fetch_saves_only_complete_settled_tapes_oldest_first(self):
        closes = choose_windows(self.NOW, {"KXAAA15M": 7}, days=1, seed=1)["KXAAA15M"]
        stamp = lambda close: datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
        events = [event_ticker("KXAAA15M", close) for close in closes]
        market = lambda number, **changes: {"ticker": f"{events[number]}-00", "close_time": stamp(closes[number]), "open_time": "o",  # noqa: E731
                                            "result": "yes", "settlement_value_dollars": "1.0000", **changes}
        markets = {events[0]: [market(0)], events[1]: [market(1)],
                   events[2]: [market(2, settlement_value_dollars=None)],
                   events[3]: [market(3, close_time=stamp(closes[3] + 900))],        # events[4] is not listed
                   events[5]: [market(5), market(5)], events[6]: [market(6, settlement_value_dollars="")]}
        good, torn = f"{events[0]}-00", f"{events[1]}-00"
        # The newer field names the side when both are given; older answers carry taker_side only.
        newest = {**trade(good, "2026-12-10T10:00:03Z", "yes", "2.00", "0.5100", "c"), "taker_side": "no"}
        older = trade(good, "2026-12-10T10:00:02Z", "no", "1.50", "0.5000", "b")
        del older["taker_outcome_side"]
        pages = {good: [[newest, older], [older, trade(good, "2026-12-10T10:00:01Z", "yes", "0.25", "0.0050", "a")]],
                 torn: [[trade(torn, "2026-12-10T10:00:03Z", "yes", "2.00", "0.5100", "z")], []]}
        reader = FakeReader(markets, pages, broken={(torn, 1)})
        lines = []
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            meta = fetch_tapes(reader, directory, {"KXAAA15M": 7}, days=1, seed=1, now=self.NOW, progress=lines.append)
            with open(directory / "trades.csv", newline="", encoding="utf-8") as handle:
                rows = list(csv.reader(handle))
            with open(directory / "windows.csv", newline="", encoding="utf-8") as handle:
                listing = list(csv.reader(handle))
            saved = json.loads((directory / "fetch_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(read_windows(directory / "windows.csv")), [good])
        self.assertEqual(rows[0], ["slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price", "trade_id"])
        self.assertEqual([(row[3], row[-1]) for row in rows[1:]], [("yes", "a"), ("no", "b"), ("yes", "c")])    # oldest first, repeat dropped
        self.assertEqual(rows[1][:6], [str(closes[0]), "2026-12-10T10:00:01Z", good, "yes", "0.25", "0.0050"])
        self.assertEqual(listing[0][:7], ["ticker", "series", "close_ts", "open_time", "close_time", "result", "settlement_value_dollars"])
        self.assertEqual(listing[0][7:], ["prints", "pages"])
        self.assertEqual(listing[1:], [[good, "KXAAA15M", str(closes[0]), "o", stamp(closes[0]), "yes", "1.0000", "3", "2"]])
        self.assertEqual(meta, saved)
        self.assertEqual({name: value for name, value in meta.items() if name != "skipped"},
                         {"fetched_at": self.NOW, "days": 1, "seed": 1, "plan": {"KXAAA15M": 7}, "requests": 11, "prints": 3, "markets_saved": 1})
        self.assertEqual({item["event"]: item["reason"] for item in meta["skipped"]},
                         {events[1]: "request kept failing", events[2]: "not settled", events[3]: "closed at another time",
                          events[4]: "not listed", events[5]: "more than one market", events[6]: "not settled"})
        self.assertEqual(lines, [f"{good}: 3 prints in 2 pages"])
        self.assertEqual(reader.calls[1], ("/markets/trades", {"ticker": good, "limit": 1000, "cursor": None}))

    def test_fetch_stops_at_the_page_limit(self):
        close = choose_windows(self.NOW, {"KXAAA15M": 1}, days=1, seed=1)["KXAAA15M"][0]
        event = event_ticker("KXAAA15M", close)
        ticker = f"{event}-00"
        stamp = datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")
        markets = {event: [{"ticker": ticker, "close_time": stamp, "settlement_value_dollars": "0.0000"}]}
        pages = {ticker: [[trade(ticker, "2026-12-10T10:00:03Z", "yes", "1.00", "0.5000", str(index))] for index in range(5)]}
        with tempfile.TemporaryDirectory() as folder:
            for too_few in (3, 4):
                short = FakeReader(markets, pages)
                with self.assertRaisesRegex(TripError, r"no market could be saved \(1 skipped, the first because: tape longer than max_pages\)"):
                    fetch_tapes(short, Path(folder), {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW, max_pages=too_few)
                self.assertEqual((len(short.calls), list(Path(folder).iterdir())), (1 + too_few, []))
            # A tape that ends on the last allowed page is complete.
            whole = fetch_tapes(FakeReader(markets, pages), Path(folder), {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW, max_pages=5)
            self.assertEqual(sorted(read_windows(Path(folder) / "windows.csv")), [ticker])
            # A page without prints ends the tape even when a cursor comes with it.
            pages[ticker][1] = []
            ended = FakeReader(markets, pages)
            cut = fetch_tapes(ended, Path(folder), {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW)
        self.assertEqual((whole["markets_saved"], whole["prints"], whole["skipped"]), (1, 5, []))
        self.assertEqual((cut["prints"], cut["requests"], len(ended.calls)), (1, 3, 3))

    def test_fetch_skips_markets_with_answers_the_report_could_not_read(self):
        lacking, unusable = "a print lacks a usable taker side, size, price, time or ticker", "the market lacks a usable ticker or settlement"
        same_without_zone = "the market's own close time, written without a zone"
        print_flaws = [({"taker_outcome_side": None, "taker_side": ""}, lacking), ({"yes_price_dollars": "1.5000"}, lacking),
                       ({"count_fp": "0.00"}, lacking), ({"count_fp": "many"}, "failed: ValueError"), ({"ticker": "another"}, lacking),
                       ({"count_fp": "0.005"}, "size 0.005 is not on the published grid"),
                       ({"yes_price_dollars": "0.12345"}, "price 0.12345 is not on the published grid"),
                       ({"count_fp": True}, "failed: ValueError"), ({"yes_price_dollars": False}, "failed: ValueError"),
                       ({"count_fp": 10 ** 400}, lacking), ({}, None), ({"created_time": 5}, "failed: ValueError"),
                       ({"yes_price_dollars": "-0.0100"}, lacking), ({"trade_id": MISSING}, "failed: KeyError"),
                       ({"created_time": "2026-12-10T10:00:03"}, lacking), ({"trade_id": "\ud800"}, "failed: UnicodeEncodeError"),
                       ({"count_fp": "inf"}, lacking), ({"yes_price_dollars": "nan"}, lacking)]
        market_flaws = [({"settlement_value_dollars": "n/a"}, "failed: ValueError"), ({"settlement_value_dollars": True}, "failed: ValueError"),
                        ({"settlement_value_dollars": "0.33333"}, "settlement 0.33333 is not on the published grid"),
                        ({"settlement_value_dollars": "inf"}, "settlement inf is not on the published grid"),
                        ({"settlement_value_dollars": "nan"}, "settlement nan is not on the published grid"),
                        ({"settlement_value_dollars": "1.5000"}, unusable), ({"settlement_value_dollars": "-0.5000"}, unusable),
                        ({"ticker": ""}, unusable), ({"ticker": 7}, unusable),
                        ({"close_time": None}, "failed: AttributeError"), ({"ticker": MISSING}, "failed: KeyError"),
                        ({"close_time": same_without_zone}, "the market's close time names no zone"),
                        ({"result": "\ud800"}, "failed: UnicodeEncodeError")]
        count = len(print_flaws) + len(market_flaws) + 1
        closes = choose_windows(self.NOW, {"KXAAA15M": count}, days=1, seed=1)["KXAAA15M"]
        events = [event_ticker("KXAAA15M", close) for close in closes]
        stamp = lambda close: datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
        good = trade("x", "2026-12-10T10:00:03Z", "yes", "2.00", "0.5100", "g")
        markets, pages, expected = {}, {}, {}
        flaws = [(flaw, {}, reason) for flaw, reason in print_flaws] + [({}, flaw, reason) for flaw, reason in market_flaws] + [({}, {}, "")]
        without = lambda fields: {name: value for name, value in fields.items() if value is not MISSING}  # noqa: E731
        for event, close, (in_print, in_market, reason) in zip(events, closes, flaws):
            ticker = f"{event}-00"
            markets[event] = [without({"ticker": ticker, "close_time": stamp(close), "settlement_value_dollars": "0.0000", **in_market})]
            if in_market.get("close_time") == same_without_zone:
                markets[event][0]["close_time"] = stamp(close).removesuffix("Z")
            pages[markets[event][0].get("ticker")] = [[{**good, "ticker": ticker}, without({**good, "ticker": ticker, "trade_id": "h", **in_print})]]
            expected[event] = reason
        markets[events[-1]], expected[events[-1]] = [None], "failed: TypeError"            # an answer that is not a market at all
        sound = next(event for event, reason in expected.items() if reason is None)       # the one market without a flaw
        del expected[sound]
        reader = FakeReader(markets, pages)
        with tempfile.TemporaryDirectory() as folder:
            meta = fetch_tapes(reader, Path(folder), {"KXAAA15M": count}, days=1, seed=1, now=self.NOW)
            self.assertEqual(sorted(read_windows(Path(folder) / "windows.csv")), [f"{sound}-00"])
            self.assertEqual([(item.ticker, item.contracts, item.price) for item in read_prints(Path(folder) / "trades.csv")],
                             [(f"{sound}-00", 2.0, 0.51)] * 2)
            measured = report(Path(folder), resamples=0)
        self.assertEqual({item["event"]: item["reason"] for item in meta["skipped"]}, expected)
        self.assertEqual((meta["markets_saved"], meta["prints"], measured["markets"], measured["prints"]), (1, 2, 1, 2))
        # A market that is refused for its own listing costs no tape request; the last one is refused when its row is built.
        self.assertEqual(sum(path == "/markets/trades" for path, _ in reader.calls), len(print_flaws) + 1)

    def test_a_fetch_that_saves_nothing_is_an_error_and_keeps_the_earlier_files(self):
        close = choose_windows(self.NOW, {"KXAAA15M": 1}, days=1, seed=1)["KXAAA15M"][0]
        event = event_ticker("KXAAA15M", close)
        ticker = f"{event}-00"
        stamp = datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")
        markets = {event: [{"ticker": ticker, "close_time": stamp, "settlement_value_dollars": "0.0000"}]}
        pages = {ticker: [[trade(ticker, "2026-12-10T10:00:03Z", "yes", "1.00", "0.5000", "a")]]}

        class Refused(FakeReader):
            def get(self, path, params=None):
                raise FlowError("request refused with status 403")

        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            fetch_tapes(FakeReader(markets, pages), directory, {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW)
            names = ("fetch_meta.json", "trades.csv", "windows.csv")
            before = [(directory / name).read_bytes() for name in names]
            refusal = r"\(3 skipped, the first because: request refused with status 403\); the files in the folder were left"
            with self.assertRaisesRegex(TripError, refusal):
                fetch_tapes(Refused(markets, pages), directory, {"KXAAA15M": 3}, days=1, seed=1, now=self.NOW + 5)
            self.assertEqual(sorted(item.name for item in directory.iterdir()), list(names))
            self.assertEqual([(directory / name).read_bytes() for name in names], before)

    def test_an_interrupted_fetch_keeps_the_earlier_files(self):
        close = choose_windows(self.NOW, {"KXAAA15M": 1}, days=1, seed=1)["KXAAA15M"][0]
        event = event_ticker("KXAAA15M", close)
        ticker = f"{event}-00"
        stamp = datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")
        markets = {event: [{"ticker": ticker, "close_time": stamp, "settlement_value_dollars": "0.0000"}]}
        pages = {ticker: [[trade(ticker, "2026-12-10T10:00:03Z", "yes", "1.00", "0.5000", "a")]]}

        class Unplugged(FakeReader):
            def get(self, path, params=None):
                if path != "/markets":
                    raise KeyboardInterrupt
                return super().get(path, params)

        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            fetch_tapes(FakeReader(markets, pages), directory, {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW)
            names = ("trades.csv", "windows.csv", "fetch_meta.json")
            before = [(directory / name).read_text(encoding="utf-8") for name in names]
            with self.assertRaises(KeyboardInterrupt):
                fetch_tapes(Unplugged(markets, pages), directory, {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW + 5)
            self.assertEqual([(directory / name).read_text(encoding="utf-8") for name in names], before)
            self.assertEqual(sorted(item.name for item in directory.iterdir() if item.name not in names), ["trades.csv.part", "windows.csv.part"])
            fetch_tapes(FakeReader(markets, pages), directory, {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW + 1)
            self.assertEqual(sorted(item.name for item in directory.iterdir()), sorted(names))
            self.assertEqual(json.loads((directory / "fetch_meta.json").read_text(encoding="utf-8"))["fetched_at"], self.NOW + 1)


class DepthReader:
    """Open-market listings per series and one order book per market ticker."""

    def __init__(self, listings, books):
        self.listings, self.books, self.calls = listings, books, []

    def get(self, path, params=None):
        self.calls.append(path)
        if path == "/markets":
            return {"markets": self.listings.get(params["series_ticker"], [])}
        ticker = path.split("/")[2]
        if self.books.get(ticker) is None:
            raise FlowError("request kept failing")
        return {"orderbook_fp": self.books[ticker]}


class DepthTests(TestCase):
    BOOK = {"yes_dollars": [["0.3000", "5.00"], ["0.4800", "50.00"], ["0.4900", "120.00"], ["0.4950", "0.00"]],
            "no_dollars": [["0.4900", "40.00"], ["0.5000", "80.00"], ["0.2000", "9.00"]]}

    def test_book_top_reads_both_sides_as_yes_prices(self):
        # The best NO bid at 50 is a YES offer at 50; an emptied level is not a price.
        self.assertEqual(book_top(self.BOOK), {"yes_bid": 0.49, "bid_size": 120.0, "yes_ask": 0.5, "ask_size": 80.0,
                                               "bid_size_2c": 170.0, "ask_size_2c": 120.0})
        self.assertIsNone(book_top({"yes_dollars": [["0.4900", "0.00"]], "no_dollars": [["0.5000", "80.00"]]}))
        # Within one cent behind the best price: the level at 47 and the NO bid at 48 are two cents behind and stay out.
        deeper = {"yes_dollars": self.BOOK["yes_dollars"] + [["0.4700", "1000.00"]], "no_dollars": self.BOOK["no_dollars"] + [["0.4800", "700.00"]]}
        self.assertEqual(book_top(deeper), book_top(self.BOOK))
        with self.assertRaises(KeyError):
            book_top({"yes_dollars": []})
        with self.assertRaisesRegex(TripError, "price inf is not on the published grid"):
            book_top({"yes_dollars": [["inf", "5.00"]], "no_dollars": [["0.5000", "80.00"]]})

    def test_depth_follows_the_open_market_and_records_failures(self):
        stamp = lambda seconds: datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
        market = lambda ticker, opened, close: {"ticker": ticker, "open_time": stamp(opened), "close_time": stamp(close)}  # noqa: E731
        listings = {"KXAAA15M": [market("A-2", 1300, 2200), market("A-1", 400, 1300)],       # the later market is listed but not trading yet
                    "KXBBB15M": [market("B-9", 5000, 5900)],                                 # nothing trading
                    # Two markets trading at once: the one that closes first is read.
                    "KXCCC15M": [market("C-2", 400, 9900), market("C-1", 400, 9000)], "KXDDD15M": [market("D-1", 400, 9000)]}
        thin = {"yes_dollars": [], "no_dollars": [["0.5000", "80.00"]]}
        wide = {"yes_dollars": [["0.4000", "10.00"]], "no_dollars": [["0.5500", "30.00"]]}
        reader = DepthReader(listings, {"A-1": self.BOOK, "A-2": wide, "C-1": thin, "C-2": self.BOOK, "D-1": None})
        clock = iter([1000.0] * 4 + [1290.0] * 4 + [1300.0] * 4)       # the third read falls on the first market's close
        pauses, lines = [], []
        with tempfile.TemporaryDirectory() as folder:
            result = sample_depth(reader, Path(folder), ("KXAAA15M", "KXBBB15M", "KXCCC15M", "KXDDD15M"), samples=3, pause=20.0,
                                  sleep=pauses.append, clock=lambda: next(clock), progress=lines.append)
            rows = read_depth(Path(folder) / "depth.csv")
        self.assertEqual(pauses, [20.0, 20.0])
        self.assertEqual([(row[1], row[3]) for row in rows], [("A-1", 300.0), ("A-1", 10.0), ("A-2", 900.0)])
        self.assertEqual(rows[0][4:], (0.49, 120.0, 0.5, 80.0, 170.0, 120.0))
        self.assertEqual(rows[2][4:], (0.40, 10.0, 0.45, 30.0, 10.0, 30.0))
        self.assertEqual((result["samples"], result["books_read"]), (3, 3))
        self.assertEqual(sorted({(item["series"], item["reason"]) for item in result["failures"]}),
                         [("KXBBB15M", "no open market"), ("KXCCC15M", "one side of the book is empty"), ("KXDDD15M", "request kept failing")])
        self.assertEqual(len(result["failures"]), 9)
        # One listing per series and market change: A twice, B every time (nothing found), C and D once.
        self.assertEqual(reader.calls.count("/markets"), 2 + 3 + 1 + 1)
        self.assertEqual(lines[0], "A-1: 0.4900 x 120 / 0.5000 x 80")
        self.assertEqual(list(result["by_series"]), ["KXAAA15M"])
        self.assertEqual(list(result["by_series"]["KXAAA15M"]), [MIDDLE])
        summary = result["by_series"]["KXAAA15M"][MIDDLE]
        self.assertEqual((summary["books"], summary["markets"], summary["median_spread_cents"]), (3, 2, 1.0))
        self.assertEqual((summary["contracts_at_best"]["least"], summary["contracts_at_best"]["median"], summary["contracts_at_best"]["most"]),
                         (10.0, 80.0, 120.0))
        self.assertEqual(summary["median_contracts_within_one_cent"], 120.0)
        self.assertEqual(depth_summary(rows), result["by_series"])
        # A market that is almost decided is summarised apart: its book is not the one entries near even odds meet.
        decided = [(1.0, "A-3", "KXAAA15M", 60.0, 0.002, 90_000.0, 0.003, 700.0, 95_000.0, 4_000.0),
                   (2.0, "A-3", "KXAAA15M", 30.0, 0.89, 15.0, 0.905, 25.0, 15.0, 25.0)]
        split = depth_summary(rows + decided)["KXAAA15M"]
        self.assertEqual(split[MIDDLE], summary)
        self.assertEqual((split[TAIL]["books"], split[TAIL]["markets"], split[TAIL]["median_spread_cents"]), (2, 1, 0.8))
        self.assertEqual((split[TAIL]["contracts_at_best"]["least"], split[TAIL]["contracts_at_best"]["most"]), (15.0, 90_000.0))
        with self.assertRaises(TripError):
            sample_depth(reader, Path("unused"), (), samples=1)

    def test_depth_bands_at_their_edges_and_quartiles(self):
        book = lambda bid, ask, size: (1.0, "T", "S", 100.0, bid, size, ask, size, size, size)  # noqa: E731
        # A book from 10 to 90 cents is still in the middle; a bid just under 10 or an offer just over 90 is not.
        summary = depth_summary([book(0.10, 0.90, 10.0), book(0.099, 0.50, 99.0), book(0.50, 0.901, 99.0), book(0.40, 0.41, 20.0),
                                 book(0.40, 0.41, 30.0), book(0.40, 0.41, 40.0)])["S"]
        self.assertEqual((summary[MIDDLE]["books"], summary[TAIL]["books"]), (4, 2))
        # Sizes 10, 20, 30 and 40 on both sides: quartiles by linear interpolation between the smallest and the largest.
        best = summary[MIDDLE]["contracts_at_best"]
        self.assertEqual((best["quartile_1"], best["median"], best["quartile_3"], best["least"], best["most"]), (17.5, 25.0, 32.5, 10.0, 40.0))
        self.assertEqual(summary[MIDDLE]["median_contracts_within_one_cent"], 25.0)
        self.assertAlmostEqual(summary[MIDDLE]["median_spread_cents"], 1.0)

    def test_malformed_depth_files_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "depth.csv"
            path.write_text("observed_ts,ticker\n1,A\n", encoding="utf-8")
            with self.assertRaises(TripError):
                read_depth(path)
            path.write_text("observed_ts,ticker,series,seconds_left,yes_bid,bid_size,yes_ask,ask_size,bid_size_2c,ask_size_2c\n"
                            "1,A,S,x,0.4,1,0.5,1,1,1\n", encoding="utf-8")
            with self.assertRaises(TripError):
                read_depth(path)


class CommandTests(TestCase):
    def run_main(self, arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(arguments)
        return code, json.loads(output.getvalue())

    def test_terms_and_report_commands_print_json(self):
        code, table = self.run_main(["terms"])
        self.assertEqual((code, sorted(table)), (0, ["break_even_completion", "completion_for_0.31_cents", "no_edge_completion", "pair_net_cents"]))
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            ReportTests().write(directory, ReportTests().markets())
            code, result = self.run_main(["report", str(directory), "--thresholds", "0.02", "--lot", "5", "--delay", "0", "--queues", "7,70",
                                          "--resamples", "20", "--series", "KXAAA15M,KXBBB15M"])
            _, sides = self.run_main(["report", str(directory), "--thresholds", "0.02", "--queues", "", "--resamples", "0", "--marks", "sides"])
        self.assertEqual((code, result["markets"], result["lot"], result["delay_seconds"], result["queues"]), (0, 24, 5.0, 0.0, [7.0, 70.0]))
        self.assertEqual((result["resamples"], result["marks"], sides["resamples"], sides["marks"], sides["queues"]), (20, "last", 0, "sides", []))
        self.assertEqual({row["threshold"] for row in result["exit_first_reached"]}, {0.02})
        self.assertEqual({row["threshold"] for row in result["threshold_exits"]}, {0.02})
        self.assertEqual(list(dict.fromkeys(row["rule"] for row in result["threshold_exits"])), [THROUGH, "queue_70", "queue_7", TOUCH])

    def test_fetch_and_depth_commands_pass_their_options_on(self):
        with mock.patch.object(round_trips, "PublicReader") as reader, \
                mock.patch.object(round_trips, "fetch_tapes", return_value={"markets_saved": 3, "skipped": [{"event": "E"}]}) as fetch, \
                mock.patch.object(round_trips, "sample_depth", return_value={"books_read": 4}) as depth:
            code, printed = self.run_main(["fetch", "folder", "--plan", "KXAAA15M=2,KXBBB15M=1", "--days", "3", "--seed", "9", "--listed"])
            self.assertEqual((code, printed), (0, {"markets_saved": 3, "skipped": 1}))
            self.assertEqual(fetch.call_args.args[1:], (Path("folder"), {"KXAAA15M": 2, "KXBBB15M": 1}))
            self.assertEqual({name: fetch.call_args.kwargs[name] for name in ("days", "seed", "listed")}, {"days": 3, "seed": 9, "listed": True})
            code, printed = self.run_main(["depth", "folder", "--series", "KXAAA15M,KXBBB15M", "--samples", "7", "--pause", "1.5"])
            self.assertEqual((code, printed), (0, {"books_read": 4}))
            self.assertEqual(depth.call_args.args[1:], (Path("folder"), ("KXAAA15M", "KXBBB15M")))
            self.assertEqual({name: depth.call_args.kwargs[name] for name in ("samples", "pause")}, {"samples": 7, "pause": 1.5})
            # Both wait out the venue's stated rate-limit reset many times before giving a request up.
            self.assertEqual([call.kwargs for call in reader.call_args_list], [{"tries": 60}, {"tries": 60}])
            self.assertEqual(inspect.signature(fetch_tapes).parameters["listed"].default, False)

    def test_commands_default_to_the_settings_the_note_reports(self):
        self.assertEqual((round_trips.QUEUES, round_trips.HORIZONS, LEAST_WINDOWS), ((10.0, 100.0, 1000.0), (1.0, 5.0, 30.0), 10))
        with mock.patch.object(round_trips, "PublicReader"), \
                mock.patch.object(round_trips, "fetch_tapes", return_value={"skipped": []}) as fetch, \
                mock.patch.object(round_trips, "sample_depth", return_value={}) as depth, \
                mock.patch.object(round_trips, "report", return_value={}) as show:
            self.run_main(["fetch", "folder", "--plan", "KXAAA15M=2"])
            self.run_main(["depth", "folder", "--series", "KXAAA15M"])
            self.run_main(["report", "folder"])
        self.assertEqual({name: fetch.call_args.kwargs[name] for name in ("days", "seed", "listed")}, {"days": 7, "seed": 0, "listed": False})
        self.assertEqual({name: depth.call_args.kwargs[name] for name in ("samples", "pause")}, {"samples": 12, "pause": 20.0})
        self.assertEqual((show.call_args.args, show.call_args.kwargs),
                         ((Path("folder"),), {"thresholds": (0.01, 0.02, 0.05), "lot": 100.0, "delay": 0.25, "queues": (10.0, 100.0, 1000.0),
                                              "resamples": 1000, "series": (), "marks": "last"}))
        for name, default in (("thresholds", (0.01, 0.02, 0.05)), ("lot", 100.0), ("delay", 0.25), ("queues", (10.0, 100.0, 1000.0)),
                              ("resamples", 1000), ("seed", 0), ("series", ()), ("marks", "last")):
            self.assertEqual(inspect.signature(report).parameters[name].default, default)

    def test_bad_plans_are_refused(self):
        for plan in ("KXBTC15M", "KXBTC15M=0", "=3", "KXBTC15M=x"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                main(["fetch", "unused", "--plan", plan])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            main(["depth", "unused"])                    # a series has to be named
