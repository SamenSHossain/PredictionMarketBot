from decimal import Decimal as D
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from unittest import TestCase

from kalshiquant.fill_queue import FillQueue
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.models import ModelError
from test_capture_backtest import events_for, snapshot, trade


class FillQueueTests(TestCase):
    def test_matching_better_price_reduces_queue_without_filling_our_order(self):
        queue = FillQueue.from_book([[".49", "2"], [".47", "1"]], D(".47"), D("1"), "price_levels")
        self.assertEqual(queue.consume(D(".49"), D("3")), (D("2"), D("0")))
        self.assertEqual(queue.consume(D(".47"), D("1.5")), (D("1"), D(".5")))

    def test_unknown_better_price_does_not_remove_known_queue(self):
        queue = FillQueue.from_book([[".49", "2"]], D(".47"), D("1"), "price_levels")
        self.assertEqual(queue.consume(D(".48"), D("100")), (D("0"), D("0")))
        self.assertEqual(queue.consume(D(".47"), D("1")), (D("1"), D("0")))
        self.assertEqual(queue.levels[D(".49")], D("1"))

    def test_strict_model_preserves_original_fill_assumption(self):
        queue = FillQueue.from_book([[".49", "2"]], D(".47"), D("1"), "strict")
        self.assertEqual(queue.consume(D(".49"), D("100")), (D("0"), D("0")))
        self.assertEqual(queue.consume(D(".47"), D("3")), (D("2"), D("1")))

    def test_levels_merge_and_round_conservatively_with_queue_stress(self):
        queue = FillQueue.from_book([[".49", ".01"], [".49", ".02"], [".45", "100"]],
                                    D(".47"), D("1.5"), "price_levels")
        self.assertEqual(queue.levels, {D(".49"): D(".05")})
        with self.assertRaises(ModelError):
            FillQueue.from_book([], D(".47"), D("1"), "optimistic")

    def test_seeded_trade_sequences_never_create_queue_credit_or_volume(self):
        for seed in range(100):
            rng = random.Random(seed)
            for model in ("strict", "price_levels"):
                queue = FillQueue.from_book([[".49", "2"], [".48", "1"], [".47", ".5"]], D(".47"), D("1.5"), model)
                initial = sum(queue.levels.values(), D("0"))
                total = D("0")
                for _ in range(50):
                    price = D(rng.choice([".46", ".47", ".48", ".49", ".50"]))
                    quantity = D(rng.choice([".01", ".25", "1", "10"]))
                    consumed, available = queue.consume(price, quantity)
                    total += consumed
                    self.assertGreaterEqual(consumed, 0)
                    self.assertGreaterEqual(available, 0)
                    self.assertLessEqual(consumed + available, quantity)
                    self.assertEqual(total + sum(queue.levels.values(), D("0")), initial)
                    if price > queue.limit:
                        self.assertEqual(available, 0)


class BacktestQualityTests(TestCase):
    def replay(self, frames, **kwargs):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
            return backtest_maker(path, **kwargs)

    def test_queue_model_changes_only_eligible_forward_fills(self):
        frames = [(snapshot(1, ".49", ".51"), []),
                  (snapshot(5, ".49", ".51"), [trade("better", 3, price=".49", quantity="2"), trade("ours", 4)])]
        strict = self.replay(frames)
        levels = self.replay(frames, policy=SimulationPolicy(queue_model="price_levels"))
        self.assertEqual(strict["fill_count"], 0)
        self.assertEqual(levels["fill_count"], 1)
        self.assertEqual(levels["fills"][0]["trade_id"], "ours")
        self.assertEqual(levels["trade_filters"]["better_price_queue"], 1)

    def test_complementary_no_prices_use_the_same_priority_rules(self):
        frames = [(snapshot(1, ".49", ".51"), []),
                  (snapshot(5, ".49", ".51"), [trade("better", 3, price=".51", quantity="2", direction="yes"),
                                                    trade("ours", 4, price=".53", direction="yes")])]
        report = self.replay(frames, policy=SimulationPolicy(queue_model="price_levels"))
        self.assertEqual(report["holdings"], {"yes": "0", "no": "1"})

    def test_late_price_observation_is_not_a_ten_second_markout(self):
        report = self.replay([(snapshot(1), []), (snapshot(5), [trade("fill", 3)]), (snapshot(25), [])])
        self.assertIsNone(report["mean_markout_after_fees"])
        self.assertEqual(report["missing_markouts"]["missed_window"], 1)

    def test_gap_invalidates_pending_price_checks(self):
        report = self.replay([(snapshot(1), []), (snapshot(5), [trade("fill", 3)]), None, (snapshot(15), [])])
        self.assertIsNone(report["mean_markout_after_fees"])
        self.assertEqual(report["missing_markouts"]["data_gap"], 1)

    def test_timely_markout_and_unfinished_markout_are_distinct(self):
        frames = [(snapshot(1), []), (snapshot(5), [trade("fill", 3)])]
        pending = self.replay(frames)
        marked = self.replay(frames + [(snapshot(15), [])])
        self.assertEqual(pending["missing_markouts"]["pending"], 1)
        self.assertIsNotNone(marked["mean_markout_after_fees"])
        self.assertEqual(marked["fills"][0]["markout_status"], "observed")
