from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from kalshiquant.fees import rounded_cash_change
from kalshiquant.liquidation import estimate_exit, midpoint_value
from kalshiquant.maker_backtest import backtest_maker
from kalshiquant.models import ModelError
from test_capture_backtest import events_for, snapshot, trade


class CashRoundingTests(TestCase):
    def test_published_fee_rounding_example_without_rebates(self):
        result = rounded_cash_change(D("-.055"), D(".00363825"), D(".01"))
        self.assertEqual(result["trade_fee"], D(".003639"))
        self.assertEqual(result["cash_change"], D("-.06"))
        self.assertEqual(result["fee"], D(".005"))

    def test_sell_revenue_rounds_down_after_fees(self):
        result = rounded_cash_change(D(".45"), D(".017325"), D(".0001"))
        self.assertEqual(result["cash_change"], D(".4326"))
        self.assertEqual(result["fee"], D(".0174"))
        self.assertEqual(result["rounding_fee"], D(".000075"))


class LiquidationTests(TestCase):
    def test_cash_and_matched_pairs_have_known_value_without_quotes(self):
        self.assertEqual(midpoint_value(D("100"), {"yes": D("0"), "no": D("0")}, None), D("100"))
        self.assertEqual(midpoint_value(D("99"), {"yes": D("1"), "no": D("1")}, None), D("100"))
        self.assertIsNone(midpoint_value(D("99"), {"yes": D("1"), "no": D("0")}, None))
    def exit(self, book=None, holdings=None, **kwargs):
        return estimate_exit(book or snapshot(1)["orderbook_response"], holdings or {"yes": D("1"), "no": D("0")},
                             kwargs.pop("fee_rate", D("0")), D("1"), D(".0001"), **kwargs)

    def test_exit_walks_best_bids_then_deeper_prices(self):
        book = snapshot(1)["orderbook_response"]
        book["orderbook_fp"]["yes_dollars"] = [[".40", "2"], [".45", "1"]]
        result = self.exit(book, {"yes": D("2"), "no": D("0")})
        self.assertTrue(result["complete"])
        self.assertEqual(result["net_proceeds"], D(".85"))
        self.assertEqual([fill["price"] for fill in result["fills"]], [D(".45"), D(".40")])

    def test_insufficient_depth_retains_unsold_positions(self):
        result = self.exit(holdings={"yes": D("3"), "no": D("0")})
        self.assertFalse(result["complete"])
        self.assertEqual(result["remaining"]["yes"], D("1"))

    def test_closed_crossed_and_zero_bid_books_do_not_invent_exits(self):
        closed = self.exit(market_open=False)
        self.assertFalse(closed["complete"])
        book = snapshot(1, ".60", ".50")["orderbook_response"]
        crossed = self.exit(book)
        self.assertTrue(crossed["crossed_book"])
        self.assertEqual(crossed["fills"], [])
        book = snapshot(1, "0", ".55")["orderbook_response"]
        self.assertFalse(self.exit(book)["complete"])

    def test_yes_and_no_holdings_use_their_own_bids(self):
        result = self.exit(holdings={"yes": D("1"), "no": D("1")})
        self.assertEqual(result["net_proceeds"], D(".90"))
        self.assertEqual([fill["side"] for fill in result["fills"]], ["yes", "no"])

    def test_invalid_holdings_and_fee_assumptions_are_rejected(self):
        for holdings in ({"yes": D("-.1"), "no": D("0")}, {"yes": D(".001"), "no": D("0")}, {"yes": D("NaN"), "no": D("0")}):
            with self.assertRaises(ModelError): self.exit(holdings=holdings)
        with self.assertRaises(ModelError): self.exit(fee_rate=D("NaN"))

    def test_midpoint_gain_can_be_an_exit_loss_after_spread_and_fees(self):
        path = Path(__file__).resolve().parents[1] / "examples/maker-capture.jsonl"
        report = backtest_maker(path)
        self.assertGreater(D(report["simulated_midpoint_pnl"]), 0)
        self.assertTrue(report["book_exit"]["complete"])
        self.assertEqual(D(report["simulated_book_exit_pnl"]), D("-.0836"))

    def test_matched_positions_keep_their_value_after_the_book_disappears(self):
        empty = snapshot(15)
        empty["orderbook_response"]["orderbook_fp"] = {"yes_dollars": [], "no_dollars": []}
        frames = [(snapshot(1), []), (snapshot(5), [trade("yes", 3), trade("no", 4, price=".53", direction="yes")]),
                  (empty, [])]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
            report = backtest_maker(path)
        self.assertEqual(D(report["simulated_midpoint_pnl"]), D(".0512"))
        self.assertFalse(report["book_exit"]["complete"])
        self.assertIsNone(report["simulated_book_exit_pnl"])
