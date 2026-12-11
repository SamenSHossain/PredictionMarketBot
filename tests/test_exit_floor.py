"""The per-fill exit floor (ADR-035), its round-trip records and queue position at fill."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from kalshiquant.capture import PRODUCTION_URL
from kalshiquant.cli import main
from kalshiquant.experiments import ExperimentError, load_experiment, validate_config
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.market_maker import QuotePolicy, exit_floor
from kalshiquant.models import ModelError


BASE = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
FLOOR = QuotePolicy(exit_floor=D("0.01"))


def stamp(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def snapshot(second, bid, ask, depth="2"):
    return {"schema_version": 1, "source": "kalshi", "ticker": "TEST", "rest_base_url": PRODUCTION_URL,
            "book_requested_at": stamp(second - .1), "observed_at": stamp(second),
            "market": {"ticker": "TEST", "status": "active", "notional_value_dollars": "1", "close_time": stamp(3600)},
            "orderbook_response": {"orderbook_fp": {"yes_dollars": [[bid, depth]], "no_dollars": [[str(1 - D(ask)), depth]]}}}


def trade(identity, second, price, quantity="1", direction="no"):
    """``direction`` is the taker's outcome: a NO taker sells YES into our YES bid."""
    return {"trade_id": identity, "ticker": "TEST", "yes_price_dollars": price, "no_price_dollars": str(1 - D(price)),
            "count_fp": quantity, "created_time": stamp(second), "taker_outcome_side": direction,
            "taker_book_side": "bid" if direction == "yes" else "ask", "is_block_trade": False}


def capture(frames):
    events = [{"schema_version": 1, "type": "capture_start", "recorded_at": stamp(0), "ticker": "TEST",
               "source_url": PRODUCTION_URL, "samples_requested": len(frames), "interval_seconds": 4,
               "trade_window_start": stamp(0)}]
    previous = stamp(0)
    for sequence, (book, trades) in enumerate(frames, 1):
        events.append({"schema_version": 1, "recorded_at": stamp(sequence), "sequence": sequence, "type": "market_frame",
                       "snapshot": book, "trades": trades, "trade_window_start": previous,
                       "trade_window_end": book["book_requested_at"], "trade_coverage_complete": True,
                       "late_trades_excluded": 0})
        previous = book["book_requested_at"]
    events.append({"schema_version": 1, "type": "capture_end", "recorded_at": stamp(len(frames) + 1),
                   "summary": {"ticker": "TEST", "complete": True, "reason": "completed", "succeeded": len(frames),
                               "failed": 0}})
    return "".join(json.dumps(event) + "\n" for event in events)


def plan(*legs, reference="0.50"):
    return {"action": "quote", "reason": "quotes_ready", "reference": D(reference),
            "legs": [{"side": side, "yes_price": D(price) if side == "yes" else 1 - D(price), "price": D(price),
                      "quantity": 1} for side, price in legs]}


class ExitFloorRuleTest(TestCase):
    def test_off_by_default_and_without_entries_or_exit_leg(self):
        quotes = plan(("yes", "0.47"), ("no", "0.52"))
        self.assertIs(exit_floor(quotes, [D("0.47")], "yes", QuotePolicy())[0], quotes)
        self.assertEqual(exit_floor(quotes, [], "yes", FLOOR), (quotes, None))
        only_bid = plan(("yes", "0.47"))
        self.assertEqual(exit_floor(only_bid, [D("0.47")], "yes", FLOOR), (only_bid, None))
        with self.assertRaises(ModelError):
            exit_floor(quotes, [D("0.47")], "both", FLOOR)

    def test_the_quote_is_kept_when_it_already_lies_beyond_the_floor(self):
        result, index = exit_floor(plan(("yes", "0.46"), ("no", "0.48")), [D("0.47")], "yes", FLOOR)
        leg = result["legs"][1]
        self.assertEqual((index, leg["price"], leg["exit_basis"], leg["exit_entry_price"]), (0, D("0.48"), "quote", D("0.47")))

    def test_after_an_adverse_move_the_exit_is_held_at_the_floor_in_its_place(self):
        # YES was bought at 0.47 and fair value fell to 0.40: the planner would sell YES at 0.43 (NO at 0.57).
        result, index = exit_floor(plan(("no", "0.57"), ("yes", "0.37"), reference="0.40"), [D("0.47")], "yes", FLOOR)
        leg = result["legs"][0]
        self.assertEqual([other["side"] for other in result["legs"]], ["no", "yes"])
        self.assertEqual((leg["price"], leg["yes_price"], leg["quote_price"], leg["exit_basis"]),
                         (D("0.52"), D("0.48"), D("0.57"), "floor"))
        self.assertEqual(leg["estimated_edge"], D("0.60") - D("0.52") - leg["estimated_fee"])
        self.assertEqual(index, 0)

    def test_the_cheapest_open_buy_sets_the_floor_and_ties_go_to_the_oldest(self):
        result, index = exit_floor(plan(("no", "0.57"), reference="0.40"), [D("0.47"), D("0.44"), D("0.44")], "yes",
                                   QuotePolicy(exit_floor=D("0.02")))
        self.assertEqual((index, result["legs"][0]["price"]), (1, D("0.54")))

    def test_a_buy_more_than_the_release_distance_underwater_takes_the_quote(self):
        policy = QuotePolicy(exit_floor=D("0.01"), exit_release=D("0.05"))
        result, index = exit_floor(plan(("no", "0.57"), reference="0.40"), [D("0.44"), D("0.47"), D("0.46")], "yes", policy)
        self.assertEqual((index, result["legs"][0]["price"], result["legs"][0]["exit_basis"]), (1, D("0.57"), "released"))
        held, _ = exit_floor(plan(("no", "0.57"), reference="0.42"), [D("0.47")], "yes", policy)
        self.assertEqual(held["legs"][0]["exit_basis"], "floor")      # exactly the release distance is not beyond it

    def test_sales_are_mirrored(self):
        # NO bought at 0.40 is a YES sale at 0.60; YES then rose, and the planner would buy YES back at 0.61.
        result, index = exit_floor(plan(("yes", "0.61"), ("no", "0.33"), reference="0.64"), [D("0.40")], "no", FLOOR)
        leg = result["legs"][0]
        self.assertEqual((index, leg["price"], leg["yes_price"], leg["exit_basis"]), (0, D("0.59"), D("0.59"), "floor"))

    def test_no_price_left_holds_the_buy_to_settlement(self):
        result, index = exit_floor(plan(("no", "0.05"), reference="0.90"), [D("0.99")], "yes", FLOOR)
        self.assertEqual((index, result["legs"], result["action"]), (0, [], "pause"))
        self.assertEqual(result["exit_floor_held"], {"entry_price": D("0.99"), "quote_price": D("0.05")})

    def test_policy_bounds(self):
        for values in ({"exit_floor": D("0.51")}, {"exit_floor": D("-0.01")}, {"exit_release": D("1.01")},
                       {"exit_release": D("-0.01")}):
            with self.assertRaises(ModelError):
                QuotePolicy(**values)


class ExitFloorBacktestTest(TestCase):
    """Buy YES at 0.47, fair value falls to 0.40, a YES buyer pays 0.43, then one pays 0.48."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "floor.jsonl"
        self.path.write_text(capture([
            (snapshot(1, "0.45", "0.55"), []),
            (snapshot(5, "0.35", "0.45"), [trade("buy", 3, "0.47")]),
            (snapshot(9, "0.35", "0.45"), [trade("lower", 7, "0.43", direction="yes")]),
            (snapshot(13, "0.35", "0.45"), [trade("higher", 11, "0.48", quantity="3", direction="yes")]),
        ]))

    def run_case(self, quotes, model="strict"):
        return backtest_maker(self.path, quotes, SimulationPolicy(queue_model=model), strategy="fixed")

    def test_without_the_floor_the_skew_free_quote_sells_at_a_loss(self):
        report = self.run_case(QuotePolicy())
        trips = report["round_trips"]
        self.assertEqual([(t["entry_price"], t["exit_price"], t["exit_basis"]) for t in trips["closed"]],
                         [("0.47", "0.57", "quote")])
        fees = [D(fill["fee"]) for fill in report["fills"][:2]]
        self.assertEqual(D(trips["closed"][0]["profit_per_contract"]), 1 - D("0.47") - D("0.57") - sum(fees))
        # The later print then opens a NO position at 0.57: one closed, one open.
        self.assertEqual((trips["contracts_open"], trips["completion"]), ("1", "0.5"))
        self.assertFalse(report["exit_floor"]["enabled"])

    def test_the_floor_waits_for_the_higher_print_under_both_queue_models(self):
        for model in ("strict", "price_levels"):
            report = self.run_case(FLOOR, model)
            trips = report["round_trips"]
            self.assertEqual([(t["entry_price"], t["exit_price"], t["exit_basis"]) for t in trips["closed"]],
                             [("0.47", "0.52", "floor")])
            self.assertEqual((trips["contracts_open"], trips["completion"]), ("0", "1"))
            self.assertEqual(report["exit_floor"]["exit_legs_by_basis"], {"quote": 0, "floor": 2, "released": 0, "held": 0})
            self.assertEqual(report["trade_filters"]["price_not_reached"], 1)
            exit_fill = report["fills"][1]
            # Two contracts rested at 0.55 on the NO side, ahead of the 0.52 exit, and were traded first.
            self.assertEqual((exit_fill["queue_ahead_at_placement"], exit_fill["seconds_resting"], exit_fill["closed_quantity"]),
                             ("2", 6.0, "1"))
            self.assertEqual(report["queue_at_fill"]["closing"]["fills"], 1)
            self.assertEqual(report["queue_at_fill"]["opening"]["at_front"], 1)

    def test_released_buys_follow_the_quote(self):
        report = self.run_case(QuotePolicy(exit_floor=D("0.01"), exit_release=D("0.05")))
        self.assertEqual([(t["exit_price"], t["exit_basis"]) for t in report["round_trips"]["closed"]], [("0.57", "released")])
        self.assertEqual(report["round_trips"]["by_basis"]["released"]["contracts"], "1")

    def test_the_floor_off_leaves_every_other_figure_unchanged(self):
        plain = self.run_case(QuotePolicy())
        never = self.run_case(QuotePolicy(exit_floor=D("0"), exit_release=D("0.05")))
        for report in (plain, never):
            for key in ("exit_floor", "quote_policy", "input_path"):
                report.pop(key)
        self.assertEqual(plain, never)

    def test_the_command_line_sets_the_floor_for_the_offline_maker(self):
        output = StringIO()
        argv = ["kalshiquant", "backtest-maker", str(self.path), "--strategy", "fixed", "--exit-floor", "0.01",
                "--exit-release", "0.2"]
        with patch("sys.argv", argv), redirect_stdout(output), patch("kalshiquant.market_data.urlopen") as network:
            self.assertEqual(main(), 0)
        network.assert_not_called()
        report = json.loads(output.getvalue())
        self.assertEqual(report["exit_floor"]["threshold"], "0.01")
        self.assertEqual(report["exit_floor"]["release"], "0.2")
        self.assertEqual([t["exit_basis"] for t in report["round_trips"]["closed"]], ["floor"])

    def test_research_compare_profiles_may_set_the_floor(self):
        value = load_experiment(Path(__file__).resolve().parents[1] / "experiments/maker.json")
        value["profiles"][0]["quotes"].update(exit_floor="0.01", exit_release="0.05")
        self.assertIs(validate_config(value), value)
        value["profiles"][0]["quotes"]["exit_floor"] = "0.6"
        with self.assertRaisesRegex(ExperimentError, "exit floor"):
            validate_config(value)
