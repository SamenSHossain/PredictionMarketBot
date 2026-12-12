from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.capture import CaptureError, PRODUCTION_URL, collect_production, normalize_trade, read_capture
from kalshiquant.cli import main
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.market_data import MarketDataClient, MarketDataError
from kalshiquant.market_maker import QuotePolicy
from kalshiquant.models import ModelError


BASE = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def stamp(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def snapshot(second, bid="0.45", ask="0.55", depth="2"):
    return {"schema_version": 1, "source": "kalshi", "ticker": "TEST", "rest_base_url": PRODUCTION_URL,
            "book_requested_at": stamp(second - .1), "observed_at": stamp(second),
            "market": {"ticker": "TEST", "status": "active", "notional_value_dollars": "1",
                       "close_time": stamp(3600)},
            "orderbook_response": {"orderbook_fp": {"yes_dollars": [[bid, depth]],
                                                      "no_dollars": [[str(1 - D(ask)), depth]]}}}


def trade(identity, second, price=".47", quantity="1", direction="no", block=False):
    return {"trade_id": identity, "ticker": "TEST", "yes_price_dollars": price,
            "no_price_dollars": str(1 - D(price)), "count_fp": quantity,
            "created_time": stamp(second), "taker_outcome_side": direction,
            "taker_book_side": "bid" if direction == "yes" else "ask", "is_block_trade": block}


def events_for(frames):
    events = [{"schema_version": 1, "type": "capture_start", "recorded_at": stamp(0), "ticker": "TEST",
               "source_url": PRODUCTION_URL, "samples_requested": len(frames), "interval_seconds": 2,
               "trade_window_start": stamp(0)}]
    previous, successes, errors = stamp(0), 0, 0
    for i, item in enumerate(frames, 1):
        if item is None:
            event = {"type": "frame_error", "error": "Synthetic HTTP failure"}
            errors += 1
        else:
            book, trades = item
            end = book["book_requested_at"]
            event = {"type": "market_frame", "snapshot": book, "trades": trades,
                     "trade_window_start": previous, "trade_window_end": end,
                     "trade_coverage_complete": True, "late_trades_excluded": 0}
            previous = end
            successes += 1
        events.append({"schema_version": 1, "recorded_at": stamp(i), "sequence": i, **event})
    events.append({"schema_version": 1, "type": "capture_end", "recorded_at": stamp(len(frames) + 1),
                   "summary": {"ticker": "TEST", "complete": True, "reason": "completed",
                               "succeeded": successes, "failed": errors}})
    return events


class PublicTradesTests(TestCase):
    def test_pagination_is_bounded_and_uses_seconds_and_exact_cursor(self):
        client = MarketDataClient(PRODUCTION_URL)
        with patch.object(client, "_get", side_effect=[{"trades": [{"trade_id": "a"}], "cursor": "a+b"},
                                                       {"trades": [{"trade_id": "b"}], "cursor": ""}]) as get:
            self.assertEqual(len(client.trades("TEST", min_ts=10, max_ts=20)), 2)
        self.assertEqual(get.call_args.args[1]["cursor"], "a+b")
        self.assertEqual(get.call_args.args[1]["min_ts"], 10)
        self.assertEqual(get.call_args.args[1]["is_block_trade"], "false")

    def test_repeated_pages_cursors_and_partial_coverage_fail(self):
        client = MarketDataClient(PRODUCTION_URL)
        for pages in [
            [{"trades": [{"id": 1}], "cursor": "a"}, {"trades": [{"id": 1}], "cursor": "b"}],
            [{"trades": [{"id": 1}], "cursor": "a"}, {"trades": [{"id": 2}], "cursor": "a"}],
            [{"trades": [{"id": i}], "cursor": str(i)} for i in range(10)],
            [{"trades": [], "cursor": None}],
        ]:
            with self.subTest(pages=len(pages)), patch.object(client, "_get", side_effect=pages):
                with self.assertRaises(MarketDataError):
                    client.trades("TEST", min_ts=10, max_ts=20)
        with patch.object(client, "_get") as get:
            for lo, hi in [(20, 10), (True, 10), (1000000000000, 1000000000001)]:
                with self.assertRaises(MarketDataError):
                    client.trades("TEST", min_ts=lo, max_ts=hi)
        get.assert_not_called()

    def test_trade_direction_quantity_and_identity_are_validated(self):
        self.assertEqual(normalize_trade(trade("a", 1, quantity="0.25"), "TEST")["quantity"], "0.25")
        for change in ({"ticker": "OTHER"}, {"count_fp": "NaN"}, {"count_fp": ".001"},
                       {"taker_book_side": "bid"}, {"is_block_trade": "false"},
                       {"no_price_dollars": ".7"}, {"created_time": "2026-12-08T12:00:00"}):
            with self.subTest(change=change), self.assertRaises(CaptureError):
                normalize_trade({**trade("a", 1), **change}, "TEST")


class CaptureTests(TestCase):
    def collect(self, directory, books, trades, **kwargs):
        client = Mock(base_url=PRODUCTION_URL)
        client.snapshot.side_effect = books
        client.trades.side_effect = trades
        with patch("kalshiquant.capture.datetime", wraps=datetime) as clock:
            clock.now.return_value = BASE
            result = collect_production("TEST", Path(directory), client=client, wait=Mock(), **kwargs)
        return result, client

    def test_round_trip_deduplicates_overlap_and_preserves_future_trade_for_next_window(self):
        a, future = trade("a", 1), trade("future", 3)
        with TemporaryDirectory() as directory:
            result, client = self.collect(directory, [snapshot(2), snapshot(4)], [[a, a, future], [a, future]], samples=2)
            path = Path(result["path"])
            events = list(read_capture(path))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual([len(e["trades"]) for e in events if e["type"] == "market_frame"], [1, 1])
        self.assertEqual(result["unique_trades_seen"], 2)
        self.assertEqual(client.trades.call_count, 2)

    def test_failures_do_not_advance_trade_watermark_and_late_prints_are_explicit(self):
        with TemporaryDirectory() as directory:
            result, client = self.collect(directory, [snapshot(2), MarketDataError("HTTP 429"), snapshot(6)],
                                           [[], [trade("late", 1), trade("new", 5)]], samples=3)
            events = list(read_capture(Path(result["path"])))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["late_trades_excluded"], 1)
        self.assertEqual(client.trades.call_args.kwargs["min_ts"], int(BASE.timestamp()) - 1)
        self.assertEqual(len(events[-2]["trades"]), 1)

    def test_id_mutation_stops_frame_and_three_errors_stop_run(self):
        with TemporaryDirectory() as directory:
            result, _ = self.collect(directory, [snapshot(2), snapshot(4)],
                                     [[trade("a", 1)], [trade("a", 1, quantity="2")]], samples=2)
            self.assertEqual(result["failed"], 1)
            result, client = self.collect(directory, [MarketDataError("offline")] * 3, [], samples=10)
            self.assertFalse(result["complete"])
            self.assertEqual(result["reason"], "consecutive_errors")
            self.assertEqual(client.snapshot.call_count, 3)
            list(read_capture(Path(result["path"])))

    def test_bad_limits_and_demo_endpoint_never_contact_network(self):
        client = Mock(base_url=PRODUCTION_URL)
        with TemporaryDirectory() as directory:
            for kwargs in ({"samples": 0}, {"samples": 10001}, {"interval": float("nan")}, {"interval": 0}):
                with self.assertRaises(CaptureError):
                    collect_production("TEST", Path(directory), client=client, **kwargs)
            client.base_url = "https://demo-api.kalshi.co/trade-api/v2"
            with self.assertRaises(CaptureError):
                collect_production("TEST", Path(directory), client=client)
            self.assertEqual(list(Path(directory).iterdir()), [])
        client.snapshot.assert_not_called()

    def test_interrupt_has_valid_partial_footer(self):
        with TemporaryDirectory() as directory:
            result, _ = self.collect(directory, [snapshot(2), KeyboardInterrupt()], [[]], samples=3)
            self.assertEqual(result["reason"], "interrupted")
            self.assertFalse(result["complete"])
            self.assertEqual(len(list(read_capture(Path(result["path"])))), 3)

    def test_public_cli_does_not_construct_settings_or_demo_executor(self):
        output = StringIO()
        result = {"complete": True, "failed": 0, "reason": "completed"}
        with patch.dict(os.environ, {"KQ_ENV": "invalid", "KALSHI_API_KEY_ID": "incomplete"}, clear=True):
            with patch("sys.argv", ["kalshiquant", "collect-live", "TEST"]), redirect_stdout(output):
                with patch("kalshiquant.cli.load_env_file"), patch("kalshiquant.cli.Settings.from_env") as settings:
                    with patch("kalshiquant.cli.DemoExecutor.from_settings") as executor:
                        with patch("kalshiquant.cli.collect_production", return_value=result) as collect:
                            self.assertEqual(main(), 0)
        collect.assert_called_once()
        settings.assert_not_called()
        executor.assert_not_called()


class BacktestTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "synthetic.jsonl"

    def write(self, frames):
        events = events_for(frames)
        self.save(events)
        return events

    def save(self, events):
        self.path.write_text("".join(json.dumps(e) + "\n" for e in events))

    def test_no_lookahead_latency_aggressor_blocks_and_partial_fee_accounting(self):
        self.write([(snapshot(1), [trade("before_quote", .5, quantity="100")]),
                    (snapshot(5), [trade("latency", 1.5), trade("wrong_direction", 2.5, direction="yes"),
                                   trade("block", 3, quantity="100", block=True),
                                   trade("partial", 4, quantity=".25")]), (snapshot(15), [])])
        report = backtest_maker(self.path)
        self.assertEqual(report["fill_count"], 1)
        self.assertEqual(report["holdings"], {"yes": "0.25", "no": "0"})
        self.assertEqual(D(report["fees"]), D(".0011"))
        self.assertEqual(D(report["cash"]), D("99.8814"))
        self.assertEqual(D(report["mean_markout_after_fees"]), D(".0256"))
        self.assertEqual(report["fills"][0]["trade_id"], "partial")
        self.assertEqual(sum(report["trade_filters"].values()), report["public_trades"])

    def test_queue_ahead_is_consumed_before_fill_and_disappearing_depth_gets_no_credit(self):
        # With a narrow book, our .47 bid sits behind two contracts at .49.
        self.write([(snapshot(1, ".49", ".51"), []),
                    (snapshot(4, ".49", ".51", "1"), [trade("queue", 3, quantity="1.5")]),
                    (snapshot(7, ".49", ".51", "1"), [trade("fill", 6, quantity="1")])])
        report = backtest_maker(self.path)
        self.assertEqual(report["fill_count"], 1)
        self.assertEqual(report["contracts_filled"], "0.5")
        stress = backtest_maker(self.path, policy=SimulationPolicy(queue_multiplier=D("2")))
        self.assertEqual(stress["fill_count"], 0)

    def test_no_side_fill_and_fully_funded_paired_payout(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("yes", 3), trade("no", 4, price=".53", direction="yes")])])
        report = backtest_maker(self.path)
        self.assertEqual(report["holdings"], {"yes": "1", "no": "1"})
        self.assertEqual(report["net_yes_inventory"], "0")
        self.assertEqual(D(report["cash"]), D("99.0512"))
        self.assertEqual(D(report["settlement_pnl_if_yes"]), D(".0512"))
        self.assertEqual(report["settlement_pnl_if_yes"], report["settlement_pnl_if_no"])

    def test_error_and_time_gaps_skip_recovery_window_and_expiry_blocks_fill(self):
        for frames, policy in [
            ([(snapshot(1), []), None, (snapshot(5), [trade("gap", 3)])], SimulationPolicy()),
            ([(snapshot(1), []), (snapshot(40), [trade("gap", 3)])], SimulationPolicy()),
            ([(snapshot(1), []), (snapshot(5), [trade("expired", 4)])], SimulationPolicy(quote_ttl_seconds=2)),
        ]:
            self.write(frames)
            report = backtest_maker(self.path, policy=policy)
            self.assertEqual(report["fill_count"], 0)

    def test_cash_and_gross_limits_and_inventory_cap(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("buy", 3, quantity="100")]),
                    (snapshot(9), [trade("buy2", 7, price=".46", quantity="100")]),
                    (snapshot(13), [trade("buy3", 11, price=".45", quantity="100")])])
        report = backtest_maker(self.path)
        self.assertEqual(report["holdings"]["yes"], "2")
        self.assertGreaterEqual(D(report["cash"]), 0)
        report = backtest_maker(self.path, policy=SimulationPolicy(bankroll=D(".1")))
        self.assertEqual(report["fill_count"], 0)
        self.assertGreater(report["decisions"]["cash_limit"], 0)
        report = backtest_maker(self.path, policy=SimulationPolicy(max_gross_contracts=D("1")))
        self.assertEqual(report["contracts_filled"], "1")

    def test_invalid_future_duplicate_and_corrupt_recordings_are_rejected(self):
        baseline = self.write([(snapshot(1), []), (snapshot(5), [trade("a", 3)])])
        for change in ("future", "duplicate", "ticker", "footer", "missing_footer", "sequence", "timestamp"):
            events = deepcopy(baseline)
            if change == "future": events[2]["trades"][0]["created_time"] = stamp(6)
            elif change == "duplicate": events[2]["trades"] *= 2
            elif change == "ticker": events[2]["snapshot"]["market"]["ticker"] = "OTHER"
            elif change == "footer": events[-1]["summary"]["failed"] = 1
            elif change == "missing_footer": events.pop()
            elif change == "sequence": events[2]["sequence"] = 4
            else: events[2]["snapshot"]["observed_at"] = stamp(.5)
            self.save(events)
            with self.subTest(change=change), self.assertRaises(CaptureError):
                backtest_maker(self.path)

    def test_bad_policy_and_offline_cli_never_load_credentials_or_network(self):
        for args in ({"queue_multiplier": D(".5")}, {"latency_seconds": D("NaN")}, {"bankroll": D("0")}):
            with self.assertRaises(ModelError): SimulationPolicy(**args)
        self.write([(snapshot(1), []), (snapshot(5), [trade("a", 3)])])
        output = StringIO()
        with patch.dict(os.environ, {"KQ_ENV": "invalid"}, clear=True), redirect_stdout(output):
            with patch("sys.argv", ["kalshiquant", "backtest-maker", str(self.path)]):
                with patch("kalshiquant.cli.load_env_file") as env, patch("kalshiquant.market_data.urlopen") as network:
                    self.assertEqual(main(), 0)
        env.assert_not_called()
        network.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["fill_count"], 1)

    def test_cli_preserves_existing_report_on_output_collision(self):
        self.write([(snapshot(1), [])])
        report_path = Path(self.directory.name) / "existing.json"
        report_path.write_text("preserve this report")
        with patch("sys.argv", ["kalshiquant", "backtest-maker", str(self.path), "--output", str(report_path)]):
            with patch("sys.stderr", StringIO()), self.assertRaises(SystemExit):
                main()
        self.assertEqual(report_path.read_text(), "preserve this report")
