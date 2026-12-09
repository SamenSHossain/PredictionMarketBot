from dataclasses import replace
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from kalshiquant.market_maker import QuotePolicy, plan_quotes
from kalshiquant.maker_backtest import backtest_maker
from kalshiquant.models import ModelError
from test_capture_backtest import events_for, snapshot, trade


class InventoryQuoteTests(TestCase):
    def setUp(self):
        self.policy = QuotePolicy(inventory_skew=D(".03"), inventory_edge_relief=D(".04"))

    def test_relief_improves_only_the_fully_reducing_side(self):
        plain, _ = plan_quotes(snapshot(1), D("1"), replace(self.policy, inventory_edge_relief=D("0")))
        relieved, _ = plan_quotes(snapshot(1), D("1"), self.policy)
        old = {leg["side"]: leg for leg in plain["legs"]}
        new = {leg["side"]: leg for leg in relieved["legs"]}
        self.assertLess(new["no"]["yes_price"], old["no"]["yes_price"])
        self.assertEqual(new["yes"]["price"], old["yes"]["price"])
        self.assertTrue(new["no"]["risk_reducing"])
        self.assertEqual(new["no"]["minimum_required_edge"], D("-.01"))
        self.assertGreaterEqual(new["no"]["estimated_edge"], D("-.01"))

    def test_short_inventory_gets_the_symmetric_reducing_bid(self):
        plan, _ = plan_quotes(snapshot(1), D("-1"), self.policy)
        bid = next(leg for leg in plan["legs"] if leg["side"] == "yes")
        self.assertTrue(bid["risk_reducing"])
        self.assertEqual(bid["yes_price"], D(".50"))

    def test_no_relief_for_flat_positions_or_orders_crossing_through_zero(self):
        for inventory in (D("0"), D(".5"), D("-.5")):
            plan, _ = plan_quotes(snapshot(1), inventory, self.policy)
            for leg in plan["legs"]:
                self.assertFalse(leg["risk_reducing"])
                self.assertEqual(leg["minimum_required_edge"], self.policy.min_edge)

    def test_caps_passive_prices_and_cost_bounds_hold_over_inventory_grid(self):
        for raw in range(-20, 21):
            inventory = D(raw) / 10
            plan, _ = plan_quotes(snapshot(1), inventory, self.policy)
            for leg in plan["legs"]:
                next_inventory = inventory + (1 if leg["side"] == "yes" else -1)
                self.assertLessEqual(abs(next_inventory), self.policy.max_inventory)
                self.assertGreaterEqual(leg["estimated_edge"], leg["minimum_required_edge"])
                self.assertGreaterEqual(leg["minimum_required_edge"], self.policy.min_edge - self.policy.inventory_edge_relief)
                if leg["side"] == "yes": self.assertLess(leg["yes_price"], D(".55"))
                else: self.assertGreater(leg["yes_price"], D(".45"))

    def test_inventory_relief_is_explicit_and_bounded(self):
        self.assertEqual(QuotePolicy().inventory_edge_relief, D("0"))
        for value in (D("-.01"), D(".11"), D("NaN")):
            with self.assertRaises(ModelError):
                QuotePolicy(inventory_edge_relief=value)

    def test_reducing_position_changes_exposure_and_can_give_up_profit(self):
        for bid, ask, favor_relief in ((".25", ".35", True), (".65", ".75", False)):
            frames = [(snapshot(1), []), (snapshot(5), [trade("entry", 3)]),
                      (snapshot(9), [trade("exit", 7, price=".50", direction="yes")]),
                      (snapshot(15, bid, ask), [])]
            with TemporaryDirectory() as directory:
                path = Path(directory) / "capture.jsonl"
                path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
                control = backtest_maker(path, replace(self.policy, inventory_edge_relief=D("0")))
                relief = backtest_maker(path, self.policy)
            self.assertEqual(control["holdings"]["yes"], "1")
            self.assertEqual(relief["net_yes_inventory"], "0")
            self.assertEqual(D(relief["inventory_abs_seconds"]), D("4"))
            self.assertEqual(D(control["inventory_abs_seconds"]), D("12"))
            if favor_relief:
                self.assertGreater(D(relief["simulated_midpoint_pnl"]), D(control["simulated_midpoint_pnl"]))
            else:
                self.assertLess(D(relief["simulated_midpoint_pnl"]), D(control["simulated_midpoint_pnl"]))

    def test_trade_from_previous_http_read_is_explicitly_excluded(self):
        frames = [(snapshot(1), []), (snapshot(5), []),
                  (snapshot(9), [trade("overlap", 4.95), trade("forward", 7)])]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
            report = backtest_maker(path)
        self.assertEqual(report["trade_filters"]["response_overlap"], 1)
        self.assertEqual([fill["trade_id"] for fill in report["fills"]], ["forward"])
        self.assertEqual(D(report["inventory_abs_seconds"]), D("2"))
