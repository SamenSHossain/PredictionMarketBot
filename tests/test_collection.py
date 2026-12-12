from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.capture import CaptureError, PRODUCTION_URL, collect_markets, read_capture
from kalshiquant.experiments import ExperimentError, compare_captures
from kalshiquant.market_data import MarketDataError
from test_capture_backtest import BASE, events_for, snapshot, trade
from test_experiments import config


def book_for(ticker, second):
    book = snapshot(second)
    book["ticker"] = book["market"]["ticker"] = ticker
    return book


class CollectionTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.client = Mock(base_url=PRODUCTION_URL)
        self.client.trades.return_value = []
        self.clock = patch("kalshiquant.capture.datetime", wraps=datetime)
        self.clock.start().now.return_value = BASE
        self.addCleanup(self.clock.stop)

    def test_visits_all_markets_each_round_with_independent_files_and_ids(self):
        calls = []
        def snapshot_for(ticker):
            # Every file is initialized before any market HTTP work begins.
            self.assertEqual(len(list((self.root / "production").glob("*.jsonl"))), 2)
            calls.append(ticker)
            return book_for(ticker, len(calls) * 2)
        self.client.snapshot.side_effect = snapshot_for
        self.client.trades.side_effect = lambda ticker, **kwargs: [{**trade("same-id", 1), "ticker": ticker}]
        wait = Mock()
        result = collect_markets(["A", "B"], self.root, samples=3, interval=2, client=self.client, wait=wait)
        self.assertEqual(calls, ["A", "B", "A", "B", "A", "B"])
        self.assertEqual(wait.call_count, 2)
        self.assertTrue(result["complete"])
        for summary in result["captures"]:
            self.assertEqual(summary["accepted_trades"], 1)
            events = list(read_capture(Path(summary["path"])))
            self.assertEqual(events[0]["collection_id"], result["collection_id"])
            self.assertEqual(events[0]["sampling_mode"], "round_robin")
            self.assertEqual(Path(summary["path"]).stat().st_mode & 0o777, 0o600)

    def test_one_market_failure_does_not_stop_the_other(self):
        calls = []
        def snapshot_for(ticker):
            calls.append(ticker)
            if ticker == "BAD":
                raise MarketDataError("HTTP 429")
            return book_for(ticker, len(calls) * 2)
        self.client.snapshot.side_effect = snapshot_for
        result = collect_markets(["BAD", "GOOD"], self.root, samples=6, client=self.client, wait=Mock())
        bad, good = result["captures"]
        self.assertEqual(calls.count("BAD"), 3)
        self.assertEqual(calls.count("GOOD"), 6)
        self.assertEqual(bad["reason"], "consecutive_errors")
        self.assertEqual(good["succeeded"], 6)
        self.assertTrue(good["complete"])
        self.assertFalse(result["complete"])
        for capture in result["captures"]:
            list(read_capture(Path(capture["path"])))

    def test_all_failed_markets_stop_without_an_extra_pause(self):
        self.client.snapshot.side_effect = MarketDataError("offline")
        wait = Mock()
        result = collect_markets(["A", "B"], self.root, samples=100, client=self.client, wait=wait)
        self.assertEqual(self.client.snapshot.call_count, 6)
        self.assertEqual(wait.call_count, 2)
        self.assertTrue(all(c["failed"] == 3 for c in result["captures"]))

    def test_interrupt_during_a_request_finishes_every_open_capture(self):
        self.client.snapshot.side_effect = [book_for("A", 2), KeyboardInterrupt()]
        result = collect_markets(["A", "B"], self.root, samples=3, client=self.client, wait=Mock())
        self.assertTrue(result["interrupted"])
        self.assertFalse(result["complete"])
        self.assertEqual([c["succeeded"] for c in result["captures"]], [1, 0])
        for capture in result["captures"]:
            self.assertEqual(capture["reason"], "interrupted")
            list(read_capture(Path(capture["path"])))

    def test_interrupt_between_rounds_preserves_both_markets(self):
        self.client.snapshot.side_effect = [book_for("A", 2), book_for("B", 4)]
        result = collect_markets(["A", "B"], self.root, samples=3, client=self.client,
                                 wait=Mock(side_effect=KeyboardInterrupt()))
        self.assertEqual([c["succeeded"] for c in result["captures"]], [1, 1])
        self.assertTrue(result["interrupted"])

    def test_wrong_market_snapshot_does_not_poll_trades_or_poison_recording(self):
        self.client.snapshot.return_value = book_for("OTHER", 2)
        result = collect_markets(["A"], self.root, samples=1, client=self.client)
        self.assertEqual(result["captures"][0]["failed"], 1)
        self.client.trades.assert_not_called()
        list(read_capture(Path(result["captures"][0]["path"])))

    def test_quiet_market_is_retained_and_activity_summary_is_validated(self):
        self.client.snapshot.side_effect = [book_for("A", 2), book_for("B", 4), book_for("A", 6), book_for("B", 8)]
        result = collect_markets(["A", "B"], self.root, samples=2, client=self.client, wait=Mock())
        for capture in result["captures"]:
            self.assertEqual(capture["accepted_trades"], 0)
            self.assertIsNone(capture["last_trade_at"])
            self.assertGreater(capture["longest_observed_trade_gap_seconds"], 0)
        path = Path(result["captures"][0]["path"])
        events = list(read_capture(path))
        events[-1]["summary"]["accepted_trades"] = 1
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        with self.assertRaises(CaptureError):
            list(read_capture(path))

    def test_invalid_group_fails_before_creating_files_or_polling(self):
        for tickers in ([], ["A"] * 2, ["A", " A "], ["A"] * 5, [""], [None], "A"):
            with self.subTest(tickers=tickers), self.assertRaises(CaptureError):
                collect_markets(tickers, self.root, client=self.client)
        self.assertEqual(list(self.root.iterdir()), [])
        self.client.snapshot.assert_not_called()


class FailedDatasetTests(TestCase):
    def test_report_lists_failed_capture_and_compares_healthy_capture(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            failed, healthy = root / "failed.jsonl", root / "healthy.jsonl"
            for path, frames in ((failed, [None, None, None]), (healthy, [(snapshot(1), []), (snapshot(5), [])])):
                path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
            result = compare_captures([failed, healthy], config(), root / "reports")
            self.assertEqual(result["datasets"], 1)
            self.assertEqual(result["excluded_datasets"], 1)
            summary = json.loads(Path(result["summary"]).read_text())
            self.assertEqual(summary["excluded_datasets"][0]["path"], str(failed))

    def test_all_failed_inputs_write_reasons_without_a_success_summary(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "failed.jsonl"
            path.write_text("".join(json.dumps(e) + "\n" for e in events_for([None])))
            with self.assertRaisesRegex(ExperimentError, "No captures"):
                compare_captures([path], config(), root / "reports")
            self.assertTrue((root / "reports/excluded-captures.json").is_file())
            self.assertFalse((root / "reports/summary.json").exists())
