import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from http.client import IncompleteRead, InvalidURL, RemoteDisconnected
from pathlib import Path
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

import taker_flow as tf  # noqa: E402


MARKETS = {
    "GAME-1-A": tf.Market("GAME-1", 1.0),
    "GAME-1-B": tf.Market("GAME-1", 0.0),
    "UPDOWN-1": tf.Market("UPDOWN-1", 0.0),
    "RACE-1-X": tf.Market("RACE-1", None),
    "SPREAD-1-P": tf.Market("SPREAD-1", 1.0),
}
EVENTS = {
    "GAME-1": tf.Event("GAME", True, 2),
    "UPDOWN-1": tf.Event("UPDOWN", True, 1),
    "RACE-1": tf.Event("RACE", True, 3),
    "SPREAD-1": tf.Event("SPREAD", False, 2),
}


def trade(ticker, yes, contracts, price, slot=100, seconds=0.0):
    return tf.Print(slot, 1000.0 + seconds, ticker, yes, contracts, price)


PRINTS = [
    trade("GAME-1-A", True, 10, 0.61),
    trade("GAME-1-B", True, 10, 0.41, seconds=1.0),
    trade("GAME-1-A", False, 5, 0.59, seconds=2.0),
    trade("GAME-1-B", False, 5, 0.39, seconds=2.0),
    trade("RACE-1-X", True, 3, 0.30),
    trade("UPDOWN-1", True, 4, 0.50),
    trade("UPDOWN-1", False, 4, 0.49),
    trade("SPREAD-1-P", True, 2, 0.40),
    trade("KXMVEPARLAY-1", True, 100, 0.05),
    trade("NEW-1", False, 1, 0.20),
]


def kind(item):
    return tf.structure(item.ticker, MARKETS, EVENTS)


class MeasurementTests(unittest.TestCase):
    def test_structure_needs_an_exclusive_event_with_another_book(self):
        self.assertEqual(tf.structure("GAME-1-A", MARKETS, EVENTS), tf.COMPLEMENT)
        self.assertEqual(tf.structure("RACE-1-X", MARKETS, EVENTS), tf.COMPLEMENT)
        self.assertEqual(tf.structure("UPDOWN-1", MARKETS, EVENTS), tf.NO_COMPLEMENT)    # one market: both sides share a book
        self.assertEqual(tf.structure("SPREAD-1-P", MARKETS, EVENTS), tf.NO_COMPLEMENT)  # several markets, not exclusive
        self.assertEqual(tf.structure("KXMVEPARLAY-1", MARKETS, EVENTS), tf.COMBO)
        self.assertEqual(tf.structure("NEW-1", MARKETS, EVENTS), tf.UNKNOWN)

    def test_side_shares_by_prints_and_contracts(self):
        shares = tf.side_shares(PRINTS, kind)
        complement = shares[tf.COMPLEMENT]
        self.assertEqual(complement["prints"], 5)
        self.assertAlmostEqual(complement["yes_share_prints"], 3 / 5)
        self.assertAlmostEqual(complement["yes_share_contracts"], 23 / 33)
        self.assertAlmostEqual(shares[tf.NO_COMPLEMENT]["yes_share_prints"], 2 / 3)
        self.assertAlmostEqual(shares[tf.COMBO]["yes_share_contracts"], 1.0)
        self.assertAlmostEqual(shares[tf.UNKNOWN]["yes_share_prints"], 0.0)

    def test_rate_weights_count_busy_instants_more(self):
        quiet = [trade("UPDOWN-1", False, 1, 0.5, slot=1, seconds=0.0), trade("UPDOWN-1", False, 1, 0.5, slot=1, seconds=4.0)]
        busy = [trade("UPDOWN-1", True, 1, 0.5, slot=2, seconds=0.0), trade("UPDOWN-1", True, 1, 0.5, slot=2, seconds=0.5)]
        rates = tf.slot_rates(quiet + busy)
        self.assertAlmostEqual(rates[1], 0.5)
        self.assertAlmostEqual(rates[2], 2.0)      # spans under one second count as one second
        shares = tf.side_shares(quiet + busy, lambda item: "all", rates)["all"]
        self.assertAlmostEqual(shares["yes_share_prints"], 0.5)
        self.assertAlmostEqual(shares["weighted_yes_share_prints"], 0.8)

    def test_pair_margins_use_only_two_market_exclusive_events(self):
        margins = tf.pair_margins(PRINTS, MARKETS, EVENTS)
        self.assertEqual(len(margins["yes_pair"]), 1)
        self.assertAlmostEqual(margins["yes_pair"][0], 0.61 + 0.41 - 1)
        self.assertAlmostEqual(margins["no_pair"][0], 1 - 0.59 - 0.39)
        self.assertEqual(len(margins["yes_over_no"]), 2)
        for value in margins["yes_over_no"]:
            self.assertAlmostEqual(value, 0.0)     # YES in one book costs what NO in the other does

    def test_pair_margins_keep_instants_apart_and_average_by_size(self):
        prints = [trade("GAME-1-A", True, 30, 0.60), trade("GAME-1-A", True, 10, 0.64), trade("GAME-1-B", True, 5, 0.42),
                  trade("GAME-1-B", True, 5, 0.70, slot=200)]
        margins = tf.pair_margins(prints, MARKETS, EVENTS)
        self.assertEqual(len(margins["yes_pair"]), 1)
        self.assertAlmostEqual(margins["yes_pair"][0], 0.61 + 0.42 - 1)

    def test_settlement_edge_signs_and_unsettled_markets(self):
        edge = tf.settlement_edge(PRINTS, MARKETS, kind, resamples=50, seed=1)
        complement = edge[tf.COMPLEMENT]
        self.assertAlmostEqual(complement["yes_taker"]["edge_per_contract"], (10 * (0.61 - 1) + 10 * 0.41) / 20)
        self.assertAlmostEqual(complement["no_taker"]["edge_per_contract"], (5 * (1 - 0.59) + 5 * (0 - 0.39)) / 10)
        self.assertEqual(complement["yes_taker"]["events"], 1)       # the unsettled race is left out
        self.assertAlmostEqual(complement["yes_taker"]["low"], complement["yes_taker"]["high"])
        self.assertAlmostEqual(edge[tf.NO_COMPLEMENT]["yes_taker"]["edge_per_contract"], (4 * 0.50 + 2 * (0.40 - 1)) / 6)
        self.assertNotIn(tf.COMBO, edge)

    def test_interval_resamples_whole_events(self):
        markets = {f"G-{n}-A": tf.Market(f"G-{n}", float(n % 2)) for n in range(40)}
        prints = [trade(f"G-{n}-A", True, 10, 0.52) for n in range(40)]
        first = tf.settlement_edge(prints, markets, lambda item: "games", resamples=400, seed=7)["games"]["yes_taker"]
        again = tf.settlement_edge(prints, markets, lambda item: "games", resamples=400, seed=7)["games"]["yes_taker"]
        self.assertEqual(first, again)
        self.assertAlmostEqual(first["edge_per_contract"], 0.02)
        self.assertLess(first["low"], 0.02 - 0.08)
        self.assertGreater(first["high"], 0.02 + 0.08)


class FakeReader:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        answer = self.pages[len(self.calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


def raw(trade_id, ticker="GAME-1-A", side="yes", **extra):
    return {"trade_id": trade_id, "ticker": ticker, "taker_outcome_side": side, "count_fp": "10.00", "yes_price_dollars": "0.6100",
            "created_time": "2026-12-10T14:00:00.500000Z", **extra}


class SamplingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)

    def rows(self, name):
        with open(self.path / name, newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    def write(self, name, fields, rows):
        with open(self.path / name, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(fields)
            writer.writerows(rows)

    def test_sample_deduplicates_and_records_failures(self):
        older = {"trade_id": "t3", "ticker": "UPDOWN-1", "taker_side": "no", "count_fp": "2.00", "yes_price_dollars": "0.4900",
                 "created_time": "2026-12-10T13:00:00Z"}
        reader = FakeReader([{"trades": [raw("t1"), raw("t2", "GAME-1-B")]}, tf.FlowError("refused"),
                             {"trades": [raw("t2", "GAME-1-B"), older]}, {"trades": [{"trade_id": "broken"}]}])
        meta = tf.sample_tape(reader, self.path, hours=2, per_hour=2, seed=5, now=1_800_000_000)
        self.assertEqual((meta["slots"], meta["rows"], len(meta["failures"])), (4, 3, 2))
        self.assertEqual([row["trade_id"] for row in self.rows("trades.csv")], ["t1", "t2", "t3"])
        self.assertEqual(self.rows("trades.csv")[2]["taker_side"], "no")      # older payloads name the side differently
        self.assertTrue(all(path == "/markets/trades" and params["limit"] == 1000 for path, params in reader.calls))
        self.assertTrue(all(1_800_000_000 - 2 * 3600 <= params["max_ts"] < 1_800_000_000 for _, params in reader.calls))
        self.assertEqual(json.loads((self.path / "sample_meta.json").read_text())["seed"], 5)
        self.assertEqual(len(tf.read_prints(self.path / "trades.csv")), 3)
        with self.assertRaises(tf.FlowError):
            tf.sample_tape(reader, self.path, hours=0)

    def test_lookups_write_markets_and_events(self):
        self.write("trades.csv", tf._TRADE_FIELDS, [
            (1, "2026-12-10T14:00:00Z", "GAME-1-A", "yes", "10", "0.61", "a"),
            (1, "2026-12-10T14:00:01Z", "GAME-1-B", "yes", "10", "0.41", "b"),
            (1, "2026-12-10T14:00:01Z", "GAME-2-A", "no", "10", "0.50", "c"),
            (1, "2026-12-10T14:00:02Z", "KXMVEPARLAY-1", "yes", "100", "0.05", "d"),
            (1, "2026-12-10T14:00:02Z", "QUIET-1", "yes", "1", "0.50", "e"),
        ])
        reader = FakeReader([{"markets": [
            {"ticker": "GAME-1-A", "event_ticker": "GAME-1", "status": "finalized", "result": "yes", "settlement_value_dollars": "1.0000"},
            {"ticker": "GAME-1-B", "event_ticker": "GAME-1", "status": "finalized", "result": "no", "settlement_value_dollars": "0.0000"},
            {"ticker": "GAME-2-A", "event_ticker": "GAME-2", "status": "active", "result": "", "settlement_value_dollars": None},
            {"ticker": "QUIET-1", "event_ticker": "QUIET-1", "status": "active", "result": ""},
        ]}])
        found = tf.lookup_markets(reader, self.path)
        self.assertEqual((found["tickers"], found["failures"]), (4, []))        # the combo ticker is not looked up
        self.assertNotIn("KXMVEPARLAY-1", reader.calls[0][1]["tickers"])
        markets = tf.read_markets(self.path / "markets.csv")
        self.assertEqual(markets["GAME-1-A"], tf.Market("GAME-1", 1.0))
        self.assertIsNone(markets["GAME-2-A"].settlement)

        first = {"events": [{"event_ticker": "GAME-1", "series_ticker": "GAME", "mutually_exclusive": True, "markets": [{}, {}]},
                            {"event_ticker": "GAME-9", "series_ticker": "GAME", "mutually_exclusive": True, "markets": [{}, {}]}], "cursor": "next"}
        reader = FakeReader([{"events": first["events"][:1]}, first, {"events": [], "cursor": ""}])
        found = tf.lookup_events(reader, self.path, min_prints=2, since=123)
        self.assertEqual(found["series"], 1)                                   # QUIET has too few prints to look up
        self.assertEqual(found["events_not_found"], {"GAME": 1})                # GAME-2 was not on any page
        self.assertEqual([params["limit"] for _, params in reader.calls], [3, 200, 200])     # probe, then pages
        self.assertTrue(all(params["with_nested_markets"] == "true" and params["min_close_ts"] == 123 for _, params in reader.calls))
        self.assertEqual(reader.calls[2][1]["cursor"], "next")
        self.assertEqual(tf.read_events(self.path / "events.csv"), {"GAME-1": tf.Event("GAME", True, 2)})
        self.assertEqual(self.rows("events.csv")[0]["count_source"], "event")

    def test_series_with_many_markets_per_event_are_read_without_nesting(self):
        self.write("trades.csv", tf._TRADE_FIELDS, [(1, "2026-12-10T14:00:00Z", f"RANGE-1-B{n}", "yes", "1", "0.02", f"r{n}") for n in range(3)]
                   + [(1, "2026-12-10T14:00:00Z", "LOST-1", "yes", "1", "0.50", f"l{n}") for n in range(3)])
        self.write("markets.csv", tf._MARKET_FIELDS, [(f"RANGE-1-B{n}", "RANGE-1", "active", "", "") for n in range(3)]
                   + [("LOST-1", "LOST-1", "active", "", "")])
        probe = {"events": [{"event_ticker": "RANGE-2", "mutually_exclusive": True, "markets": [{}] * 300}]}
        page = {"events": [{"event_ticker": "RANGE-2", "mutually_exclusive": True}, {"event_ticker": "RANGE-1", "mutually_exclusive": True}]}
        reader = FakeReader([probe, page, tf.FlowError("refused")])
        found = tf.lookup_events(reader, self.path, min_prints=3)
        self.assertEqual(reader.calls[1][1]["with_nested_markets"], "false")
        self.assertEqual(self.rows("events.csv"), [{"event_ticker": "RANGE-1", "series_ticker": "RANGE", "mutually_exclusive": "True",
                                                    "market_count": "300", "count_source": "series_probe"}])
        self.assertEqual(found["failures"], [{"series": "LOST", "error": "FlowError"}])
        self.assertEqual(found["events_not_found"], {"LOST": 1})

    def test_report_reads_a_saved_sample(self):
        self.write("trades.csv", tf._TRADE_FIELDS, [
            (1, "2026-12-10T14:00:00Z", "GAME-1-A", "yes", "10", "0.61", "a"),
            (1, "2026-12-10T14:00:02Z", "GAME-1-B", "yes", "10", "0.41", "b"),
            (1, "2026-12-10T14:00:02Z", "UPDOWN-1", "no", "4", "0.49", "c"),
            (1, "2026-12-10T14:00:02Z", "KXMVEPARLAY-1", "yes", "100", "0.05", "d"),
        ])
        self.write("markets.csv", tf._MARKET_FIELDS, [("GAME-1-A", "GAME-1", "finalized", "yes", "1.0000"),
                                                      ("GAME-1-B", "GAME-1", "finalized", "no", "0.0000"),
                                                      ("UPDOWN-1", "UPDOWN-1", "active", "", "")])
        self.write("events.csv", tf._EVENT_FIELDS, [("GAME-1", "GAME", True, 2), ("UPDOWN-1", "UPDOWN", True, 1)])
        result = tf.report(self.path, resamples=20)
        self.assertEqual((result["prints"], result["sampled_instants"]), (4, 1))
        self.assertAlmostEqual(result["by_structure"][tf.COMPLEMENT]["yes_share_prints"], 1.0)
        self.assertAlmostEqual(result["by_structure"][tf.NO_COMPLEMENT]["yes_share_prints"], 0.0)
        self.assertEqual(result["by_series"]["GAME"]["structure"], tf.COMPLEMENT)
        self.assertEqual(result["complement_by_event_size"]["two_markets"]["prints"], 2)
        self.assertAlmostEqual(result["pair_margins"]["yes_pair"]["median"], 0.02)
        self.assertAlmostEqual(result["settlement_edge"][tf.COMPLEMENT]["yes_taker"]["edge_per_contract"], 0.01)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(tf.main(["report", str(self.path), "--resamples", "20"]), 0)
        self.assertEqual(json.loads(output.getvalue())["prints"], 4)

    def test_malformed_saved_files_are_refused(self):
        self.write("trades.csv", ("ticker",), [("GAME-1-A",)])
        with self.assertRaises(tf.FlowError):
            tf.read_prints(self.path / "trades.csv")
        for bad in ((1, "2026-12-10T14:00:00Z", "GAME-1-A", "maybe", "10", "0.61", "a"),
                    (1, "2026-12-10T14:00:00Z", "GAME-1-A", "yes", "0", "0.61", "a"),
                    (1, "2026-12-10T14:00:00Z", "GAME-1-A", "yes", "10", "1.61", "a"),
                    (1, "not a time", "GAME-1-A", "yes", "10", "0.61", "a")):
            self.write("trades.csv", tf._TRADE_FIELDS, [bad])
            with self.assertRaises(tf.FlowError):
                tf.read_prints(self.path / "trades.csv")
        self.write("markets.csv", tf._MARKET_FIELDS, [("GAME-1-A", "GAME-1", "finalized", "yes", "2.0")])
        with self.assertRaises(tf.FlowError):
            tf.read_markets(self.path / "markets.csv")
        self.write("events.csv", tf._EVENT_FIELDS, [("GAME-1", "GAME", "yes", "two")])
        with self.assertRaises(tf.FlowError):
            tf.read_events(self.path / "events.csv")


class Response:
    def __init__(self, payload, headers=None):
        self.payload, self.headers = payload, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


class PublicReaderTests(unittest.TestCase):
    def reader(self, answers):
        self.requests, self.sleeps = [], []

        def opener(request, timeout):
            self.requests.append(request)
            answer = answers[len(self.requests) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        return tf.PublicReader(opener=opener, sleep=self.sleeps.append)

    def test_waits_out_rate_limits_and_sends_no_credentials(self):
        limited = HTTPError("https://example.invalid", 429, "Too Many Requests", {"x-ratelimit-reset": "4"}, None)
        reader = self.reader([limited, Response({"trades": []}, {"x-ratelimit-remaining": "500", "x-ratelimit-cost": "50"})])
        self.assertEqual(reader.get("/markets/trades", {"limit": 1000, "cursor": None}), {"trades": []})
        self.assertEqual(self.sleeps, [4.5, 0.25])
        url = self.requests[0].full_url
        self.assertTrue(url.startswith(tf.KALSHI + "/markets/trades?limit=1000"))
        self.assertNotIn("cursor", url)
        headers = {name.lower() for name, _ in self.requests[0].header_items()}
        self.assertFalse(headers & {"authorization", "cookie", "kalshi-access-key", "kalshi-access-signature"})

    def test_slows_down_before_the_budget_runs_out(self):
        reader = self.reader([Response({}, {"x-ratelimit-remaining": "60", "x-ratelimit-cost": "50", "x-ratelimit-reset": "7"})])
        reader.get("/markets")
        self.assertEqual(self.sleeps, [7.3])

    def test_refusals_are_not_retried_and_outages_give_up(self):
        reader = self.reader([HTTPError("https://example.invalid", 404, "Not Found", {}, None)])
        with self.assertRaises(tf.FlowError):
            reader.get("/series/NONE")
        self.assertEqual(len(self.requests), 1)
        reader = self.reader([HTTPError("https://example.invalid", 503, "Unavailable", {}, None)] * 6)
        with self.assertRaises(tf.FlowError):
            reader.get("/markets")
        self.assertEqual(len(self.requests), 6)
        self.assertEqual(self.sleeps, [2.0, 3.0, 4.0, 5.0, 6.0, 7.0])       # each wait a second longer

    def test_waits_are_bounded_and_have_defaults(self):
        error = lambda code, headers: HTTPError("https://example.invalid", code, "No", headers, None)  # noqa: E731
        # A stated reset far away is not waited out in one go; without one the wait is three seconds; 500 is an outage too.
        reader = self.reader([error(429, {"x-ratelimit-reset": "100"}), error(429, {}), error(500, {}), Response({"ok": 1}, {})])
        self.assertEqual(reader.get("/markets"), {"ok": 1})
        self.assertEqual(self.sleeps, [30.0, 3.5, 4.0, 0.25])

    def test_an_answer_that_is_not_json_is_asked_for_again(self):
        class Page(Response):
            def read(self):
                return b"<html>maintenance</html>"

        reader = self.reader([Page({}), Response({"ok": 1}, {})])
        self.assertEqual(reader.get("/markets"), {"ok": 1})
        self.assertEqual(self.sleeps, [2.0, 0.25])

    def test_answers_cut_off_while_they_are_read_are_retried(self):
        class Torn(Response):
            def __init__(self, error):
                super().__init__({}, {})
                self.error = error

            def read(self):
                raise self.error

        failures = [Torn(ConnectionResetError(104, "reset")), Torn(IncompleteRead(b"{", 10)), RemoteDisconnected("closed"),
                    URLError("unreachable"), TimeoutError("timed out")]
        reader = self.reader(failures + [Response({"markets": [1]}, {})])
        self.assertEqual(reader.get("/markets"), {"markets": [1]})
        self.assertEqual(self.sleeps, [2.0, 3.0, 4.0, 5.0, 6.0, 0.25])
        reader = self.reader([Torn(ConnectionResetError(104, "reset"))] * 6)
        with self.assertRaises(tf.FlowError):
            reader.get("/markets")
        self.assertEqual(len(self.requests), 6)

    def test_a_request_that_cannot_be_sent_is_not_asked_again(self):
        reader = self.reader([InvalidURL("URL can't contain control characters")] * 6)
        with self.assertRaises(InvalidURL):
            reader.get("/markets")
        self.assertEqual((len(self.requests), self.sleeps), (1, []))


if __name__ == "__main__":
    unittest.main()
