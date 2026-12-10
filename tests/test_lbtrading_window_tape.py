"""Offline checks of the Challenge 01 tape comparison (synthetic prints and a fake reader)."""

import contextlib
import csv
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import random
from statistics import NormalDist
import sys
import tempfile
from unittest import TestCase
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from taker_flow import FlowError, Print  # noqa: E402
from window_binary import probit_spread, share_inside  # noqa: E402
from window_tape import (  # noqa: E402
    AVERAGE, POINT, WindowTapeError, fixing_kind, late_shares, lookup_fixings, main, read_fixings, report, window_close,
)

AVERAGE_RULE = ("If the simple average of the sixty seconds of CF Benchmarks' BRTI before 9:00 AM EST on Dec 10, 2026 is at least "
                "the simple average of the sixty seconds of CF Benchmarks' BRTI before 8:45 AM EST on December 10, 2026, "
                "then the market resolves to Yes.")
POINT_RULES = (
    "If the close price of the 1-minute candlestick for Gold on Dec 10, 2026 at 9:00 AM EST is at least the close price of the "
    "1-minute Pyth GOLD candlestick at 8:45 AM EST on December 10, 2026 USD/t.oz, then the market resolves to Yes.",
    "If the close price of the 1-minute candlestick for Natural Gas on Dec 10, 2026 at 9:00 AM EST is at least 3.49008 USD/MMBtu, "
    "then the market resolves to Yes.",
    "If the close yield (%) of the 1-minute Pyth candlestick for 2-year U.S. Treasury ending at 9:00 AM EST on Dec 10, 2026 is at "
    "least the opening target yield, then the market resolves to Yes.",
    "If the value of the USD/JPY exchange rate is at least the value of the USD/JPY exchange rate as published by Pyth Network at "
    "8:45 AM EST on December 10, 2026 At 9:00 AM EST on Dec 10, 2026, then the market resolves to Yes.",
    "If the value of the S&P 500 index, as calculated by S&P Dow Jones Indices, on Dec 9, 2026 at 3:30 PM EST is at least the close "
    "price of the 1-minute candlestick for the S&P 500 at 3:15 PM EST on December 9, 2026, then the market resolves to Yes.",
)
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
EASTERN = ZoneInfo("America/New_York")
FIRST_CLOSE = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)


def ticker(series: str, close: datetime) -> str:
    local = close.astimezone(EASTERN)
    return f"{series}-{local:%y}{MONTHS[local.month - 1]}{local:%d%H%M}-00"


def printed(series: str, close: datetime, seconds_left: float, price: float) -> Print:
    return Print(0, close.timestamp() - seconds_left, ticker(series, close), True, 1.0, price)


class RuleTests(TestCase):
    def test_recorded_phrases_are_recognised(self):
        self.assertEqual(fixing_kind(AVERAGE_RULE), AVERAGE)
        self.assertEqual(fixing_kind(AVERAGE_RULE.replace(" is at least ", "  is at\nleast ")), AVERAGE)   # spacing only
        for rule in POINT_RULES:
            self.assertEqual(fixing_kind(rule), POINT, rule)

    def test_other_wording_is_refused(self):
        refused = (
            "",
            AVERAGE_RULE.replace("sixty seconds", "five minutes"),
            AVERAGE_RULE.replace("at least", "above"),
            AVERAGE_RULE + " Unless the exchange decides otherwise.",
            # a point phrase that mentions an average must not pass as a point fixing
            POINT_RULES[0].replace("the close price of the 1-minute Pyth GOLD candlestick", "the simple average of Pyth GOLD prices"),
            "If Ripple has the highest return out of BTC (Bitcoin), ETH (Ethereum), SOL (Solana), XRP (Ripple), and HYPE "
            "(Hyperliquid) from Dec 10 - 8:45AM EST to 9:00AM EST, then the market resolves to Yes.",
        )
        for rule in refused:
            self.assertIsNone(fixing_kind(rule), rule)

    def test_window_close_reads_eastern_time(self):
        winter = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
        summer = datetime(2026, 7, 4, 13, 15, tzinfo=timezone.utc)
        self.assertEqual(window_close("KXBTC15M-26DEC100900-00"), winter.timestamp())      # EST, UTC-5
        self.assertEqual(window_close("KXGOLD15M-26JUL040915-15"), summer.timestamp())     # EDT, UTC-4
        self.assertEqual(window_close(ticker("KXBTC15M", winter)), winter.timestamp())
        for bad in ("KXBTC15M", "KXBTC15M-26XXX100900-00", "KXBTC15M-26DEC1009-00", "KXBTC15M-26FEB300900-00"):
            with self.assertRaises(WindowTapeError):
                window_close(bad)


class ShareTests(TestCase):
    KINDS = {"KXAAA15M": AVERAGE, "KXPPP15M": POINT, "KXOTHER15M": "ignored"}

    def test_each_market_counts_once_per_band_at_its_median_price(self):
        close = FIRST_CLOSE
        later = close + timedelta(minutes=15)
        prints = [
            printed("KXAAA15M", close, 20, 0.95), printed("KXAAA15M", close, 10, 0.97), printed("KXAAA15M", close, 5, 0.50),
            printed("KXAAA15M", later, 30, 0.40),                # the band (30, 0] includes exactly 30 seconds left
            printed("KXAAA15M", later, 45, 0.99),                # band (60, 30]
            printed("KXPPP15M", close, 12, 0.60), printed("KXPPP15M", later, 0, 0.60),     # zero seconds left is outside
            printed("KXPPP15M", later, 200, 0.60), printed("KXOTHER15M", close, 10, 0.50), printed("KXNONE15M", close, 10, 0.50),
        ]
        rows = {tuple(row["seconds_left"]): row for row in late_shares(prints, self.KINDS, resamples=50)}
        last = rows[(30.0, 0.0)]
        self.assertEqual((last[AVERAGE]["markets"], last[AVERAGE]["inside"]), (2, 1))       # medians 0.95 and 0.40
        self.assertEqual((last[POINT]["markets"], last[POINT]["inside"]), (1, 1))
        self.assertAlmostEqual(last["point_minus_average"]["difference"], 0.5)
        self.assertEqual(last["point_minus_average"]["windows"], 2)
        self.assertAlmostEqual(last[POINT]["model_share"], share_inside(0.1, 0.9, 888, 900))
        self.assertAlmostEqual(last[POINT]["other_model_share"], share_inside(0.1, 0.9, 888, 900, 60))
        expected = (share_inside(0.1, 0.9, 890, 900, 60) + share_inside(0.1, 0.9, 870, 900, 60)) / 2
        self.assertAlmostEqual(last[AVERAGE]["model_share"], expected)
        self.assertAlmostEqual(last[AVERAGE]["other_model_share"], (share_inside(0.1, 0.9, 890, 900) + share_inside(0.1, 0.9, 870, 900)) / 2)
        middle = rows[(60.0, 30.0)]
        self.assertEqual((middle[AVERAGE]["markets"], middle[AVERAGE]["inside"], middle[POINT]["markets"]), (1, 0, 0))
        self.assertIsNone(middle[POINT]["share"])
        self.assertIsNone(middle[POINT]["other_model_share"])
        self.assertIsNone(middle["point_minus_average"]["difference"])
        self.assertIsNone(middle["point_minus_average"]["low"])
        self.assertEqual(rows[(120.0, 60.0)][AVERAGE]["markets"], 0)

    def test_prices_drawn_from_the_model_reproduce_its_shares(self):
        rng = random.Random(4)
        normal = NormalDist()
        prints = []
        for index in range(600):
            close = FIRST_CLOSE + timedelta(minutes=15 * index)
            for series, average in (("KXAAA15M", 60.0), ("KXPPP15M", 0.0)):
                z = rng.gauss(0.0, probit_spread(880, 900, average))
                prints.append(printed(series, close, 20, min(0.999, max(0.001, normal.cdf(z)))))
        row = late_shares(prints, self.KINDS, bands=((30.0, 0.0),), resamples=300)[0]
        for kind, average in ((AVERAGE, 60.0), (POINT, 0.0)):
            self.assertAlmostEqual(row[kind]["model_share"], share_inside(0.1, 0.9, 880, 900, average))
            self.assertAlmostEqual(row[kind]["share"], row[kind]["model_share"], delta=0.04)
        gap = row["point_minus_average"]
        self.assertGreater(gap["low"], 0.05)             # the point contract is undecided more often
        self.assertTrue(gap["low"] <= gap["difference"] <= gap["high"])

    def test_invalid_bounds_and_bands_fail(self):
        for arguments in ({"low": 0.9, "high": 0.1}, {"low": 0.0}, {"bands": ((10.0, 20.0),)}, {"bands": ((1000.0, 0.0),)}):
            with self.assertRaises(WindowTapeError):
                late_shares([], self.KINDS, **arguments)


class FakeReader:
    def __init__(self, rules):
        self.rules, self.paths = rules, []

    def get(self, path, params=None):
        self.paths.append(path)
        rule = self.rules[path.rsplit("/", 1)[1].split("-")[0]]
        if isinstance(rule, Exception):
            raise rule
        return rule


class FetchTests(TestCase):
    def test_fetch_records_kinds_and_report_runs_offline(self):
        closes = [FIRST_CLOSE + timedelta(minutes=15 * index) for index in range(3)]
        rows = []
        for close in closes:
            for series, price in (("KXAAA15M", 0.97), ("KXPPP15M", 0.70), ("KXODD15M", 0.5), ("KXDOWN15M", 0.5), ("KXGAME", 0.5)):
                name = ticker(series, close) if series.endswith("15M") else "KXGAME-26DEC07AAABBB-AAA"
                stamp = datetime.fromtimestamp(close.timestamp() - 10, timezone.utc).isoformat().replace("+00:00", "Z")
                rows.append((0, stamp, name, "yes", "5.00", f"{price:.4f}", f"{series}{close.timestamp()}"))
        reader = FakeReader({"KXAAA15M": {"market": {"rules_primary": AVERAGE_RULE}},
                             "KXPPP15M": {"market": {"rules_primary": POINT_RULES[0]}},
                             "KXODD15M": {"market": {"rules_primary": "If something else happens, then the market resolves to Yes."}},
                             "KXDOWN15M": FlowError("request kept failing")})
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with open(directory / "trades.csv", "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(("slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price", "trade_id"))
                writer.writerows(rows)
            found = lookup_fixings(reader, directory)
            self.assertEqual(found, {"series": 4, "unrecognised": ["KXODD15M"],
                                     "failures": [{"series": "KXDOWN15M", "error": "FlowError"}]})
            self.assertEqual(len(reader.paths), 4)       # one request per 15-minute series, none for other markets
            self.assertEqual(read_fixings(directory / "fixings.csv"), {"KXAAA15M": AVERAGE, "KXPPP15M": POINT})
            result = report(directory, resamples=20)
            self.assertEqual(result["series"], {AVERAGE: ["KXAAA15M"], POINT: ["KXPPP15M"]})
            last = result["bands"][-1]
            self.assertEqual((last[AVERAGE]["markets"], last[AVERAGE]["inside"]), (3, 0))
            self.assertEqual((last[POINT]["markets"], last[POINT]["inside"]), (3, 3))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["report", str(directory), "--resamples", "20", "--low", "0.2", "--high", "0.8"]), 0)
            self.assertEqual(json.loads(output.getvalue())["bounds"], [0.2, 0.8])

    def test_malformed_fixings_file_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixings.csv"
            path.write_text("series,kind\nKXAAA15M,average\n", encoding="utf-8")
            with self.assertRaises(WindowTapeError):
                read_fixings(path)
            path.write_text("series,kind,ticker,rule\nKXAAA15M,guess,T,text\n", encoding="utf-8")
            with self.assertRaises(WindowTapeError):
                read_fixings(path)
