"""The per-fill exit floor (ADR-035), its round-trip records and queue position at fill."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, ROUND_FLOOR
import hashlib
from io import StringIO
import json
from pathlib import Path
import random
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


def buys(*prices, quantity="1"):
    """Open buys, oldest first, as the rule takes them: (price, open quantity)."""
    return [(D(price), D(quantity)) for price in prices]


# Buy A (YES 0.47), close 0.6 of it, buy B (YES 0.52), then a one-contract YES taker at 0.50:
# the exit at NO 0.50 clears A's floor (NO 0.52 or less) but not B's (NO 0.47 or less).
SPILL = [
    (snapshot(1, "0.45", "0.55"), []),
    (snapshot(5, "0.45", "0.55"), [trade("A", 3, "0.47")]),
    (snapshot(9, "0.50", "0.60"), [trade("part", 7, "0.53", "0.6", "yes")]),
    (snapshot(13, "0.42", "0.52"), [trade("B", 11, "0.52")]),
    (snapshot(17, "0.42", "0.52"), [trade("exit", 15, "0.50", "1", "yes")]),
]


class ExitFloorRuleTest(TestCase):
    def test_off_by_default_and_without_entries_or_exit_leg(self):
        quotes = plan(("yes", "0.47"), ("no", "0.52"))
        self.assertIs(exit_floor(quotes, buys("0.47"), "yes", QuotePolicy())[0], quotes)
        self.assertEqual(exit_floor(quotes, [], "yes", FLOOR), (quotes, []))
        only_bid = plan(("yes", "0.47"))
        self.assertEqual(exit_floor(only_bid, buys("0.47"), "yes", FLOOR), (only_bid, []))
        with self.assertRaises(ModelError):
            exit_floor(quotes, buys("0.47"), "both", FLOOR)

    def test_the_quote_is_kept_when_it_already_lies_beyond_the_floor(self):
        result, closing = exit_floor(plan(("yes", "0.46"), ("no", "0.48")), buys("0.47"), "yes", FLOOR)
        leg = result["legs"][1]
        self.assertEqual((closing, leg["price"], leg["exit_basis"], leg["exit_entry_price"]), ([0], D("0.48"), "quote", D("0.47")))
        self.assertEqual((leg["quantity"], leg["quote_quantity"]), (1, 1))

    def test_after_an_adverse_move_the_exit_is_held_at_the_floor_in_its_place(self):
        # YES was bought at 0.47 and fair value fell to 0.40: the planner would sell YES at 0.43 (NO at 0.57).
        result, closing = exit_floor(plan(("no", "0.57"), ("yes", "0.37"), reference="0.40"), buys("0.47"), "yes", FLOOR)
        leg = result["legs"][0]
        self.assertEqual([other["side"] for other in result["legs"]], ["no", "yes"])
        self.assertEqual((leg["price"], leg["yes_price"], leg["quote_price"], leg["exit_basis"]),
                         (D("0.52"), D("0.48"), D("0.57"), "floor"))
        self.assertEqual(leg["estimated_edge"], D("0.60") - D("0.52") - leg["estimated_fee"])
        self.assertEqual(closing, [0])

    def test_the_cheapest_open_buy_sets_the_floor_and_ties_go_to_the_oldest(self):
        result, closing = exit_floor(plan(("no", "0.57"), reference="0.40"), buys("0.47", "0.44", "0.44"), "yes",
                                     QuotePolicy(exit_floor=D("0.02")))
        # The exit at NO 0.54 clears the two buys at 0.44, not the one at 0.47 (NO 0.51 or less).
        self.assertEqual((closing, result["legs"][0]["price"]), ([1, 2], D("0.54")))
        self.assertEqual(result["legs"][0]["quantity"], 1)

    def test_the_exit_closes_only_the_buys_its_price_clears_and_no_more_than_they_hold(self):
        # 0.4 left of a YES at 0.47, a whole one at 0.52: the planner's NO at 0.50 clears only the first.
        entries = [(D("0.47"), D("0.4")), (D("0.52"), D("1"))]
        result, closing = exit_floor(plan(("no", "0.50"), reference="0.47"), entries, "yes", FLOOR)
        leg = result["legs"][0]
        self.assertEqual((closing, leg["price"], leg["exit_basis"]), ([0], D("0.50"), "quote"))
        self.assertEqual((leg["quantity"], leg["quote_quantity"]), (D("0.4"), 1))
        # A NO at 0.47 or less clears both, cheapest first, and the planner's one contract fits in 1.4.
        result, closing = exit_floor(plan(("no", "0.47"), reference="0.47"), entries, "yes", FLOOR)
        self.assertEqual((closing, result["legs"][0]["quantity"]), ([0, 1], 1))
        # Moved to the floor of the cheapest buy, the exit still clears only that buy.
        result, closing = exit_floor(plan(("no", "0.60"), reference="0.40"), entries[::-1], "yes", FLOOR)
        leg = result["legs"][0]
        self.assertEqual((closing, leg["price"], leg["exit_basis"], leg["quantity"]), ([1], D("0.52"), "floor", D("0.4")))

    def test_a_buy_more_than_the_release_distance_underwater_takes_the_quote(self):
        policy = QuotePolicy(exit_floor=D("0.01"), exit_release=D("0.05"))
        result, closing = exit_floor(plan(("no", "0.57"), reference="0.40"), buys("0.44", "0.47", "0.46"), "yes", policy)
        # 0.47 and 0.46 are more than five cents above fair value 0.40: released, oldest first. The
        # planner's NO at 0.57 is a YES sale at 0.43, below the floor of 0.44 (NO 0.55 or less).
        self.assertEqual((closing, result["legs"][0]["price"], result["legs"][0]["exit_basis"]), ([1, 2], D("0.57"), "released"))
        self.assertEqual(result["legs"][0]["exit_entry_price"], D("0.47"))
        held, _ = exit_floor(plan(("no", "0.57"), reference="0.42"), buys("0.47"), "yes", policy)
        self.assertEqual(held["legs"][0]["exit_basis"], "floor")      # exactly the release distance is not beyond it

    def test_the_release_is_tested_afresh_every_round(self):
        policy = QuotePolicy(exit_floor=D("0.01"), exit_release=D("0.05"))
        bases = [exit_floor(plan(("no", "0.57"), reference=fair), buys("0.47"), "yes", policy)[0]["legs"][0]["exit_basis"]
                 for fair in ("0.40", "0.43", "0.40")]
        self.assertEqual(bases, ["released", "floor", "released"])

    def test_without_a_reference_nothing_is_released_and_the_floor_holds(self):
        quotes = {**plan(("no", "0.57")), "reference": None}
        result, closing = exit_floor(quotes, buys("0.47"), "yes", QuotePolicy(exit_floor=D("0.01"), exit_release=D("0")))
        leg = result["legs"][0]
        self.assertEqual((closing, leg["price"], leg["exit_basis"], leg["estimated_edge"]), ([0], D("0.52"), "floor", None))

    def test_sales_are_mirrored(self):
        # NO bought at 0.40 is a YES sale at 0.60; YES then rose, and the planner would buy YES back at 0.61.
        result, closing = exit_floor(plan(("yes", "0.61"), ("no", "0.33"), reference="0.64"), buys("0.40"), "no", FLOOR)
        leg = result["legs"][0]
        self.assertEqual((closing, leg["price"], leg["yes_price"], leg["exit_basis"]), ([0], D("0.59"), D("0.59"), "floor"))

    def test_no_price_left_holds_the_buy_to_settlement(self):
        result, closing = exit_floor(plan(("no", "0.05"), reference="0.90"), buys("0.99"), "yes", FLOOR)
        self.assertEqual((closing, result["legs"], result["action"]), ([], [], "pause"))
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
        self.assertEqual([(t["entry_price"], t["exit_side"], t["exit_price"], t["exit_basis"]) for t in trips["closed"]],
                         [("0.47", "no", "0.57", "unchecked")])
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
            self.assertEqual(report["exit_floor"]["exit_rounds_by_basis"], {"quote": 0, "floor": 2, "released": 0, "held": 0})
            self.assertEqual(report["exit_floor"]["exit_rounds_capped"], 0)
            self.assertEqual(report["trade_filters"]["price_not_reached"], 1)
            exit_fill = report["fills"][1]
            # Two contracts rested at 0.55 on the NO side, ahead of the 0.52 exit, and were traded first.
            # Placed at 5 s and live from 6 s, the exit filled at 11 s.
            self.assertEqual((exit_fill["displayed_ahead_at_placement"], exit_fill["queue_ahead_at_placement"],
                              exit_fill["seconds_resting"], exit_fill["closed_quantity"]), ("2", "2", 5.0, "1"))
            self.assertEqual(report["queue_at_fill"]["closing"]["fills"], 1)
            self.assertEqual(report["queue_at_fill"]["opening"]["at_front"], 1)

    def test_released_buys_follow_the_quote(self):
        report = self.run_case(QuotePolicy(exit_floor=D("0.01"), exit_release=D("0.05")))
        self.assertEqual([(t["exit_price"], t["exit_basis"]) for t in report["round_trips"]["closed"]], [("0.57", "released")])
        self.assertEqual(report["round_trips"]["by_basis"]["released"]["contracts"], "1")

    def test_a_release_without_a_floor_changes_nothing(self):
        plain = self.run_case(QuotePolicy())
        never = self.run_case(QuotePolicy(exit_floor=D("0"), exit_release=D("0.05")))
        for report in (plain, never):
            for key in ("exit_floor", "quote_policy", "input_path"):
                report.pop(key)
        self.assertEqual(plain, never)

    def test_the_displayed_queue_is_kept_apart_from_the_modelled_one(self):
        # The same market with a larger higher print, so the exit fills behind a doubled queue.
        self.path.write_text(capture([
            (snapshot(1, "0.45", "0.55"), []),
            (snapshot(5, "0.35", "0.45"), [trade("buy", 3, "0.47")]),
            (snapshot(9, "0.35", "0.45"), [trade("lower", 7, "0.43", direction="yes")]),
            (snapshot(13, "0.35", "0.45"), [trade("higher", 11, "0.48", quantity="5", direction="yes")]),
        ]))
        report = backtest_maker(self.path, FLOOR, SimulationPolicy(queue_multiplier=D("2")), strategy="fixed")
        exit_fill = report["fills"][1]
        self.assertEqual((exit_fill["displayed_ahead_at_placement"], exit_fill["queue_ahead_at_placement"],
                          exit_fill["closed_quantity"]), ("2", "4", "1"))
        self.assertEqual(report["queue_at_fill"]["closing"]["median_ahead"], "2")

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


# Every figure a report had before the floor existed (commit ec83dec), hashed for floor-off
# runs: the floor must leave them as they were. Regenerate only for a deliberate change.
OLD_KEYS = ("book_exit", "book_exit_equity", "capture_complete", "capture_frames", "cash", "contracts_filled",
            "decisions", "duration_seconds", "equity_curve", "failed_frames", "fees", "fill_count", "fills",
            "forecast_observations", "forecast_sha256", "frame_range", "frames", "gaps_skipped", "holdings",
            "input_sha256", "inventory_abs_seconds", "late_trades_excluded", "limitations", "loss_stop",
            "markout_contracts", "max_abs_inventory", "max_midpoint_drawdown", "mean_markout_after_fees",
            "midpoint_equity", "missing_markouts", "net_yes_inventory", "performance_evidence", "public_trades",
            "queue_contracts_consumed", "quotes_expired", "quotes_replaced", "reference_mode", "schema_version",
            "settlement_pnl_if_no", "settlement_pnl_if_yes", "simulated_book_exit_pnl", "simulated_midpoint_pnl",
            "simulation", "simulation_policy", "strategy", "ticker", "time_at_inventory_limit_seconds", "trade_filters")
OLD_FILL_KEYS = ("executed_at", "fee", "markout_observed_at", "markout_per_contract", "markout_status", "price",
                 "quantity", "side", "trade_id", "yes_price")
PINNED = {
    ("example", "adaptive", "strict", "1", "1"): "a4a18358d50e895f139047d11f3bb2c79ac838757c2677207265a7c4db01320e",
    ("example", "fixed", "price_levels", "3", "2"): "e3e77a675d6ccee8343b9c104698234f912a07df7e0e3ca7bb5a9383cc093661",
    ("spill", "fixed", "strict", "1", "1"): "bbe4acab8e1650e96377cce848cb679e21787f8de96695049497345a22098e04",
    ("spill", "fixed", "price_levels", "1", "1"): "419c6746ca2d0adb56ffdca97a7453a92fc46c556d4fdcfa114bf26ca30d77ac",
    ("spill", "adaptive", "strict", "1", "1"): "d1cbfe2726584fadecc52300788185fc836a48123e38ce452261c20bf06745fc",
}


def old_figures(report):
    report = json.loads(json.dumps(report))
    view = {key: report[key] for key in OLD_KEYS}
    view["fills"] = [{key: fill[key] for key in OLD_FILL_KEYS if key in fill} for fill in report["fills"]]
    return hashlib.sha256(json.dumps(view, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def random_market(seed, frames=60):
    """A seeded market that wanders, with fractional depth and prints on both sides."""
    rng = random.Random(seed)
    mid, rows, serial = D("0.50"), [], 0
    for index in range(frames):
        second = 4 * (index + 1)
        mid = min(max(mid + D(rng.choice((-3, -2, -1, 0, 0, 1, 2, 3))) / 100, D("0.20")), D("0.80"))
        half = D(rng.choice((1, 1, 2, 3))) / 100
        bid, ask = mid - half, mid + half
        prints = []
        for _ in range(rng.randint(0, 3)):
            serial += 1
            direction = rng.choice(("yes", "no"))      # a YES taker pays the ask, a NO taker sells at the bid
            price = min(max((ask if direction == "yes" else bid) + D(rng.randint(-2, 2)) / 100, D("0.02")), D("0.98"))
            prints.append(trade(f"t{serial}", second - rng.randint(5, 35) / 10, str(price),
                                str(D(rng.randint(1, 300)) / 100), direction))
        prints.sort(key=lambda row: row["created_time"])
        rows.append((snapshot(second, str(bid), str(ask), str(D(rng.randint(1, 400)) / 100)), prints))
    return rows


class ExitFloorPairingTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def write(self, name, frames):
        path = self.directory / name
        path.write_text(capture(frames))
        return path

    def test_an_exit_priced_for_a_remnant_leaves_a_dearer_buy_open(self):
        path = self.write("spill.jsonl", SPILL)
        for model in ("strict", "price_levels"):
            report = backtest_maker(path, QuotePolicy(exit_floor=D("0.01"), maker_fee_rate=D("0")),
                                    SimulationPolicy(queue_model=model), strategy="fixed")
            trips = report["round_trips"]
            # The last exit is cut to A's 0.4 left; B, bought at 0.52, is not sold at a YES 0.50.
            self.assertEqual([(t["entry_price"], t["exit_price"], t["quantity"], t["exit_basis"]) for t in trips["closed"]],
                             [("0.47", "0.47", "0.6", "quote"), ("0.47", "0.50", "0.4", "quote")])
            self.assertEqual([(entry["price"], entry["quantity"]) for entry in trips["open_entries"]], [("0.52", "1")])
            self.assertEqual(report["fills"][-1]["quantity"], "0.4")
            self.assertGreater(report["exit_floor"]["exit_rounds_capped"], 0)

    def test_a_close_the_floor_never_priced_is_reported_as_unchecked(self):
        # Joining a one-cent spread: the YES bid fills, then the resting NO bid, placed while no buy
        # was open, closes it at one cent, inside a two-cent floor, before the floor could price it.
        path = self.write("unchecked.jsonl", [
            (snapshot(1, "0.49", "0.50"), []),
            (snapshot(5, "0.49", "0.50"), [trade("in", 3, "0.49", "3"), trade("out", 3.5, "0.50", "3", "yes")]),
        ])
        report = backtest_maker(path, QuotePolicy(exit_floor=D("0.02"), maker_fee_rate=D("0")), SimulationPolicy(),
                                strategy="join")
        self.assertEqual([(t["entry_price"], t["exit_price"], t["exit_basis"]) for t in report["round_trips"]["closed"]],
                         [("0.49", "0.50", "unchecked")])
        self.assertEqual(report["round_trips"]["by_basis"]["unchecked"]["contracts"], "1")
        self.assertEqual(report["exit_floor"]["exit_rounds_by_basis"], {"quote": 0, "floor": 0, "released": 0, "held": 0})

    def test_the_floor_off_leaves_every_earlier_figure_unchanged(self):
        captures = {"example": Path(__file__).resolve().parents[1] / "examples/maker-capture.jsonl",
                    "spill": self.write("spill.jsonl", SPILL)}
        for (name, strategy, model, latency, multiplier), digest in PINNED.items():
            report = backtest_maker(captures[name], QuotePolicy(), SimulationPolicy(
                queue_model=model, latency_seconds=D(latency), queue_multiplier=D(multiplier)), strategy=strategy)
            self.assertEqual(old_figures(report), digest, (name, strategy, model, latency, multiplier))

    def test_no_priced_exit_sells_a_buy_inside_its_floor_in_random_markets(self):
        cases = [("adaptive", QuotePolicy(exit_floor=D("0.01"), maker_fee_rate=D("0"))),
                 ("join", QuotePolicy(exit_floor=D("0.01"), maker_fee_rate=D("0"))),
                 ("fixed", QuotePolicy(exit_floor=D("0.02"), exit_release=D("0.05"), maker_fee_rate=D("0"))),
                 ("join", QuotePolicy(exit_floor=D("0.01"), quantity=2, max_inventory=D("4"), maker_fee_rate=D("0")))]
        capped = trips = 0
        for seed in range(6):
            path = self.write(f"random{seed}.jsonl", random_market(seed))
            for strategy, quotes in cases:
                for model in ("strict", "price_levels"):
                    report = backtest_maker(path, quotes, SimulationPolicy(queue_model=model, max_gross_contracts=D("10000"),
                                                                           bankroll=D("10000")), strategy=strategy)
                    floor = D(report["exit_floor"]["threshold"])
                    closed = report["round_trips"]["closed"]
                    for trip in closed:
                        if trip["exit_basis"] in {"quote", "floor"}:
                            self.assertGreaterEqual(1 - D(trip["entry_price"]) - D(trip["exit_price"]), floor, trip)
                    # With no fees, closed trips and open buys add up to the settlement figures.
                    locked = sum((D(t["quantity"]) * (1 - D(t["entry_price"]) - D(t["exit_price"])) for t in closed), D(0))
                    for result in ("yes", "no"):
                        held = sum((D(e["quantity"]) * ((e["side"] == result) - D(e["price"]))
                                    for e in report["round_trips"]["open_entries"]), D(0))
                        self.assertEqual(locked + held, D(report[f"settlement_pnl_if_{result}"]))
                    capped += report["exit_floor"]["exit_rounds_capped"]
                    trips += len(closed)
        self.assertGreater(trips, 100)
        self.assertGreater(capped, 0)       # the markets do leave fractional remnants
