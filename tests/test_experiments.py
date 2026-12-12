from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal as D
from io import StringIO
import json
import hashlib
import os
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.cli import main
from kalshiquant.experiments import ExperimentError, compare_captures, discover_markets, load_experiment, run_experiment, validate_config
from kalshiquant.maker_backtest import backtest_maker
from kalshiquant.market_maker import QuotePolicy, QuoteState, plan_quotes
from kalshiquant.models import ModelError
from kalshiquant.research_quotes import research_quotes
from test_capture_backtest import PRODUCTION_URL, events_for, snapshot, stamp, trade


ROOT = Path(__file__).resolve().parents[1]


def config():
    value = load_experiment(ROOT / "experiments/maker.json")
    value["collection"].update(markets=1, samples=10)
    return value


class StrategyTests(TestCase):
    def test_join_is_a_passive_control_with_inventory_and_market_guards(self):
        plan, _ = research_quotes(snapshot(1), D("0"), QuotePolicy(), QuoteState(), "join")
        self.assertEqual([leg["yes_price"] for leg in plan["legs"]], [D(".45"), D(".55")])
        plan, _ = research_quotes(snapshot(1), D("2"), QuotePolicy(), QuoteState(), "join")
        self.assertEqual([leg["side"] for leg in plan["legs"]], ["no"])
        closed = snapshot(1)
        closed["market"]["status"] = "closed"
        plan, _ = research_quotes(closed, D("0"), QuotePolicy(), QuoteState(), "join")
        self.assertEqual(plan["legs"], [])

    def test_midpoint_reference_is_distinct_from_depth_imbalance(self):
        book = snapshot(1)
        book["orderbook_response"]["orderbook_fp"]["yes_dollars"][0][1] = "6"
        weighted, _ = plan_quotes(book, D("0"))
        midpoint, _ = plan_quotes(book, D("0"), QuotePolicy(reference_mode="midpoint"))
        self.assertEqual(weighted["reference"], D(".525"))
        self.assertEqual(midpoint["reference"], D(".5"))
        with self.assertRaises(ModelError):
            QuotePolicy(reference_mode="unknown")

    def test_fixed_baseline_ignores_skew_and_previous_reference(self):
        state = QuoteState(D(".1"), D(".1"), D(".1"))
        plan, _ = research_quotes(snapshot(1), D("1"), QuotePolicy(), state, "fixed")
        self.assertEqual(plan["reference"], D(".5"))
        self.assertEqual(plan["reservation_price"], D(".5"))


class ExperimentTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "capture.jsonl"

    def write(self, frames):
        self.path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))

    def test_chronological_partition_starts_flat_and_does_not_fill_from_earlier_trade(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("early", 3)]),
                    (snapshot(9), [trade("between", 7)]), (snapshot(13), [trade("later", 11)])])
        later = backtest_maker(self.path, start_frame=2, end_frame=4)
        self.assertEqual(later["frames"], 2)
        self.assertEqual(later["capture_frames"], 4)
        self.assertEqual(later["input_sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual([f["trade_id"] for f in later["fills"]], ["later"])
        self.assertEqual(later["holdings"]["yes"], "1")
        early = backtest_maker(self.path, end_frame=2)
        self.assertEqual([f["trade_id"] for f in early["fills"]], ["early"])
        for kwargs in ({"start_frame": -1}, {"start_frame": 2, "end_frame": 1}, {"strategy": "random"}):
            with self.assertRaises(ModelError): backtest_maker(self.path, **kwargs)

    def test_price_decline_exposes_losses_and_drawdown_after_fill(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("buy", 3)]),
                    (snapshot(15, ".2", ".3"), [])])
        report = backtest_maker(self.path)
        self.assertLess(D(report["simulated_midpoint_pnl"]), 0)
        self.assertGreater(D(report["max_midpoint_drawdown"]), D(".2"))
        self.assertEqual(report["max_abs_inventory"], "1")
        self.assertLess(D(report["mean_markout_after_fees"]), 0)

    def test_cash_control_never_trades_and_reports_zero_risk(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("buy", 3, quantity="100")])])
        report = backtest_maker(self.path, strategy="cash")
        self.assertEqual(report["fill_count"], 0)
        self.assertEqual(D(report["simulated_midpoint_pnl"]), 0)
        self.assertEqual(report["max_midpoint_drawdown"], "0")

    def test_seeded_paths_preserve_cash_inventory_and_accounting(self):
        # 300 strategy/path combinations with jumps, partials and bursts.
        for seed in range(100):
            rng = random.Random(seed)
            center = D(".50")
            frames = []
            for index in range(40):
                center = max(D(".10"), min(D(".90"), center + D(rng.choice(["-.10", "-.02", "0", ".01", ".02", ".10"]))))
                bid, ask = center - D(".01"), center + D(".01")
                direction = rng.choice(["yes", "no"])
                price = ask if direction == "yes" else bid
                prints = [] if not index else [trade(str(index), index * 4, price=str(price),
                          quantity=rng.choice([".01", ".25", "1", "10", "100"]), direction=direction)]
                frames.append((snapshot(index * 4 + 1, str(bid), str(ask), rng.choice(["1", "2", "5"])), prints))
            self.write(frames)
            for strategy in ("adaptive", "fixed", "join"):
                with self.subTest(seed=seed, strategy=strategy):
                    report = backtest_maker(self.path, strategy=strategy)
                    yes, no = (D(report["holdings"][side]) for side in ("yes", "no"))
                    cost = sum((D(f["price"]) * D(f["quantity"]) for f in report["fills"]), D("0"))
                    self.assertEqual(D(report["cash"]) + cost + D(report["fees"]), D("100"))
                    self.assertGreaterEqual(D(report["cash"]), 0)
                    self.assertLessEqual(yes + no, 10)
                    self.assertLessEqual(D(report["max_abs_inventory"]), 2)
                    self.assertEqual(sum(report["trade_filters"].values()), report["public_trades"])
                    self.assertEqual(D(report["settlement_pnl_if_yes"]), D(report["cash"]) + yes - 100)

    def test_all_cases_have_reproducible_reports_and_no_false_sufficient_evidence(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("a", 3)]),
                    (snapshot(9), []), (snapshot(13), [trade("b", 11)])])
        result = compare_captures([self.path], config(), self.root / "reports")
        self.assertEqual(result["cases"], 30)
        self.assertEqual(result["evidence_sufficient_cases"], 0)
        summary = json.loads(Path(result["summary"]).read_text())
        self.assertFalse(summary["settings_fixed_before_capture"])
        for row in summary["comparisons"]:
            report = json.loads((self.root / "reports" / row["report"]).read_text())
            self.assertEqual(report["input_sha256"], summary["datasets"][0]["sha256"])
            self.assertEqual(report["frames"], 2)
            self.assertIn(row["partition"], {"development", "evaluation"})
        self.assertTrue((self.root / "reports" / "summary.csv").is_file())
        self.assertTrue((self.root / "reports" / "summary.md").is_file())
        with self.assertRaises(FileExistsError):
            compare_captures([self.path], config(), self.root / "reports")

    def test_corruption_outside_selected_partition_still_rejects_report(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("a", 3)]),
                    (snapshot(9), [trade("invalid_future", 20)])])
        with self.assertRaises(ValueError):
            backtest_maker(self.path, end_frame=2)

    def test_input_mutation_during_comparison_prevents_a_summary(self):
        self.write([(snapshot(1), []), (snapshot(5), []), (snapshot(9), []), (snapshot(13), [])])
        calls = 0
        def replay(*args, **kwargs):
            nonlocal calls
            report = backtest_maker(*args, **kwargs)
            calls += 1
            if calls == 1:
                self.path.write_text(self.path.read_text().replace('"0.45"', '"0.44"'))
            return report
        with patch("kalshiquant.experiments.backtest_maker", side_effect=replay):
            with self.assertRaisesRegex(ExperimentError, "capture changed"):
                compare_captures([self.path], config(), self.root / "mutated")
        self.assertFalse((self.root / "mutated" / "summary.json").exists())

    def test_invalid_configs_and_duplicate_inputs_fail_before_artifact_creation(self):
        for mutation in ("unknown", "duplicate", "number", "bad_policy", "bool", "path", "stress", "extra"):
            value = config()
            if mutation == "unknown": value["profiles"][0]["strategy"] = "unknown"
            elif mutation == "duplicate": value["profiles"].append(value["profiles"][0])
            elif mutation == "number": value["profiles"][0]["quotes"]["alpha"] = .5
            elif mutation == "bad_policy": value["profiles"][0]["quotes"]["typo"] = "1"
            elif mutation == "bool": value["collection"]["samples"] = True
            elif mutation == "path": value["profiles"][0]["name"] = "../unsafe"
            elif mutation == "stress": value["stresses"][0]["fee_multiplier"] = "NaN"
            else: value["extra"] = "typo"
            with self.subTest(mutation=mutation), self.assertRaises(ExperimentError):
                validate_config(value)
        with self.assertRaises(ExperimentError):
            compare_captures([self.path, self.path], config(), self.root / "bad")
        self.assertFalse((self.root / "bad").exists())

    def test_discovery_filters_old_block_thin_and_near_close_candidates(self):
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        client = Mock(base_url=PRODUCTION_URL)
        client.recent_trades.return_value = [trade("old", -301), trade("block", 0, block=True),
                                             {**trade("recent", 0), "ticker": "VALID"},
                                             {**trade("recent2", 0), "ticker": "CLOSING"}]
        def read(ticker):
            book = snapshot(1)
            book["ticker"] = book["market"]["ticker"] = ticker
            book["market"]["close_time"] = stamp(2 if ticker == "CLOSING" else 20000)
            return book
        client.snapshot.side_effect = read
        with patch("kalshiquant.experiments.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            selected = discover_markets(client, config()["collection"])
        self.assertEqual([m["ticker"] for m in selected["selected"]], ["VALID"])
        self.assertEqual(selected["rejected"][0]["reason"], "closing_too_soon")

    def test_discovery_failure_preserves_plan_and_error_status(self):
        client = Mock(base_url=PRODUCTION_URL)
        client.recent_trades.return_value = []
        with self.assertRaises(ExperimentError):
            run_experiment(config(), self.root, client=client)
        run_dir = next((self.root / "experiments").iterdir())
        self.assertTrue((run_dir / "plan.json").is_file())
        self.assertEqual(json.loads((run_dir / "status.json").read_text())["status"], "failed")

    def test_run_seals_settings_before_collection_and_never_constructs_execution(self):
        self.write([(snapshot(1), []), (snapshot(5), [])])
        candidate = {"selected": [{"ticker": "TEST"}]}
        def collect(tickers, directory, **kwargs):
            self.assertTrue((directory / "plan.json").is_file())
            self.assertEqual(tickers, ["TEST"])
            return {"captures": [{"path": str(self.path), "failed": 0, "complete": True, "reason": "completed"}],
                    "interrupted": False, "complete": True}
        with patch("kalshiquant.experiments.discover_markets", return_value=candidate):
            with patch("kalshiquant.experiments.collect_markets", side_effect=collect):
                result = run_experiment(config(), self.root, client=Mock(base_url=PRODUCTION_URL))
        self.assertTrue(result["complete"])
        summary = json.loads(Path(result["summary"]).read_text())
        self.assertTrue(summary["settings_fixed_before_capture"])

    def test_offline_comparison_cli_never_reads_environment_or_network(self):
        self.write([(snapshot(1), []), (snapshot(5), [])])
        argv = ["kalshiquant", "research-compare", str(self.path), "--config", str(ROOT / "experiments/maker.json"),
                "--output-dir", str(self.root / "offline")]
        with patch.dict(os.environ, {"KQ_ENV": "invalid"}, clear=True), patch("sys.argv", argv), redirect_stdout(StringIO()):
            with patch("kalshiquant.cli.load_env_file") as env, patch("kalshiquant.market_data.urlopen") as network:
                self.assertEqual(main(), 0)
        env.assert_not_called()
        network.assert_not_called()
