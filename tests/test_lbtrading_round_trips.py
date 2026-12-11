"""Offline checks of the round-trip study (synthetic tapes and a fake reader)."""

import contextlib
import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import random
import sys
import tempfile
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from taker_flow import FlowError, Print  # noqa: E402
from round_trips import (  # noqa: E402
    BOUGHT, EARLY, HOLD, LAST, LATE, LEAST_WINDOWS, MIDDLE, SOLD, TAIL, THROUGH, TOUCH, TripError, Window, book_top,
    break_even_completion, choose_windows, depth_summary, event_ticker, exit_order, fetch_tapes, main, maker_account, maker_fee,
    no_edge_completion, pair_net, queue_rule, read_depth, read_windows, replay, report, required_completion, sample_depth,
    smallest_threshold, tapes, terms, trip_value,
)

# Columns of a replay cell: entries, contracts, no-edge contracts, then (filled, result) at 1 s, 5 s, 30 s and the
# close, then what the same contracts were worth with no exit at those four times.
FILLED, RESULT, HELD = (3, 5, 7, 9), (4, 6, 8, 10), (11, 12, 13, 14)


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
        for bad in ((0.0, 0.01, True), (0.5, 0.0, True), (0.98, 0.02, True), (0.02, 0.02, False)):
            with self.assertRaises(TripError):
                no_edge_completion(*bad)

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
            pr(70, True, 12, 0.47)]      # maker sells 12: 7 close the rest, 5 open a short

    def test_newest_first_pairs_quick_round_trips(self):
        account = maker_account(self.TAPE, 1.0)
        # 8 sold at 51: 5 against the 48 lot, 3 against the 50 lot. Then 7 sold at 47 against the 50 lot.
        self.assertAlmostEqual(account["margin"], 5 * 0.03 + 3 * 0.01 + 7 * -0.03)
        self.assertEqual((account["contracts"], account["paired"], account["open"]), (35.0, 15.0, 5.0))
        self.assertAlmostEqual(account["open_result"], 5 * (0.47 - 1.0))
        self.assertEqual(account["paired_within"], {"1s": 5.0, "10s": 8.0, "60s": 8.0})

    def test_oldest_first_moves_result_between_the_parts_only(self):
        first, last = maker_account(self.TAPE, 1.0, oldest_first=True), maker_account(self.TAPE, 1.0)
        # 8 sold at 51 against the 50 lot; 12 sold at 47: 2 against 50, 5 against 48, 5 open.
        self.assertAlmostEqual(first["margin"], 8 * 0.01 + 2 * -0.03 + 5 * -0.01)
        self.assertEqual(first["paired_within"], {"1s": 0.0, "10s": 8.0, "60s": 8.0})
        self.assertAlmostEqual(first["margin"] + first["open_result"], last["margin"] + last["open_result"])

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
        for bad in ({"thresholds": ()}, {"thresholds": (0.0,)}, {"thresholds": (0.01,), "lot": 0}, {"thresholds": (0.01,), "delay": -1},
                    {"thresholds": (0.01,), "queues": (0,)}, {"thresholds": (0.01,), "horizons": (0.0,)}):
            with self.assertRaises(TripError):
                replay(tape, self.WINDOW, **bad)

    def test_replay_equals_a_print_by_print_recount(self):
        # Random tape on a one-cent grid with tied instants; every cell is recomputed by walking all later prints.
        rng = random.Random(5)
        level, tape = 50, []
        for seconds in sorted(rng.randrange(0, 7200) / 8 for _ in range(400)):
            level = min(97, max(3, level + rng.choice((-2, -1, -1, 0, 0, 1, 1, 2))))
            tape.append(pr(seconds, rng.random() < 0.5, rng.randrange(1, 30_000) / 100, level / 100))
        window = Window("S", 900.0, float(rng.random() < 0.5))
        thresholds, queues, lot, delay, horizons = (0.01, 0.03), (50.0, 500.0), 100.0, 0.25, (1.0, 5.0, 30.0)
        expected = {}
        for item in tape:
            bought, size = not item.yes, min(item.contracts, lot)
            sign = 1 if bought else -1
            left = window.close - item.seconds
            where = (BOUGHT if bought else SOLD, MIDDLE if 0.10 <= item.price <= 0.90 else TAIL, EARLY if left > 300 else LATE if left > 60 else LAST)
            states = []         # per valuation time: value of an open contract, prints that came while the exit rested
            for offset in [delay + horizon for horizon in horizons] + [float("inf")]:
                until = item.seconds + offset
                seen = [other for other in tape if other.seconds <= until]
                mark = window.settlement if until >= window.close else seen[-1].price
                states.append((sign * (mark - item.price), [other for other in seen if other.seconds > item.seconds + delay]))
            hold = expected.setdefault((None, HOLD, *where), [0.0] * 15)
            hold[0] += 1
            hold[1] += size
            for position, (value, _) in enumerate(states):
                hold[RESULT[position]] += size * value
                hold[HELD[position]] += size * value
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
                        cell[RESULT[position]] += filled * threshold + (size - filled) * value
                        cell[HELD[position]] += size * value
        cells = replay(tape, window, thresholds, lot=lot, delay=delay, horizons=horizons, queues=queues)
        self.assertEqual(sorted(cells, key=repr), sorted(expected, key=repr))
        for key, want in expected.items():
            self.assertEqual(len(cells[key]), len(want))
            for got, value in zip(cells[key], want):
                self.assertAlmostEqual(got, value, places=6, msg=key)
        self.assertGreater(len(expected), 40)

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

    def test_fetch_saves_only_complete_settled_tapes_oldest_first(self):
        closes = choose_windows(self.NOW, {"KXAAA15M": 5}, days=1, seed=1)["KXAAA15M"]
        stamp = lambda close: datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
        events = [event_ticker("KXAAA15M", close) for close in closes]
        market = lambda number, **changes: {"ticker": f"{events[number]}-00", "close_time": stamp(closes[number]), "open_time": "o",  # noqa: E731
                                            "result": "yes", "settlement_value_dollars": "1.0000", **changes}
        markets = {events[0]: [market(0)], events[1]: [market(1)],
                   events[2]: [market(2, settlement_value_dollars=None)],
                   events[3]: [market(3, close_time=stamp(closes[3] + 900))]}       # events[4] is not listed
        good, torn = f"{events[0]}-00", f"{events[1]}-00"
        pages = {good: [[trade(good, "2026-12-10T10:00:03Z", "yes", "2.00", "0.5100", "c"),
                         trade(good, "2026-12-10T10:00:02Z", "no", "1.50", "0.5000", "b")],
                        [trade(good, "2026-12-10T10:00:02Z", "no", "1.50", "0.5000", "b"),
                         trade(good, "2026-12-10T10:00:01Z", "yes", "0.25", "0.0050", "a")]],
                 torn: [[trade(torn, "2026-12-10T10:00:03Z", "yes", "2.00", "0.5100", "z")], []]}
        reader = FakeReader(markets, pages, broken={(torn, 1)})
        lines = []
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            meta = fetch_tapes(reader, directory, {"KXAAA15M": 5}, days=1, seed=1, now=self.NOW, progress=lines.append)
            with open(directory / "trades.csv", newline="", encoding="utf-8") as handle:
                rows = list(csv.reader(handle))
            with open(directory / "windows.csv", newline="", encoding="utf-8") as handle:
                listing = list(csv.DictReader(handle))
            saved = json.loads((directory / "fetch_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(read_windows(directory / "windows.csv")), [good])
        self.assertEqual(rows[0], ["slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price", "trade_id"])
        self.assertEqual([row[-1] for row in rows[1:]], ["a", "b", "c"])                   # oldest first, repeat dropped
        self.assertEqual(rows[1][:6], [str(closes[0]), "2026-12-10T10:00:01Z", good, "yes", "0.25", "0.0050"])
        self.assertEqual([(row["ticker"], row["series"], row["close_ts"], row["prints"], row["pages"]) for row in listing],
                         [(good, "KXAAA15M", str(closes[0]), "3", "2")])
        self.assertEqual(meta, saved)
        self.assertEqual((meta["markets_saved"], meta["prints"], meta["requests"], meta["fetched_at"], meta["seed"]), (1, 3, 9, self.NOW, 1))
        self.assertEqual(sorted(item["reason"] for item in meta["skipped"]),
                         ["closed at another time", "failed: FlowError", "not listed", "not settled"])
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
            meta = fetch_tapes(FakeReader(markets, pages), Path(folder), {"KXAAA15M": 1}, days=1, seed=1, now=self.NOW, max_pages=3)
            self.assertEqual(read_windows(Path(folder) / "windows.csv"), {})
        self.assertEqual((meta["markets_saved"], meta["skipped"]), (0, [{"event": event, "reason": "failed: FlowError"}]))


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
        with self.assertRaises(KeyError):
            book_top({"yes_dollars": []})

    def test_depth_follows_the_open_market_and_records_failures(self):
        stamp = lambda seconds: datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
        market = lambda ticker, opened, close: {"ticker": ticker, "open_time": stamp(opened), "close_time": stamp(close)}  # noqa: E731
        listings = {"KXAAA15M": [market("A-2", 1300, 2200), market("A-1", 400, 1300)],       # the later market is listed but not trading yet
                    "KXBBB15M": [market("B-9", 5000, 5900)],                                 # nothing trading
                    "KXCCC15M": [market("C-1", 400, 9000)], "KXDDD15M": [market("D-1", 400, 9000)]}
        thin = {"yes_dollars": [], "no_dollars": [["0.5000", "80.00"]]}
        wide = {"yes_dollars": [["0.4000", "10.00"]], "no_dollars": [["0.5500", "30.00"]]}
        reader = DepthReader(listings, {"A-1": self.BOOK, "A-2": wide, "C-1": thin, "D-1": None})
        clock = iter([1000.0] * 4 + [1290.0] * 4 + [1310.0] * 4)
        pauses, lines = [], []
        with tempfile.TemporaryDirectory() as folder:
            result = sample_depth(reader, Path(folder), ("KXAAA15M", "KXBBB15M", "KXCCC15M", "KXDDD15M"), samples=3, pause=20.0,
                                  sleep=pauses.append, clock=lambda: next(clock), progress=lines.append)
            rows = read_depth(Path(folder) / "depth.csv")
        self.assertEqual(pauses, [20.0, 20.0])
        self.assertEqual([(row[1], row[3]) for row in rows], [("A-1", 300.0), ("A-1", 10.0), ("A-2", 890.0)])
        self.assertEqual(rows[0][4:], (0.49, 120.0, 0.5, 80.0, 170.0, 120.0))
        self.assertEqual(rows[2][4:], (0.40, 10.0, 0.45, 30.0, 10.0, 30.0))
        self.assertEqual((result["samples"], result["books_read"]), (3, 3))
        self.assertEqual(sorted({(item["series"], item["reason"]) for item in result["failures"]}),
                         [("KXBBB15M", "no open market"), ("KXCCC15M", "one side of the book is empty"), ("KXDDD15M", "failed: FlowError")])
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
        self.assertEqual((code, result["markets"], result["lot"], result["delay_seconds"], result["queues"]), (0, 24, 5.0, 0.0, [7.0, 70.0]))
        self.assertEqual({row["threshold"] for row in result["threshold_exits"]}, {0.02})
        self.assertEqual(list(dict.fromkeys(row["rule"] for row in result["threshold_exits"])), [THROUGH, "queue_70", "queue_7", TOUCH])

    def test_bad_plans_are_refused(self):
        for plan in ("KXBTC15M", "KXBTC15M=0", "=3", "KXBTC15M=x"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                main(["fetch", "unused", "--plan", plan])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            main(["depth", "unused"])                    # a series has to be named
