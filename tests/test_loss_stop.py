from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.market_maker import QuotePolicy
from kalshiquant.models import ModelError
from test_capture_backtest import events_for, snapshot, trade


class LossStopTests(TestCase):
    def replay(self, frames, policy):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
            # Keep volatility widening out of this focused risk-stop test.
            return backtest_maker(path, QuotePolicy(volatility_multiplier=D("0")), policy)

    def frames(self, last_trade):
        return [(snapshot(1), []), (snapshot(5, ".25", ".35"), [trade("entry", 3)]),
                (snapshot(9, ".25", ".35"), []), (snapshot(13, ".25", ".35"), [last_trade])]

    def test_stop_blocks_added_risk_after_an_observed_loss(self):
        frames = self.frames(trade("add", 11, price=".26"))
        control = self.replay(frames, SimulationPolicy())
        stopped = self.replay(frames, SimulationPolicy(loss_stop=D(".10")))
        self.assertEqual(control["holdings"]["yes"], "2")
        self.assertEqual(stopped["holdings"]["yes"], "1")
        self.assertEqual(stopped["loss_stop"]["triggered_at"], "2026-12-08T12:00:05+00:00")
        self.assertGreater(stopped["loss_stop"]["risk_legs_suppressed"], 0)

    def test_stop_still_allows_a_fully_reducing_order(self):
        report = self.replay(self.frames(trade("reduce", 11, price=".32", direction="yes")),
                             SimulationPolicy(loss_stop=D(".10")))
        self.assertEqual(report["net_yes_inventory"], "0")
        self.assertIn("reduce", [fill["trade_id"] for fill in report["fills"]])
        self.assertLess(D(report["simulated_midpoint_pnl"]), 0)

    def test_stop_is_not_a_guarantee_that_final_losses_equal_the_threshold(self):
        frames = self.frames(trade("ignored", 11, price=".80", direction="yes"))
        frames.append((snapshot(17, ".05", ".15"), []))
        report = self.replay(frames, SimulationPolicy(loss_stop=D(".10")))
        self.assertLess(D(report["simulated_midpoint_pnl"]), D("-.10"))
        self.assertEqual(report["holdings"]["yes"], "1")

    def test_stop_does_not_rearm_after_the_price_recovers(self):
        frames = self.frames(trade("miss", 11, price=".8", direction="yes"))
        frames.extend([(snapshot(17), []), (snapshot(21), []), (snapshot(25), [trade("later_add", 23, price=".46")])])
        report = self.replay(frames, SimulationPolicy(loss_stop=D(".10")))
        self.assertNotIn("later_add", [fill["trade_id"] for fill in report["fills"]])
        self.assertIsNotNone(report["loss_stop"]["triggered_at"])

    def test_default_is_disabled_and_invalid_thresholds_fail(self):
        self.assertEqual(SimulationPolicy().loss_stop, 0)
        for value in (D("-.01"), D("101"), D("NaN")):
            with self.assertRaises(ModelError): SimulationPolicy(loss_stop=value)

    def test_partial_position_can_exit_without_crossing_through_zero(self):
        frames = [(snapshot(1), []), (snapshot(5, ".25", ".35"), [trade("partial", 3, quantity=".25")]),
                  (snapshot(9, ".25", ".35"), []),
                  (snapshot(13, ".25", ".35"), [trade("reduce", 11, price=".33", direction="yes", quantity="10")])]
        report = self.replay(frames, SimulationPolicy(loss_stop=D(".02")))
        self.assertEqual(report["net_yes_inventory"], "0.00")
        reducing = next(fill for fill in report["fills"] if fill["trade_id"] == "reduce")
        self.assertEqual(D(reducing["quantity"]), D(".25"))
        self.assertGreater(report["loss_stop"]["partial_reduction_quotes"], 0)

    def test_same_price_resting_order_is_replaced_when_exit_size_shrinks(self):
        # Coarse balance rounding can trigger a stop even with an unchanged book.
        # The old one-contract ask must not survive a new .01-contract exit plan.
        frames = [(snapshot(1), []), (snapshot(5), [trade("partial", 3, quantity=".01")]),
                  (snapshot(9), [trade("reduce", 7, price=".53", direction="yes", quantity="10")])]
        report = self.replay(frames, SimulationPolicy(loss_stop=D(".001"), fee_rounding=D(".01")))
        self.assertEqual(D(report["net_yes_inventory"]), D("0"))
        reducing = next(fill for fill in report["fills"] if fill["trade_id"] == "reduce")
        self.assertEqual(D(reducing["quantity"]), D(".01"))
        self.assertGreaterEqual(report["quotes_replaced"], 2)
