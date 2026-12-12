"""Offline checks of the exit-floor comparison (synthetic captures and a fake venue, no network)."""

import contextlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import csv
import io
import json
from pathlib import Path
import sys
import tempfile
from unittest import TestCase, mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from kalshiquant.capture import PRODUCTION_URL, CaptureError  # noqa: E402
from kalshiquant.maker_backtest import fill_fee  # noqa: E402
import exit_compare  # noqa: E402
from exit_compare import (  # noqa: E402
    BAND, CASES, CONDITIONS, FIGURES, CompareError, book_depth, compare, finished_captures, main, quote_policy, run_one,
    save_tapes, screen, simulation_policy, summarise,
)
import round_trips  # noqa: E402
from taker_flow import FlowError  # noqa: E402

BASE = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
# The journal keeps each path as typed on the recorder's command line, relative to wherever it ran.
STORED = "recorded/elsewhere/production"


def stamp(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def capture_text(ticker, frames):
    """A finished capture; each frame is (second, bid, ask, prints) and optionally the contracts at each touch."""
    def book(second, bid, ask, depth):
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
    for sequence, (second, bid, ask, prints, *depth) in enumerate(frames, 1):
        snapshot = book(second, bid, ask, depth[0] if depth else "2")
        events.append({"schema_version": 1, "recorded_at": stamp(second), "sequence": sequence, "type": "market_frame",
                       "snapshot": snapshot, "trades": [trade(*item) for item in prints], "trade_window_start": previous,
                       "trade_window_end": snapshot["book_requested_at"], "trade_coverage_complete": True,
                       "late_trades_excluded": 0})
        previous = snapshot["book_requested_at"]
    events.append({"schema_version": 1, "type": "capture_end", "recorded_at": stamp(999),
                   "summary": {"ticker": ticker, "complete": True, "reason": "completed", "succeeded": len(frames), "failed": 0}})
    return "".join(json.dumps(event) + "\n" for event in events)


def write_recording(folder, windows, results=None):
    """A recording folder; ``windows`` lists (close second, {ticker: frames, or None for a missing file}, journal fields)."""
    production = Path(folder) / "production"
    production.mkdir(parents=True)
    lines = []
    for close, markets, fields in windows:
        captures = []
        for ticker, frames in markets.items():
            name = f"capture-{ticker}.jsonl"
            if frames is not None:
                (production / name).write_text(capture_text(ticker, frames))
            captures.append({"ticker": ticker, "path": f"{STORED}/{name}", "complete": True})
        lines.append(json.dumps({"close_time": stamp(close), "captures": captures, **fields}))
    (Path(folder) / "windows.jsonl").write_text("\n".join(lines) + "\n")
    if results is not None:
        (Path(folder) / "outcomes.json").write_text(json.dumps({"markets": {t: {"result": r} for t, r in results.items()}}))
    return Path(folder)


def rewrite(path, change):
    events = [json.loads(line) for line in path.read_text().splitlines()]
    change(events)
    path.write_text("".join(json.dumps(event) + "\n" for event in events))


def read_rows(path):
    with open(path, newline="") as handle:
        return list(csv.DictReader(handle))


def summary_rows(folder):
    summary = json.loads((folder / "summary.json").read_text())
    return summary, {(row["case"], row["condition"], row["series"]): row for row in summary["rows"]}


def summary_row(case, close, settlement):
    """A run as ``run_one`` returns it, of a market that closed one trip in the middle band."""
    return {"ticker": f"KXBTC15M-{close}", "series": "KXBTC15M", "close_time": stamp(close), "case": case,
            "condition": "strict", "fills": 2, "contracts": 2.0, "settlement_pnl": settlement, "trip_total": settlement,
            "open_total": 0.0, "closed_contracts": 1.0, "open_contracts": 0.0, "closed_contracts" + BAND: 1.0,
            "open_contracts" + BAND: 0.0, "trip_total" + BAND: settlement, "open_total" + BAND: 0.0,
            "exit_rounds": dict.fromkeys(("quote", "floor", "released", "held"), 0), "exit_rounds_capped": 0,
            "by_basis": {basis: {"contracts": 0.0, "total": 0.0} for basis in ("quote", "floor", "released", "unchecked")},
            "queue": []}


# The touch stays at 0.45 / 0.55 with two contracts at each; a seller of YES at 0.45 and a
# buyer at 0.55, three contracts each, fill one contract of each joined quote.
FRAMES = [(1, "0.45", "0.55", []), (5, "0.45", "0.55", [("sell", 3, "0.45", "3", "no")]),
          (9, "0.45", "0.55", [("buy", 7, "0.55", "3", "yes")]), (13, "0.45", "0.55", [])]
# Two frames 399 seconds apart: long enough for the default span rule.
LONG = [(1, "0.45", "0.55", []), (400, "0.45", "0.55", [])]
# After a YES is bought at 0.45 the touch falls a cent. join's exit follows the ask to a YES
# sale at 0.45 and fills for nothing; join_floor holds it at 0.46, where it does not fill, so
# the buy settles: +0.55 on YES, -0.45 on NO.
FALLING = [(1, "0.45", "0.55", []), (5, "0.45", "0.55", [("sell", 3, "0.45", "3", "no")]),
           (9, "0.44", "0.45", []), (13, "0.44", "0.45", [("buy", 11, "0.45", "3", "yes")]), (17, "0.44", "0.45", [])]
# Five contracts trade at each touch where two are displayed: under the slow conditions a
# joined quote fills one contract behind two displayed, which the queue multiplier makes four.
SLOW = [(1, "0.45", "0.55", []), (5, "0.45", "0.55", []), (9, "0.45", "0.55", [("sell", 7, "0.45", "5", "no")]),
        (13, "0.45", "0.55", [("buy", 11, "0.55", "5", "yes")]), (17, "0.45", "0.55", [])]
# A buyer takes half a contract of the joined offer: half the YES bought at 0.45 is closed, half stays open.
PARTIAL = [(1, "0.45", "0.55", []), (5, "0.45", "0.55", [("sell", 3, "0.45", "3", "no")]),
           (9, "0.45", "0.55", [("buy", 7, "0.55", "2.5", "yes")]), (13, "0.45", "0.55", [])]
# A YES bought at 0.45, then the book falls to 0.04 / 0.06 and a YES is bought at 0.04. join
# closes the older buy with a NO at 0.94 (a YES sale at 0.06), and the 0.04 buy stays open.
BANDS = [(1, "0.45", "0.55", []), (5, "0.45", "0.55", [("sell", 3, "0.45", "3", "no")]),
         (9, "0.04", "0.06", []), (13, "0.04", "0.06", [("sell2", 11, "0.04", "3", "no")]),
         (17, "0.04", "0.06", [("buy", 15, "0.06", "3", "yes")]), (21, "0.04", "0.06", [])]


def trading_frames(count):
    """The touch stays at 0.45 / 0.55; in each of ``count`` intervals a joined quote closes one trip."""
    frames = [(1, "0.45", "0.55", [])]
    for number in range(1, count + 1):
        second = 1 + 4 * number
        frames.append((second, "0.45", "0.55", [(f"s{number}", second - 2.5, "0.45", "3", "no"),
                                                 (f"b{number}", second - 2, "0.55", "3", "yes")]))
    return frames


class CompareTest(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        recording = write_recording(self.root / "recording",
                                    [(900, {"KXBTC15M-W1": FRAMES, "KXETH15M-W1": FRAMES, "KXSOL15M-W1": FRAMES},
                                      {"planned_stop": True})],
                                    {"KXBTC15M-W1": "yes", "KXETH15M-W1": None})
        unfinished = recording / "production" / "capture-KXSOL15M-W1.jsonl"
        unfinished.write_text(unfinished.read_text().rsplit("\n", 2)[0] + "\n")

    def test_cases_and_conditions_build_valid_policies(self):
        for case in CASES:
            self.assertEqual(quote_policy(case).maker_fee_rate, D("0"))
        self.assertEqual(quote_policy("floor_release_5c").exit_release, D("0.05"))
        self.assertEqual(simulation_policy("price_levels_slow").queue_multiplier, D("2"))
        # No condition may run into a simulation limit: the cases are to differ in how they exit.
        for condition in CONDITIONS:
            policy = simulation_policy(condition)
            self.assertEqual((policy.max_gross_contracts, policy.bankroll), (D("10000"), D("10000")))

    def test_unfinished_captures_are_reported_not_dropped(self):
        captures, failed, skipped = finished_captures(self.root / "recording")
        self.assertEqual([c["ticker"] for c in captures], ["KXBTC15M-W1", "KXETH15M-W1"])
        self.assertEqual((captures[0]["frames"], captures[0]["span_seconds"]), (4, 12.0))
        self.assertEqual([(f["ticker"], f["reason"]) for f in failed], [("KXSOL15M-W1", "unreadable")])
        self.assertIn("completion footer", failed[0]["error"])
        self.assertEqual(skipped, 0)

    def test_captures_are_found_in_the_recording_whatever_path_the_journal_stored(self):
        folder = write_recording(self.root / "moved", [(900, {"KXBTC15M-W1": FRAMES, "KXETH15M-W1": FRAMES, "KXSOL15M-W1": None}, {}),
                                                       (1800, {}, {"skipped": True})])
        damaged = folder / "production" / "capture-KXETH15M-W1.jsonl"
        lines = damaged.read_text().splitlines(True)
        lines[2] = lines[2][:40] + "\n"
        damaged.write_text("".join(lines))
        captures, failed, skipped = finished_captures(folder)
        self.assertEqual([c["path"] for c in captures], [str(folder / "production" / "capture-KXBTC15M-W1.jsonl")])
        self.assertEqual([(f["ticker"], f["reason"]) for f in failed], [("KXETH15M-W1", "unreadable"), ("KXSOL15M-W1", "missing")])
        self.assertIn("line 3", failed[0]["error"])
        self.assertIn("No such file", failed[1]["error"])
        # The second journal line is a window in which the recorder found no market; older lines have no such key.
        self.assertEqual(skipped, 1)
        compare(folder, self.root / "out", workers=1, resamples=0, min_span=0)
        quality = json.loads((self.root / "out" / "summary.json").read_text())["data_quality"]
        self.assertEqual([(e["ticker"], e["reason"], e["error"]) for e in quality["excluded"]],
                         [(f["ticker"], f["reason"], f["error"]) for f in failed])
        self.assertEqual(quality["skipped_windows"], 1)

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
        self.assertEqual((result["captures"], result["settled"], result["runs"], result["excluded"]),
                         (2, 1, 2 * len(CASES) * len(CONDITIONS), 1))
        summary, rows = summary_rows(self.root / "out")
        quality = summary["data_quality"]
        self.assertEqual(([e["reason"] for e in quality["excluded"]], quality["span_seconds"]["median"]), (["unreadable"], 12.0))
        # Both kept captures come from the one window, which ended in a planned stop.
        self.assertEqual((quality["planned_stop_captures"], quality["planned_stop_windows"]), (2, 1))
        self.assertEqual((quality["gross_limit_refusals"], quality["cash_limit_refusals"]), (0, 0))
        self.assertEqual(summary["conditions"]["strict_slow"], {"max_gross_contracts": "10000", "bankroll": "10000",
                                                                "queue_model": "strict", "latency_seconds": "3",
                                                                "queue_multiplier": "2"})
        joined = rows[("join", "strict", "all")]
        # Each market closes one trip: YES bought at 0.45 and NO at 0.45 lock ten cents, with no maker fee.
        self.assertEqual((joined["markets"], joined["settled_markets"], joined["fills"]), (2, 1, 4))
        self.assertAlmostEqual(joined["settlement_pnl_dollars"], 0.10)
        self.assertAlmostEqual(joined["cents_per_entry_contract"]["value"], 10.0)
        self.assertAlmostEqual(joined["cents_per_contract"]["value"], 5.0)
        self.assertEqual(joined["completion"]["value"], 1.0)
        self.assertIsNone(joined["completion"]["low"])          # fewer than ten clock windows get no interval
        # Every entry lies between 10 and 90 cents, so each figure of the band equals its total.
        for name in FIGURES:
            self.assertEqual(joined[name + BAND], joined[name])
        self.assertEqual(joined["displayed_ahead_opening"]["median"], 2.0)
        # join has no floor, so its trips were closed by orders the floor never priced.
        self.assertEqual(joined["trips_by_basis"]["unchecked"]["contracts"], 2.0)
        floored = rows[("join_floor", "strict", "all")]
        # One planning round per market sees the open buy before the exit fills, and its quote already clears the floor.
        self.assertEqual(floored["exit_rounds"], {"quote": 2, "floor": 0, "released": 0, "held": 0})
        self.assertEqual((floored["exit_rounds_capped"], floored["trips_by_basis"]["quote"]["contracts"]), (0, 2.0))
        paired = [row for row in summary["paired"] if (row["treated"], row["condition"], row["series"]) == ("join_floor", "strict", "all")]
        self.assertEqual((paired[0]["markets"], paired[0]["dollars_per_market"]["value"]), (1, 0.0))
        fills = read_rows(self.root / "out" / "fills.csv")
        self.assertEqual(len(fills), sum(row["fills"] for key, row in rows.items() if key[2] == "all"))
        # A folder that exists is refused before any capture is run, although the folder is made only at the end.
        with mock.patch.object(exit_compare, "run_one", side_effect=AssertionError("a capture was run")), \
                self.assertRaises(FileExistsError):
            compare(self.root / "recording", self.root / "out", workers=1, min_span=0)

    def test_a_recording_without_a_journal_is_refused(self):
        with self.assertRaises(CompareError):
            compare(self.root, self.root / "elsewhere", workers=1)

    def test_no_simulation_limit_binds_and_one_that_does_shows(self):
        folder = write_recording(self.root / "busy", [(900, {"KXBTC15M-W1": trading_frames(8)}, {})], {"KXBTC15M-W1": "yes"})
        compare(folder, self.root / "out", workers=1, resamples=0, min_span=0)
        rows = read_rows(self.root / "out" / "rows.csv")
        joined = next(row for row in rows if (row["case"], row["condition"]) == ("join", "strict"))
        # Eight trips fill 16 contracts; the package's default cap of 10 gross contracts would stop at 10.
        self.assertEqual(float(joined["contracts"]), 16.0)
        self.assertEqual(sum(int(row["gross_limit_refusals"]) + int(row["cash_limit_refusals"]) for row in rows), 0)
        with mock.patch.dict(exit_compare.BASE_SIMULATION, {"max_gross_contracts": "4"}):
            compare(folder, self.root / "capped", workers=1, resamples=0, min_span=0)
        rows = read_rows(self.root / "capped" / "rows.csv")
        capped = next(row for row in rows if (row["case"], row["condition"]) == ("join", "strict"))
        self.assertEqual(float(capped["contracts"]), 4.0)
        self.assertGreater(int(capped["gross_limit_refusals"]), 0)
        quality = json.loads((self.root / "capped" / "summary.json").read_text())["data_quality"]
        self.assertEqual(quality["gross_limit_refusals"], sum(int(row["gross_limit_refusals"]) for row in rows))
        capture = finished_captures(folder)[0][0]
        with mock.patch.dict(exit_compare.BASE_SIMULATION, {"bankroll": "0.5"}):
            self.assertGreater(run_one((capture, "join", "strict", "yes"))["cash_limit_refusals"], 0)

    def test_queue_figures_are_the_displayed_size(self):
        folder = write_recording(self.root / "slow", [(900, {"KXBTC15M-W1": SLOW}, {})], {"KXBTC15M-W1": "yes"})
        compare(folder, self.root / "out", workers=1, resamples=0, min_span=0)
        ahead = {(row["condition"], row["closing"]): (row["displayed_ahead"], row["modelled_ahead"])
                 for row in read_rows(self.root / "out" / "fills.csv") if row["case"] == "join"}
        self.assertEqual((ahead[("strict", "0")], ahead[("strict", "1")]), (("2.0", "2.0"), ("2.0", "2.0")))
        self.assertEqual((ahead[("strict_slow", "0")], ahead[("strict_slow", "1")]), (("2.0", "4.0"), ("2.0", "4.0")))
        _, rows = summary_rows(self.root / "out")
        slow = rows[("join", "strict_slow", "all")]
        self.assertEqual((slow["displayed_ahead_opening"]["median"], slow["displayed_ahead_closing"]["median"]), (2.0, 2.0))

    def test_an_open_buy_settles_on_the_result_less_its_share_of_the_fee(self):
        folder = write_recording(self.root / "fee", [(900, {"KXBTC15M-W1": PARTIAL}, {})])
        capture = finished_captures(folder)[0][0]
        with mock.patch.dict(exit_compare.BASE_QUOTES, {"maker_fee_rate": "0.07"}):
            joined = run_one((capture, "join", "strict", "no"))
            floored = run_one((capture, "join_floor", "strict", "no"))
            fee = fill_fee(D("0.45"), D("1"), quote_policy("join"), simulation_policy("strict"))
        self.assertGreater(fee, 0)
        # The open half of the YES pays nothing when the market settles NO and keeps half of the buy's fee.
        self.assertEqual((joined["closed_contracts"], joined["open_contracts"]), (0.5, 0.5))
        self.assertAlmostEqual(joined["open_total"], float(-D("0.45") * D("0.5") - fee / 2))
        self.assertAlmostEqual(joined["trip_total"] + joined["open_total"], joined["settlement_pnl"])
        # The floor's exit for the open half is cut to its size.
        self.assertGreater(floored["exit_rounds_capped"], 0)

    def test_trips_that_do_not_add_up_to_the_settlement_are_refused(self):
        real = exit_compare.backtest_maker

        def misbooked(*args, **kwargs):
            report = real(*args, **kwargs)
            return {**report, "settlement_pnl_if_yes": str(D(report["settlement_pnl_if_yes"]) + 1)}

        with mock.patch.object(exit_compare, "backtest_maker", misbooked):
            with self.assertRaisesRegex(CompareError, "do not add up"):
                compare(self.root / "recording", self.root / "out", workers=1, min_span=0)
        # Nothing was written, so the comparison can simply be run again.
        self.assertFalse((self.root / "out").exists())

    def test_a_failed_run_leaves_no_output_folder(self):
        folder = write_recording(self.root / "outside", [(900, {"KXBTC15M-W1": FRAMES}, {})], {"KXBTC15M-W1": "yes"})
        # A print outside its frame's trade window passes read_capture but not the maker, and the
        # error names the run that failed.
        rewrite(folder / "production" / "capture-KXBTC15M-W1.jsonl",
                lambda events: events[2]["trades"][0].update(created_time=stamp(500)))
        with self.assertRaisesRegex(CompareError, r"^KXBTC15M-W1 \(capture-KXBTC15M-W1\.jsonl\), \w+ under \w+: .*outside"):
            compare(folder, self.root / "out", workers=1, min_span=0)
        self.assertFalse((self.root / "out").exists())
        # The command says the same, with one worker or several, on a capture long enough for its screen.
        late = write_recording(self.root / "late", [(900, {"KXBTC15M-W1": LONG[:1] + [(400, "0.45", "0.55", [
            ("sell", 300, "0.45", "3", "no")])]}, {})], {"KXBTC15M-W1": "yes"})
        rewrite(late / "production" / "capture-KXBTC15M-W1.jsonl",
                lambda events: events[2]["trades"][0].update(created_time=stamp(500)))
        for workers in (1, 2):
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                self.assertEqual(main(["compare", str(late), str(self.root / "out"), "--workers", str(workers)]), 2)
            self.assertRegex(error.getvalue(), r"^error: KXBTC15M-W1 \(capture-KXBTC15M-W1\.jsonl\), \w+ under \w+: .*outside")
            self.assertFalse((self.root / "out").exists())
        # A close time that names no zone stops the maker with a ModelError, which the command reports with
        # the run that failed.
        naive = write_recording(self.root / "naive", [(900, {"KXBTC15M-W1": LONG}, {})], {"KXBTC15M-W1": "yes"})
        rewrite(naive / "production" / "capture-KXBTC15M-W1.jsonl",
                lambda events: [event["snapshot"]["market"].update(close_time="2026-12-11T12:15:00")
                                for event in events if event["type"] == "market_frame"])
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            self.assertEqual(main(["compare", str(naive), str(self.root / "out"), "--workers", "1", "--resamples", "0"]), 2)
        self.assertRegex(error.getvalue(), r"^error: KXBTC15M-W1 \(capture-KXBTC15M-W1\.jsonl\), \w+ under \w+: .*timezone")
        self.assertFalse((self.root / "out").exists())

    def test_ten_clock_windows_give_intervals_and_workers_give_the_same_result(self):
        tickers = [f"KXBTC15M-W{number}" for number in range(10)]
        folder = write_recording(self.root / "ten", [(900 * (number + 1), {ticker: FALLING}, {}) for number, ticker in enumerate(tickers)],
                                 {ticker: "yes" if number % 2 else "no" for number, ticker in enumerate(tickers)})
        compare(folder, self.root / "one", workers=1, resamples=200, min_span=0)
        compare(folder, self.root / "two", workers=2, resamples=200, min_span=0)
        self.assertEqual((self.root / "one" / "rows.csv").read_text(), (self.root / "two" / "rows.csv").read_text())
        one, rows = summary_rows(self.root / "one")
        two, _ = summary_rows(self.root / "two")
        self.assertEqual({**one, "seconds": None}, {**two, "seconds": None})
        paired = next(row for row in one["paired"] if (row["treated"], row["condition"], row["series"]) == ("join_floor", "strict", "all"))
        difference = paired["dollars_per_market"]
        self.assertEqual((paired["markets"], difference["windows"]), (10, 10))
        self.assertAlmostEqual(difference["value"], 0.05)       # (5 x 0.55 - 5 x 0.45) / 10 markets
        self.assertLess(difference["low"], difference["value"])
        self.assertGreater(difference["high"], difference["value"])
        held = rows[("join_floor", "strict", "all")]["cents_per_entry_contract"]
        self.assertAlmostEqual(held["value"], 5.0)
        self.assertLess(held["low"], held["high"])

    def test_intervals_use_the_draws_and_percentiles_of_round_trips(self):
        per_window = [(-0.4 + 0.1 * (number % 7), 2.0 + number % 3) for number in range(12)]
        ours = exit_compare._Resampler(50, 3).interval(per_window)
        theirs = round_trips._Resampler(50, 3).interval(per_window, 0, 1)
        for key in ("value", "low", "high"):
            self.assertAlmostEqual(100 * ours[key], theirs[key])

    def test_rows_that_cover_the_same_windows_get_the_same_intervals(self):
        rows = [summary_row(case, 900 * number, 0.1 * (number % 4) - 0.15) for case in ("skew", "floor") for number in range(1, 13)]
        lines = {row["case"]: row for row in summarise(rows, resamples=200)["rows"] if row["series"] == "all"}
        self.assertIsNotNone(lines["skew"]["cents_per_entry_contract"]["low"])
        for name in FIGURES:
            self.assertEqual(lines["skew"][name], lines["floor"][name])

    def test_the_paired_difference_has_a_twin_for_the_middle_band(self):
        rows = []
        for number in range(1, 4):
            floor = summary_row("floor", 900 * number, 0.30)
            # Of the floor's 0.30 per market, 0.25 came from a trip outside the band.
            floor["trip_total" + BAND] = 0.05
            rows += [summary_row("skew", 900 * number, 0.10), floor]
        paired = next(row for row in summarise(rows, resamples=0)["paired"]
                      if (row["treated"], row["condition"], row["series"]) == ("floor", "strict", "all"))
        self.assertEqual(paired["markets"], 3)
        self.assertAlmostEqual(paired["dollars_per_market"]["value"], 0.20)
        self.assertAlmostEqual(paired["dollars_per_market" + BAND]["value"], -0.05)
        self.assertEqual(paired["dollars_per_market" + BAND]["windows"], 3)

    def test_no_interval_without_resamples_or_a_usable_draw(self):
        rows = [summary_row("skew", 900 * number, 0.1 * (number % 4) - 0.15) for number in range(1, 13)]
        figure = summarise(rows, resamples=0)["rows"][0]["cents_per_entry_contract"]
        self.assertEqual((figure["low"], figure["high"], figure["windows"]), (None, None, 12))
        self.assertIsNotNone(figure["value"])
        # One window of ten has a denominator: a single draw often misses it, and then there is no interval.
        sparse = [(1.0, 1.0)] + [(0.0, 0.0)] * 9
        lows = [exit_compare._Resampler(1, seed).interval(sparse)["low"] for seed in range(40)]
        self.assertIn(None, lows)
        self.assertTrue(any(low is not None for low in lows))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            main(["compare", str(self.root / "recording"), str(self.root / "out"), "--resamples", "-1"])
        self.assertEqual(stopped.exception.code, 2)

    def test_the_band_is_round_trips_middle_band_set_by_each_entry(self):
        # The YES price of the entry's own fill decides, ends included: a NO bought at q is a YES sale at 1 - q.
        for side, price, middle in (("yes", "0.10", True), ("yes", "0.90", True), ("no", "0.10", True), ("no", "0.90", True),
                                    ("yes", "0.09", False), ("no", "0.91", False), ("yes", "0.905", False), ("no", "0.0950", False)):
            self.assertEqual(exit_compare._middle(side, price), middle, (side, price))
        folder = write_recording(self.root / "bands", [(900, {"KXBTC15M-W1": BANDS}, {})], {"KXBTC15M-W1": "yes"})
        compare(folder, self.root / "out", workers=1, resamples=0, min_span=0)
        _, rows = summary_rows(self.root / "out")
        line = rows[("join", "strict", "all")]
        # Bought at 0.45 and closed by a YES sale at 0.06 (-0.39): a trip in the band of its entry. Bought at 0.04 and
        # settled YES (+0.96): outside it.
        self.assertEqual((line["entry_contracts"], line["entry_contracts" + BAND]), (2.0, 1.0))
        self.assertAlmostEqual(line["cents_per_entry_contract"]["value"], 28.5)
        self.assertAlmostEqual(line["cents_per_entry_contract" + BAND]["value"], -39.0)
        self.assertAlmostEqual(line["cents_per_contract"]["value"], 19.0)
        self.assertAlmostEqual(line["cents_per_contract" + BAND]["value"], -19.5)
        self.assertAlmostEqual(line["trip_cents_per_closed_contract" + BAND]["value"], -39.0)
        self.assertEqual((line["completion"]["value"], line["completion" + BAND]["value"]), (0.5, 1.0))

    def test_book_depth_counts_the_contracts_at_each_touch(self):
        path = self.root / "depth.jsonl"
        path.write_text(capture_text("KXETH15M-W1", [(1, "0.45", "0.55", [], "1"), (5, "0.45", "0.55", [], "3"),
                                                     (9, "0.46", "0.54", [], "5"), (13, "0.45", "0.55", [], "7"),
                                                     (17, "0.05", "0.07", [], "9")]))
        # Contracts behind the best bid do not count.
        rewrite(path, lambda events: [event["snapshot"]["orderbook_response"]["orderbook_fp"]["yes_dollars"].insert(0, ["0.40", "50"])
                                      for event in events if event["type"] == "market_frame" and event["sequence"] < 5])
        depth = book_depth([{"path": str(path), "series": "KXETH15M"}])
        # Four books lie between 10 and 90 cents, with 1, 3, 5 and 7 contracts at each touch.
        self.assertEqual(depth, {"KXETH15M": {"sides": 8, "median": 4.0, "p25": 3.0, "p75": 7.0},
                                 "all": {"sides": 8, "median": 4.0, "p25": 3.0, "p75": 7.0}})


def tape_trade(ticker, minute, side):
    return {"trade_id": f"{ticker}-{minute}", "ticker": ticker, "created_time": f"2026-12-11T12:{minute:02d}:00Z",
            "taker_outcome_side": side, "count_fp": "3.00", "yes_price_dollars": "0.4500", "no_price_dollars": "0.5500"}


def market(ticker, result, value, close="2026-12-11T12:15:00Z"):
    return {"ticker": ticker, "result": result, "settlement_value_dollars": value, "close_time": close,
            "open_time": "2026-12-11T12:00:00Z"}


class FakeVenue:
    """The public GETs ``save_tapes`` makes, answered from tables laid out the way the venue lays them out."""

    def __init__(self, markets, trades, refused=(), empty_series=()):
        self.markets, self.trades, self.refused, self.empty_series = markets, trades, set(refused), set(empty_series)

    def get(self, path, params=None):
        if path in self.refused:
            raise FlowError("request kept failing")
        if path.startswith("/series/"):
            return {"series": None if path in self.empty_series else {"fee_type": "quadratic", "fee_multiplier": 1}}
        if path == "/markets/trades":
            listed = sorted(self.trades.get(params["ticker"], []), key=lambda trade: trade["created_time"], reverse=True)
            start = int(params["cursor"] or 0)
            # Pages of three, newest first, that overlap by one: a print can be listed twice.
            return {"trades": listed[start:start + 3], "cursor": str(start + 2) if start + 2 < len(listed) else ""}
        return {"market": self.markets[path.rsplit("/", 1)[1]]}


class SaveTapesTest(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.recording = write_recording(self.root / "recording", [
            (900, {"KXBTC15M-A": LONG, "KXETH15M-A": LONG, "KXSOL15M-A": LONG, "KXDOGE15M-A": None, "KXETH15M-S": FRAMES}, {}),
            (1800, {"KXBTC15M-B": LONG}, {})])
        self.markets = {"KXBTC15M-A": market("KXBTC15M-A", "yes", "1.0000"), "KXETH15M-A": market("KXETH15M-A", "no", "0.0000"),
                        "KXSOL15M-A": market("KXSOL15M-A", "", None), "KXBTC15M-B": market("KXBTC15M-B", "yes", "1.0000", close=None)}
        self.trades = {"KXBTC15M-A": [tape_trade("KXBTC15M-A", minute, "yes" if minute % 2 else "no") for minute in range(1, 6)],
                       "KXETH15M-A": [tape_trade("KXETH15M-A", minute, "no") for minute in range(1, 4)]}

    def test_every_settled_market_compare_keeps_is_saved_for_round_trips(self):
        venue = FakeVenue(self.markets, self.trades, refused={"/series/KXETH15M"}, empty_series={"/series/KXSOL15M"})
        tapes = self.root / "tapes"
        meta = save_tapes(venue, tapes, self.recording)
        self.assertEqual(meta["markets_saved"], 2)
        self.assertEqual(sorted(path.name for path in tapes.iterdir()), ["fetch_meta.json", "trades.csv", "windows.csv"])
        self.assertEqual(json.loads((tapes / "fetch_meta.json").read_text()), meta)
        # The market with no capture on disk, the one whose close time is missing and the unsettled one are listed
        # with their reasons; a failed fee lookup costs no market.
        skipped = [(row["ticker"], row["reason"]) for row in meta["skipped"]]
        self.assertEqual([ticker for ticker, _ in skipped], ["KXDOGE15M-A", "KXBTC15M-B", "KXSOL15M-A"])
        self.assertEqual((skipped[0][1], skipped[2][1]), ("missing", "not settled"))
        self.assertIn("NoneType", skipped[1][1])
        self.assertEqual([(row["ticker"], row["reason"]) for row in meta["excluded"]], [("KXETH15M-S", "short")])
        self.assertEqual(meta["fees"], {"KXBTC15M": {"fee_type": "quadratic", "fee_multiplier": 1},
                                        "KXETH15M": {"error": "request kept failing"},
                                        "KXSOL15M": {"fee_type": None, "fee_multiplier": None}})
        prints = read_rows(tapes / "trades.csv")
        self.assertEqual([row["trade_id"] for row in prints if row["ticker"] == "KXBTC15M-A"],
                         [f"KXBTC15M-A-{minute}" for minute in range(1, 6)])     # each print once, oldest first
        report = round_trips.report(tapes, resamples=0)
        self.assertEqual((report["markets"], report["prints"], report["series"]), (2, 8, ["KXBTC15M", "KXETH15M"]))
        self.assertEqual(report["maker_account"]["all"]["contracts"], 24.0)
        with self.assertRaises(FileExistsError):
            save_tapes(venue, tapes, self.recording)

    def test_a_market_without_a_zone_or_a_usable_settlement_is_skipped(self):
        # The checks round_trips fetch makes before it saves a market.
        bad = {"KXBTC15M-A": (market("KXBTC15M-A", "yes", "1.0000", close="2026-12-11T12:15:00"), "names no zone"),
               "KXETH15M-A": (market("KXETH15M-A", "no", "1.5000"), "usable settlement")}
        for ticker, (record, reason) in bad.items():
            with self.subTest(ticker=ticker):
                meta = save_tapes(FakeVenue({**self.markets, ticker: record}, self.trades), self.root / ticker,
                                  self.recording)
                self.assertEqual(meta["markets_saved"], 1)
                self.assertIn(reason, {row["ticker"]: row["reason"] for row in meta["skipped"]}[ticker])

    def test_a_run_that_saves_no_market_is_an_error_and_leaves_no_tape(self):
        venue = FakeVenue({ticker: market(ticker, "", None) for ticker in self.markets}, self.trades)
        # The missing capture and the four unsettled markets are skipped; the short capture was excluded.
        with self.assertRaisesRegex(CompareError, r"no market could be saved \(5 skipped, 1 excluded, the first because: missing"):
            save_tapes(venue, self.root / "tapes", self.recording)
        self.assertEqual(list((self.root / "tapes").iterdir()), [])
        # A screen that keeps nothing says what it left out.
        short = write_recording(self.root / "short", [(900, {"KXBTC15M-A": FRAMES, "KXETH15M-A": FRAMES}, {})])
        with self.assertRaisesRegex(CompareError, r"\(0 skipped, 2 excluded\)"):
            save_tapes(FakeVenue(self.markets, self.trades), self.root / "none", short)

    def test_an_unreadable_capture_of_a_market_with_a_readable_one_is_excluded_not_skipped(self):
        # The market's readable capture is too short for the screen; its other capture lost its footer.
        broken = self.recording / "production" / "capture-KXETH15M-S-2.jsonl"
        broken.write_text(capture_text("KXETH15M-S", LONG).rsplit("\n", 2)[0] + "\n")
        journal = self.recording / "windows.jsonl"
        journal.write_text(journal.read_text() + json.dumps({"close_time": stamp(2700), "captures": [
            {"ticker": "KXETH15M-S", "path": f"{STORED}/{broken.name}", "complete": False}]}) + "\n")
        meta = save_tapes(FakeVenue(self.markets, self.trades), self.root / "tapes", self.recording)
        self.assertNotIn("KXETH15M-S", [row["ticker"] for row in meta["skipped"]])
        self.assertEqual(sorted((row["ticker"], row["reason"]) for row in meta["excluded"]),
                         [("KXETH15M-S", "short"), ("KXETH15M-S", "unreadable")])

    def test_an_interrupted_run_leaves_nothing_round_trips_would_read(self):
        class Dropped(FakeVenue):
            def get(self, path, params=None):
                if path == "/markets/KXETH15M-A":
                    raise RuntimeError("connection lost")       # not handled, as an interruption would not be
                return super().get(path, params)

        with self.assertRaises(RuntimeError):
            save_tapes(Dropped(self.markets, self.trades), self.root / "tapes", self.recording)
        self.assertFalse((self.root / "tapes" / "trades.csv").exists())
        self.assertFalse((self.root / "tapes" / "windows.csv").exists())

    def test_the_command_waits_out_the_rate_budget_as_round_trips_fetch_does(self):
        made = []

        def reader(**options):
            made.append(options)
            return FakeVenue(self.markets, self.trades)

        with mock.patch.object(exit_compare, "PublicReader", reader), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["tapes", str(self.recording), str(self.root / "tapes")]), 0)
        self.assertEqual(made, [{"tries": 60}])
