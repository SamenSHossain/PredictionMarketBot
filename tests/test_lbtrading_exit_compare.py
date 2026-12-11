"""Offline checks of the exit-floor comparison (synthetic captures, no network)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import csv
import json
from pathlib import Path
import sys
import tempfile
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from kalshiquant.capture import PRODUCTION_URL  # noqa: E402
from exit_compare import (  # noqa: E402
    CASES, CONDITIONS, CompareError, compare, finished_captures, quote_policy, screen, simulation_policy,
)

BASE = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)


def stamp(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def capture_text(ticker, frames):
    def book(second, bid, ask, depth="2"):
        return {"schema_version": 1, "source": "kalshi", "ticker": ticker, "rest_base_url": PRODUCTION_URL,
                "book_requested_at": stamp(second - .1), "observed_at": stamp(second),
                "market": {"ticker": ticker, "status": "active", "notional_value_dollars": "1", "close_time": stamp(900)},
                "orderbook_response": {"orderbook_fp": {"yes_dollars": [[bid, depth]], "no_dollars": [[str(1 - D(ask)), depth]]}}}

    def trade(identity, second, price, quantity, direction):
        return {"trade_id": f"{ticker}-{identity}", "ticker": ticker, "yes_price_dollars": price,
                "no_price_dollars": str(1 - D(price)), "count_fp": quantity, "created_time": stamp(second),
                "taker_outcome_side": direction, "taker_book_side": "bid" if direction == "yes" else "ask",
                "is_block_trade": False}

    events = [{"schema_version": 1, "type": "capture_start", "recorded_at": stamp(0), "ticker": ticker,
               "source_url": PRODUCTION_URL, "samples_requested": len(frames), "interval_seconds": 4,
               "trade_window_start": stamp(0)}]
    previous = stamp(0)
    for sequence, (second, bid, ask, prints) in enumerate(frames, 1):
        snapshot = book(second, bid, ask)
        events.append({"schema_version": 1, "recorded_at": stamp(second), "sequence": sequence, "type": "market_frame",
                       "snapshot": snapshot, "trades": [trade(*item) for item in prints], "trade_window_start": previous,
                       "trade_window_end": snapshot["book_requested_at"], "trade_coverage_complete": True,
                       "late_trades_excluded": 0})
        previous = snapshot["book_requested_at"]
    events.append({"schema_version": 1, "type": "capture_end", "recorded_at": stamp(999),
                   "summary": {"ticker": ticker, "complete": True, "reason": "completed", "succeeded": len(frames), "failed": 0}})
    return "".join(json.dumps(event) + "\n" for event in events)


# The touch stays at 0.45 / 0.55 with two contracts at each; a seller of YES at 0.45 and a
# buyer at 0.55, three contracts each, fill one contract of each joined quote.
FRAMES = [(1, "0.45", "0.55", []), (5, "0.45", "0.55", [("sell", 3, "0.45", "3", "no")]),
          (9, "0.45", "0.55", [("buy", 7, "0.55", "3", "yes")]), (13, "0.45", "0.55", [])]


class CompareTest(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        production = self.root / "recording" / "production"
        production.mkdir(parents=True)
        captures = []
        for ticker in ("KXBTC15M-W1", "KXETH15M-W1"):
            path = production / f"capture-{ticker}.jsonl"
            path.write_text(capture_text(ticker, FRAMES))
            captures.append({"ticker": ticker, "path": str(path), "complete": True})
        (production / "capture-unfinished.jsonl").write_text(capture_text("KXSOL15M-W1", FRAMES).rsplit("\n", 2)[0] + "\n")
        captures.append({"ticker": "KXSOL15M-W1", "path": str(production / "capture-unfinished.jsonl"), "complete": False})
        (self.root / "recording" / "windows.jsonl").write_text(json.dumps({"close_time": stamp(900), "captures": captures}) + "\n")
        (self.root / "recording" / "outcomes.json").write_text(json.dumps(
            {"markets": {"KXBTC15M-W1": {"result": "yes"}, "KXETH15M-W1": {"result": None}}}))

    def test_cases_and_conditions_build_valid_policies(self):
        for case in CASES:
            self.assertEqual(quote_policy(case).maker_fee_rate, D("0"))
        self.assertEqual(quote_policy("floor_release_5c").exit_release, D("0.05"))
        self.assertEqual(simulation_policy("price_levels_slow").queue_multiplier, D("2"))

    def test_unfinished_captures_are_left_out(self):
        captures = finished_captures(self.root / "recording")
        self.assertEqual([c["ticker"] for c in captures], ["KXBTC15M-W1", "KXETH15M-W1"])
        self.assertEqual((captures[0]["frames"], captures[0]["span_seconds"]), (4, 12.0))

    def test_one_capture_per_market_and_none_too_short(self):
        def row(ticker, frames, span, path):
            return {"ticker": ticker, "frames": frames, "span_seconds": span, "path": path}
        kept, excluded = screen([row("A", 3, 400.0, "a1"), row("A", 5, 500.0, "a2"), row("A", 5, 600.0, "a3"),
                                 row("B", 9, 299.0, "b1"), row("C", 2, 300.0, "c1")])
        self.assertEqual([c["path"] for c in kept], ["a2", "c1"])
        self.assertEqual([(e["path"], e["reason"]) for e in excluded], [("a1", "duplicate"), ("a3", "duplicate"), ("b1", "short")])
        # The synthetic windows span twelve seconds: under the default rule nothing is left, and nothing is written.
        with self.assertRaisesRegex(CompareError, "no finished capture"):
            compare(self.root / "recording", self.root / "short", workers=1)
        self.assertFalse((self.root / "short").exists())

    def test_compare_writes_every_case_and_sets_results_against_settlement(self):
        result = compare(self.root / "recording", self.root / "out", workers=1, resamples=50, min_span=0)
        self.assertEqual((result["captures"], result["settled"], result["runs"]), (2, 1, 2 * len(CASES) * len(CONDITIONS)))
        summary = json.loads((self.root / "out" / "summary.json").read_text())
        self.assertEqual((summary["data_quality"]["excluded"], summary["data_quality"]["span_seconds"]["median"]), ([], 12.0))
        rows = {(row["case"], row["condition"], row["series"]): row for row in summary["rows"]}
        joined = rows[("join", "strict", "all")]
        # Each market closes one trip: YES bought at 0.45 and NO at 0.45 lock ten cents, with no maker fee.
        self.assertEqual((joined["markets"], joined["settled_markets"], joined["fills"]), (2, 1, 4))
        self.assertAlmostEqual(joined["settlement_pnl_dollars"], 0.10)
        self.assertAlmostEqual(joined["cents_per_entry_contract"]["value"], 10.0)
        self.assertAlmostEqual(joined["cents_per_contract"]["value"], 5.0)
        self.assertEqual(joined["completion"]["value"], 1.0)
        self.assertIsNone(joined["completion"]["low"])          # fewer than ten clock windows get no interval
        self.assertEqual(joined["queue_ahead_opening"]["median"], 2.0)
        floored = rows[("join_floor", "strict", "all")]
        # One frame per market sees the open buy before the exit fills, and its quote already clears the floor.
        self.assertEqual(floored["exit_legs"], {"quote": 2, "floor": 0, "released": 0, "held": 0})
        self.assertEqual(floored["trips_by_basis"]["quote"]["contracts"], 2.0)
        paired = [row for row in summary["paired"] if (row["treated"], row["condition"], row["series"]) == ("join_floor", "strict", "all")]
        self.assertEqual((paired[0]["markets"], paired[0]["dollars_per_market"]["value"]), (1, 0.0))
        with open(self.root / "out" / "fills.csv", newline="") as handle:
            self.assertEqual(sum(1 for _ in csv.DictReader(handle)), sum(row["fills"] for key, row in rows.items() if key[2] == "all"))
        with self.assertRaises(FileExistsError):
            compare(self.root / "recording", self.root / "out", workers=1, min_span=0)

    def test_a_recording_without_a_journal_is_refused(self):
        with self.assertRaises(CompareError):
            compare(self.root, self.root / "elsewhere", workers=1)
