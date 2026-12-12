"""Offline checks of the 15-minute window recorder (a fake venue, a fake clock, no network)."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from functools import partial
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import signal
import sys
import tempfile
from unittest import TestCase, mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from kalshiquant.capture import PRODUCTION_URL, read_capture  # noqa: E402
from kalshiquant.market_data import MarketDataError  # noqa: E402
import window_capture  # noqa: E402
from window_capture import (  # noqa: E402
    STATS, PacedClient, WindowCaptureError, find_markets, open_market, outcomes, record, record_window,
)

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start=T0):
        self.now, self.sleeps = start, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 6))
        self.now += timedelta(seconds=seconds)

    def monotonic(self):
        return self.now.timestamp()


class Response:
    def __init__(self, payload, headers=None):
        self.body, self.headers = json.dumps(payload).encode(), headers or {}

    def read(self, limit=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def refusal(code, headers=None):
    return HTTPError("https://example.invalid", code, "refused", headers or {}, None)


class Venue:
    """Answers by path. ``queue`` holds answers given first, in order, to requests of a kind.

    ``hook(kind, query)``, when given, may answer a request before the queue; ``headers(kind)``
    gives the rate headers of the ordinary answers.
    """

    def __init__(self, clock=None, step=0.0, listing=None, results=None, hook=None, headers=None):
        self.clock, self.step = clock, step
        self.listing = listing or (lambda series, now: [])
        self.results = results or {}
        self.hook, self.headers = hook, headers or (lambda kind: {})
        self.queue, self.paths = [], []

    def __call__(self, request, timeout):
        parsed = urlparse(request.full_url)
        path = parsed.path.split("/trade-api/v2", 1)[1]
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        self.paths.append(path)
        if self.clock:
            self.clock.now += timedelta(seconds=self.step)
        kind = "trades" if path == "/markets/trades" else "listing" if path == "/markets" else (
            "orderbook" if path.endswith("/orderbook") else "market")
        answer = self.hook(kind, query) if self.hook else None
        if answer is None and self.queue and self.queue[0][0] == kind:
            answer = self.queue.pop(0)[1]
        if isinstance(answer, BaseException):
            raise answer
        if answer is not None:
            return answer
        now = self.clock() if self.clock else T0
        headers = self.headers(kind)
        if kind == "listing":
            return Response({"markets": self.listing(query["series_ticker"], now), "cursor": ""}, headers)
        if kind == "trades":
            return Response({"trades": [], "cursor": ""}, headers)
        ticker = path.split("/")[2]
        if kind == "orderbook":
            return Response({"orderbook_fp": {"yes_dollars": [["0.4700", "30.00"], ["0.4800", "12.00"]],
                                              "no_dollars": [["0.5000", "8.00"]]}}, headers)
        return Response({"market": {"ticker": ticker, "status": self.results.get(ticker, {}).get("status", "active"),
                                    "result": self.results.get(ticker, {}).get("result", ""),
                                    "close_time": (T0 + timedelta(hours=1)).isoformat()}}, headers)


def client_for(venue, clock=None, **options):
    clock = clock or Clock()
    return PacedClient(opener=venue, sleep=clock.sleep, clock=clock.monotonic, **options), clock


def run_main(argv, client, clock):
    """``main`` with the fake client and clock in place of the real ones; gives (status, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    fake = partial(record, client=client, now=clock, sleep=clock.sleep)
    with mock.patch.object(window_capture, "record", fake), redirect_stdout(out), redirect_stderr(err):
        code = window_capture.main(argv)
    return code, out.getvalue(), err.getvalue()


def journal_of(directory):
    return [json.loads(line) for line in (Path(directory) / "windows.jsonl").read_text().splitlines()]


def every_boundary(series, now):
    """A listing that shows the market of the window in progress, named after its close."""
    close = window_capture._next_boundary(now)
    return [listed(f"{series}-{close:%H%M}", close)]


class PacedClientTest(TestCase):
    def test_refusal_inside_a_snapshot_asks_for_the_whole_snapshot_again(self):
        venue = Venue()
        venue.queue = [("orderbook", refusal(429, {"x-ratelimit-reset": "2"}))]
        client, clock = client_for(venue)
        snapshot = client.snapshot("KXBTC15M-A")
        self.assertEqual(venue.paths, ["/markets/KXBTC15M-A", "/markets/KXBTC15M-A/orderbook"] * 2)
        self.assertEqual(clock.sleeps, [0.5])           # half a second after a first refusal
        self.assertEqual(snapshot["normalized"], {"yes_bid": "0.4800", "yes_ask": "0.5000", "yes_spread": "0.0200"})
        self.assertEqual((client.stats["refused"], client.stats["retries"], client.stats["requests"]), (1, 1, 4))

    def test_a_trade_page_is_asked_again_alone(self):
        venue = Venue()
        venue.queue = [("trades", refusal(429, {"x-ratelimit-reset": "1.5", "x-ratelimit-remaining": "20"}))]
        client, clock = client_for(venue)
        self.assertEqual(client.trades("KXBTC15M-A", min_ts=1, max_ts=2), [])
        self.assertEqual(venue.paths, ["/markets/trades"] * 2)
        # Half a second refills 100 units, more than the 70 a trade page plans for: no second wait.
        self.assertEqual(clock.sleeps, [0.5])

    def test_waits_before_a_request_when_the_reported_budget_is_short(self):
        venue = Venue()
        venue.queue = [("orderbook", Response({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}},
                                              {"x-ratelimit-remaining": "30", "x-ratelimit-cost": "10"}))]
        client, clock = client_for(venue)
        client._get("/markets/KXBTC15M-A/orderbook")
        client.trades("KXBTC15M-A", min_ts=1, max_ts=2)
        self.assertEqual(clock.sleeps, [0.2])          # (50 + 20 - 30) / 200 units a second
        self.assertEqual(client.stats["cost"], 10)
        self.assertEqual(client.stats["lowest_remaining"], 30)

    def test_a_cost_without_a_balance_is_charged_to_the_estimate(self):
        venue = Venue()
        venue.queue = [("orderbook", Response({}, {"x-ratelimit-remaining": "100", "x-ratelimit-cost": "10"})),
                       ("orderbook", Response({}, {"x-ratelimit-cost": "10"}))]
        client, _ = client_for(venue)
        client._get("/markets/A/orderbook")
        client._get("/markets/A/orderbook")
        self.assertEqual(client.remaining, 90)

    def test_other_refusals_are_not_asked_again(self):
        venue = Venue()
        venue.queue = [("market", refusal(404))]
        client, clock = client_for(venue)
        with self.assertRaisesRegex(MarketDataError, "HTTP 404"):
            client.snapshot("KXBTC15M-A")
        self.assertEqual((venue.paths, clock.sleeps), (["/markets/KXBTC15M-A"], []))

    def test_server_errors_and_cut_off_reads_are_asked_again(self):
        venue = Venue()
        venue.queue = [("trades", refusal(503)), ("trades", IncompleteRead(b"{"))]
        client, clock = client_for(venue)
        self.assertEqual(client.trades("KXBTC15M-A", min_ts=1, max_ts=2), [])
        self.assertEqual(clock.sleeps, [2.0, 3.0])
        self.assertEqual((client.stats["transient"], client.stats["refused"]), (2, 0))

    def test_refusals_back_off_up_to_half_a_second_past_the_reset_time(self):
        venue = Venue()
        venue.queue = [("market", refusal(429, {"x-ratelimit-reset": "1.2"}))] * 4
        client, clock = client_for(venue, tries=5)
        client.snapshot("KXBTC15M-A")
        self.assertEqual(clock.sleeps, [0.5, 1.0, 1.7, 1.7])

    def test_rate_headers_that_are_not_finite_numbers_are_ignored(self):
        venue = Venue()
        venue.queue = [("trades", refusal(429, {"x-ratelimit-reset": "nan", "x-ratelimit-remaining": "-inf",
                                                "x-ratelimit-cost": "nan", "x-ratelimit-limit": "inf"}))]
        client, clock = client_for(venue)
        self.assertEqual(client.trades("KXBTC15M-A", min_ts=1, max_ts=2), [])
        # A NaN pause would reach sleep(), which raises; the default reset of three seconds applies instead.
        self.assertEqual(clock.sleeps, [0.5])
        self.assertEqual((client.limit, client.remaining, client.stats["lowest_remaining"], client.stats["cost"]),
                         (600.0, None, None, 0))
        self.assertEqual([PacedClient.backoff({"x-ratelimit-reset": text}, 3) for text in ("nan", "inf", "-inf")],
                         [3.5] * 3)

    def test_gives_up_after_its_tries(self):
        venue = Venue()
        venue.queue = [("trades", refusal(429, {"x-ratelimit-reset": "0"}))] * 3
        client, clock = client_for(venue, tries=3)
        with self.assertRaisesRegex(MarketDataError, "kept failing"):
            client.trades("KXBTC15M-A", min_ts=1, max_ts=2)
        self.assertEqual((len(venue.paths), clock.sleeps, client.stats["failures"]), (3, [0.5, 0.5], 1))

    def test_options_are_checked(self):
        with self.assertRaises(WindowCaptureError):
            PacedClient(rate=0)
        with self.assertRaises(WindowCaptureError):
            PacedClient(tries=0)


def listed(ticker, close, status="active"):
    return {"ticker": ticker, "status": status, "close_time": close.isoformat()}


class WindowTest(TestCase):
    def test_open_market_picks_the_current_window(self):
        markets = [listed("KXETH15M-X", T0 + timedelta(minutes=5)), listed("KXBTC15M-OLD", T0 + timedelta(seconds=30)),
                   listed("KXBTC15M-SHUT", T0 + timedelta(minutes=5), "closed"),
                   listed("KXBTC15M-LATER", T0 + timedelta(minutes=25)), listed("KXBTC15M-NOW", T0 + timedelta(minutes=10)),
                   {"ticker": "KXBTC15M-BAD", "status": "active", "close_time": "soon"}]
        client, _ = client_for(Venue(listing=lambda series, now: markets))
        self.assertEqual(open_market(client, "KXBTC15M", T0, 60), ("KXBTC15M-NOW", T0 + timedelta(minutes=10)))
        self.assertIsNone(open_market(client, "KXSOL15M", T0, 60))

    def test_a_series_missing_from_the_listing_is_looked_up_again(self):
        calls = []

        def listing(series, now):
            calls.append(series)
            if series == "KXSOL15M" and calls.count(series) == 1:
                return []
            return [listed(series + "-W", T0 + timedelta(minutes=10))]

        clock = Clock()
        client, _ = client_for(Venue(listing=listing), clock)
        markets, missing = find_markets(client, ("KXBTC15M", "KXETH15M", "KXSOL15M"), 60, now=clock, sleep=clock.sleep)
        self.assertEqual([ticker for ticker, _ in markets], ["KXBTC15M-W", "KXETH15M-W", "KXSOL15M-W"])
        self.assertEqual((missing, clock.sleeps, calls.count("KXBTC15M")), ([], [5.0], 1))

    def test_a_window_on_schedule_gives_complete_captures(self):
        clock = Clock()
        venue = Venue(clock, step=0.1)
        client, _ = client_for(venue, clock)
        markets = [("KXBTC15M-A", T0 + timedelta(seconds=65)), ("KXETH15M-A", T0 + timedelta(seconds=65))]
        with tempfile.TemporaryDirectory() as directory:
            window = record_window(client, markets, Path(directory), period=10, stop_before=20, now=clock,
                                   sleep=clock.sleep)
            self.assertEqual((window["rounds_requested"], window["rounds_done"]), (5, 5))
            self.assertFalse(window["planned_stop"] or window["user_interrupt"])
            self.assertAlmostEqual(window["busy_seconds_per_round"], 0.6)
            for capture in window["captures"]:
                self.assertEqual((capture["succeeded"], capture["failed"], capture["complete"]), (5, 0, True))
                self.assertEqual(sum(event["type"] == "market_frame" for event in read_capture(Path(capture["path"]))), 5)
        # Rounds start every ten seconds; the last starts no later than 20 seconds before the close.
        self.assertEqual([round(pause, 1) for pause in clock.sleeps], [9.4] * 4)

    def test_slow_rounds_stop_at_the_stop_time_as_planned(self):
        clock = Clock()
        client, _ = client_for(Venue(clock, step=8.0), clock)
        markets = [("KXBTC15M-A", T0 + timedelta(seconds=120)), ("KXETH15M-A", T0 + timedelta(seconds=120))]
        with tempfile.TemporaryDirectory() as directory:
            window = record_window(client, markets, Path(directory), period=10, stop_before=20, now=clock,
                                   sleep=clock.sleep)
            self.assertEqual((window["rounds_requested"], window["rounds_done"]), (11, 3))
            self.assertTrue(window["planned_stop"])
            self.assertFalse(window["user_interrupt"])
            self.assertEqual(window["busy_seconds_per_round"], 48)
            for capture in window["captures"]:
                self.assertEqual((capture["succeeded"], capture["reason"], capture["complete"]), (3, "interrupted", False))
                list(read_capture(Path(capture["path"])))

    def test_a_real_interrupt_is_told_from_the_planned_stop(self):
        clock = Clock()
        venue = Venue(clock, step=0.1, listing=lambda series, now: [listed(series + "-A", T0 + timedelta(seconds=100))])
        venue.queue = [("market", Response({"market": {"ticker": "KXBTC15M-A", "status": "active"}})),
                       ("orderbook", Response({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}})),
                       ("trades", Response({"trades": [], "cursor": ""})),
                       ("market", KeyboardInterrupt())]
        client, _ = client_for(venue, clock)
        with tempfile.TemporaryDirectory() as directory:
            result = record(Path(directory), series=("KXBTC15M",), windows=3, period=10, client=client, now=clock,
                            sleep=clock.sleep)
            journal = journal_of(directory)
        self.assertEqual((result["recorded"], result["interrupted"]), (1, True))
        self.assertEqual((journal[0]["user_interrupt"], journal[0]["planned_stop"]), (True, False))

    def test_a_ctrl_c_in_the_schedule_sleep_counts_only_the_rounds_done(self):
        clock = Clock()
        client, _ = client_for(Venue(clock, step=0.1), clock)

        def sleep(seconds):
            if len(clock.sleeps) == 2:          # half-way through the third pause between rounds
                clock.now += timedelta(seconds=seconds / 2)
                raise KeyboardInterrupt
            clock.sleep(seconds)

        markets = [("KXBTC15M-A", T0 + timedelta(seconds=300)), ("KXETH15M-A", T0 + timedelta(seconds=300))]
        with tempfile.TemporaryDirectory() as directory:
            window = record_window(client, markets, Path(directory), period=5, stop_before=20, now=clock, sleep=sleep)
        self.assertTrue(window["user_interrupt"])
        self.assertEqual([(c["succeeded"], c["failed"]) for c in window["captures"]], [(3, 0), (3, 0)])
        # Three rounds of six requests of 0.1 s each; the sleep is neither a round nor busy time.
        self.assertEqual(window["rounds_done"], 3)
        self.assertAlmostEqual(window["busy_seconds_per_round"], 0.6)

    def test_a_ctrl_c_inside_a_request_does_not_count_the_round_it_cut_short(self):
        clock = Clock()
        asked = []

        def hook(kind, query):
            if kind == "market":
                asked.append(clock())
                if len(asked) == 5:         # the first market of the third round
                    return KeyboardInterrupt()
            return None

        client, _ = client_for(Venue(clock, step=0.1, hook=hook), clock)
        markets = [("KXBTC15M-A", T0 + timedelta(seconds=300)), ("KXETH15M-A", T0 + timedelta(seconds=300))]
        with tempfile.TemporaryDirectory() as directory:
            window = record_window(client, markets, Path(directory), period=5, stop_before=20, now=clock,
                                   sleep=clock.sleep)
        self.assertTrue(window["user_interrupt"])
        self.assertEqual([(c["succeeded"], c["failed"]) for c in window["captures"]], [(2, 0), (2, 0)])
        # Two whole rounds of six requests of 0.1 s each; the round cut short is neither a round nor busy time.
        self.assertEqual(window["rounds_done"], 2)
        self.assertAlmostEqual(window["busy_seconds_per_round"], 0.6)

    def test_window_arguments_are_checked(self):
        client, clock = client_for(Venue())
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(WindowCaptureError):
                record_window(client, [], Path(directory), period=10, stop_before=20, now=clock)
            with self.assertRaises(WindowCaptureError):
                record_window(client, [("A", T0 + timedelta(seconds=10))], Path(directory), period=10, stop_before=20,
                              now=clock)
            for margin in (float("nan"), float("inf")):
                with self.assertRaises(WindowCaptureError):
                    record_window(client, [("A", T0 + timedelta(minutes=10))], Path(directory), period=10,
                                  stop_before=margin, now=clock)
            with self.assertRaises(WindowCaptureError):
                record(Path(directory), windows=0, client=client)


class RecordTest(TestCase):
    def test_consecutive_windows_are_recorded_journaled_and_settled(self):
        clock = Clock()

        def listing(series, now):
            if now < T0 + timedelta(seconds=100):
                return [listed(series + "-A", T0 + timedelta(seconds=100))]
            return [listed(series + "-A", T0 + timedelta(seconds=100)), listed(series + "-B", T0 + timedelta(seconds=200))]

        venue = Venue(clock, step=0.1, listing=listing)
        client, _ = client_for(venue, clock)
        with tempfile.TemporaryDirectory() as directory:
            result = record(Path(directory), series=("KXBTC15M", "KXETH15M"), windows=2, period=10, client=client,
                            now=clock, sleep=clock.sleep)
            journal = journal_of(directory)
            venue.results = {"KXBTC15M-A": {"status": "finalized", "result": "yes"},
                             "KXETH15M-A": {"status": "finalized", "result": "no"}}
            settled = outcomes(Path(directory), client=client, now=clock)
            written = json.loads((Path(directory) / "outcomes.json").read_text())
        self.assertEqual((result["recorded"], result["skipped"], result["captures"], result["complete"]), (2, 0, 4, 4))
        self.assertEqual([[c["ticker"] for c in window["captures"]] for window in journal],
                         [["KXBTC15M-A", "KXETH15M-A"], ["KXBTC15M-B", "KXETH15M-B"]])
        self.assertEqual([window["skipped"] for window in journal], [False, False])
        # The two listings take 0.2 s of the fake clock, so each window has 8 starts of a round.
        self.assertEqual([window["rounds_requested"] for window in journal], [8, 8])
        # Eight rounds of three requests for each of two markets, and the window's two listings.
        self.assertEqual(journal[0]["requests"]["requests"], 8 * 6 + 2)
        self.assertEqual((settled["markets"], settled["settled"], settled["failures"]), (4, 2, 0))
        self.assertEqual(written["markets"]["KXETH15M-A"]["result"], "no")
        self.assertIsNone(written["markets"]["KXBTC15M-B"]["result"])
        self.assertEqual(client.base_url, PRODUCTION_URL)

    def test_a_start_just_before_a_close_waits_for_the_next_window_before_looking(self):
        boundary = T0 + timedelta(minutes=15)
        clock = Clock(boundary - timedelta(seconds=14.5))

        def listing(series, now):
            markets = [listed(series + "-OLD", boundary)]
            # The next window's markets appear after the close, Bitcoin and Ether five seconds late.
            if now >= boundary + timedelta(seconds=0 if series == "KXSOL15M" else 5):
                markets.append(listed(series + "-NEW", boundary + timedelta(minutes=2)))
            return markets

        client, _ = client_for(Venue(clock, step=0.1, listing=listing), clock)
        with tempfile.TemporaryDirectory() as directory:
            record(Path(directory), windows=1, period=10, client=client, now=clock, sleep=clock.sleep)
            journal = [json.loads(line) for line in (Path(directory) / "windows.jsonl").read_text().splitlines()]
        # Without the wait the fourth lookup, at 12:15:01.4, would find Solana alone and the window would start.
        self.assertEqual(clock.sleeps[:2], [17.5, 5.0])
        self.assertEqual([c["ticker"] for c in journal[0]["captures"]], ["KXBTC15M-NEW", "KXETH15M-NEW", "KXSOL15M-NEW"])
        self.assertEqual(journal[0]["series_missing"], [])

    def test_no_open_market_anywhere_ends_the_run_on_the_eighth_window(self):
        clock = Clock()
        venue = Venue(clock)
        client, _ = client_for(venue, clock)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(WindowCaptureError, "eight consecutive windows"):
                record(Path(directory), series=("KXBTC15M",), windows=10, client=client, now=clock, sleep=clock.sleep)
            journal = journal_of(directory)
        self.assertEqual([window["close_time"] for window in journal],
                         [(T0 + timedelta(minutes=15 * k)).isoformat() for k in range(1, 9)])
        self.assertTrue(all(window["skipped"] for window in journal))
        self.assertEqual(venue.paths.count("/markets"), 8 * 4)

    def test_a_window_with_no_market_is_journaled_as_skipped_and_counted(self):
        first = T0 + timedelta(minutes=15)
        clock = Clock()

        def listing(series, now):
            return [] if window_capture._next_boundary(now) == first else every_boundary(series, now)

        client, _ = client_for(Venue(clock, step=0.1, listing=listing), clock)
        with tempfile.TemporaryDirectory() as directory:
            code, out, _ = run_main(["record", directory, "--series", "KXBTC15M", "--windows", "2", "--period", "24"],
                                    client, clock)
            journal = journal_of(directory)
        shown = [json.loads(line) for line in out.splitlines()]
        closes = [(first.isoformat(), True), ((first + timedelta(minutes=15)).isoformat(), False)]
        self.assertEqual(code, 0)
        self.assertEqual([(window["close_time"], window["skipped"]) for window in journal], closes)
        keys = ("captures", "planned_stop", "user_interrupt", "series_missing")
        self.assertEqual({key: journal[0][key] for key in keys},
                         {"captures": [], "planned_stop": False, "user_interrupt": False,
                          "series_missing": [{"series": "KXBTC15M", "reason": "no open market with time left"}]})
        self.assertEqual(journal[0]["requests"]["requests"], 4)      # four listings, five seconds apart
        self.assertEqual([(line["close"], line["skipped"]) for line in shown[:2]], closes)
        self.assertEqual((shown[2]["recorded"], shown[2]["skipped"]), (1, 1))
        # Two windows attempted from 12:00 end with the one that closes at 12:30, not 12:45.
        self.assertLess(clock(), first + timedelta(minutes=15))

    def test_markets_found_too_late_or_in_another_window_skip_the_window(self):
        boundary = T0 + timedelta(minutes=15)
        reasons = [("KXBTC15M", "too little time left to record"),
                   ("KXETH15M", "closes after the window looked for"),
                   ("KXSOL15M", "too little time left to record")]

        def listing(series, now):
            if now < boundary:
                return [listed(series + "-OLD", boundary)]
            return [listed(series + "-NEW", boundary + timedelta(minutes=15))]

        # Only markets of the window looked for, closing 12:15, are recorded; Ether's closes at 12:30.
        for series in (window_capture.SERIES, ("KXBTC15M", "KXETH15M")):
            with self.subTest(series=series):
                clock, refused = Clock(boundary - timedelta(seconds=65)), []

                def hook(kind, query):
                    # Two give-ups of ten refusals each hold Ether's lookup until after the close.
                    if kind == "listing" and query["series_ticker"] == "KXETH15M" and len(refused) < 20:
                        refused.append(clock())
                        return refusal(429)
                    return None

                client, _ = client_for(Venue(clock, step=0.1, listing=listing, hook=hook), clock)
                with tempfile.TemporaryDirectory() as directory:
                    result = record(Path(directory), series=series, windows=2, period=24, client=client, now=clock,
                                    sleep=clock.sleep)
                    skipped, recorded = journal_of(directory)
                # Bitcoin (and Solana) were found for the window closing 12:15, Ether for the next one.
                self.assertEqual((skipped["close_time"], skipped["skipped"], skipped["captures"]),
                                 (boundary.isoformat(), True, []))
                self.assertEqual(sorted((entry["series"], entry["reason"]) for entry in skipped["series_missing"]),
                                 reasons[:len(series)])
                self.assertEqual(skipped["requests"]["refused"], 20)
                self.assertEqual([c["ticker"] for c in recorded["captures"]], [name + "-NEW" for name in series])
                self.assertEqual((result["recorded"], result["skipped"]), (1, 1))

    def test_lookups_that_run_past_the_close_skip_the_window_looked_for(self):
        boundary = T0 + timedelta(minutes=15)

        def listing(series, now):
            if now < boundary:
                return [listed(series + "-OLD", boundary)]
            return [listed(series + "-NEW", boundary + timedelta(minutes=15))]

        clock, refused = Clock(boundary - timedelta(seconds=65)), {}

        def hook(kind, query):
            # Ether's and Solana's lookups give up twice, until after the close; Bitcoin's is answered at once.
            name = query.get("series_ticker")
            if kind == "listing" and name in {"KXETH15M", "KXSOL15M"} and refused.get(name, 0) < 20:
                refused[name] = refused.get(name, 0) + 1
                return refusal(429)
            return None

        client, _ = client_for(Venue(clock, step=0.1, listing=listing, hook=hook), clock)
        with tempfile.TemporaryDirectory() as directory:
            result = record(Path(directory), windows=2, period=24, client=client, now=clock, sleep=clock.sleep)
            skipped, recorded = journal_of(directory)
        # Two of the three markets found belong to the next window. The window looked for is skipped and the
        # next one is attempted in its turn, so two windows end with the one that closes at 12:30.
        self.assertEqual((skipped["close_time"], skipped["skipped"], skipped["requests"]["refused"]),
                         (boundary.isoformat(), True, 40))
        self.assertEqual(sorted((entry["series"], entry["reason"]) for entry in skipped["series_missing"]),
                         [("KXBTC15M", "too little time left to record"),
                          ("KXETH15M", "closes after the window looked for"),
                          ("KXSOL15M", "closes after the window looked for")])
        self.assertEqual((recorded["close_time"], recorded["skipped"]),
                         ((boundary + timedelta(minutes=15)).isoformat(), False))
        self.assertEqual([c["ticker"] for c in recorded["captures"]],
                         [name + "-NEW" for name in window_capture.SERIES])
        self.assertEqual((result["recorded"], result["skipped"]), (1, 1))

    def test_a_window_that_goes_by_during_slow_lookups_is_journaled_as_skipped_and_counted(self):
        boundary = T0 + timedelta(minutes=15)
        clock = Clock()
        stalled = []

        def hook(kind, query):
            # The first lookup after the 12:15 close hangs until 12:44:03, when the market listed
            # closes too soon to record.
            if kind == "listing" and clock() > boundary and not stalled:
                stalled.append(clock())
                clock.now = boundary + timedelta(minutes=29, seconds=3)
            return None

        venue = Venue(clock, step=0.1, listing=every_boundary, hook=hook)
        client, _ = client_for(venue, clock)
        with tempfile.TemporaryDirectory() as directory:
            result = record(Path(directory), series=("KXBTC15M",), windows=3, period=10, client=client, now=clock,
                            sleep=clock.sleep)
            journal = journal_of(directory)
        closes = [boundary + timedelta(minutes=15 * k) for k in range(3)]
        self.assertEqual([(window["close_time"], window["skipped"]) for window in journal],
                         [(closes[0].isoformat(), False), (closes[1].isoformat(), True), (closes[2].isoformat(), True)])
        # 12:45 went by while the 12:30 lookups ran: its line says so and made no request.
        passed = journal[2]
        self.assertEqual(passed["series_missing"], [{"series": "KXBTC15M", "reason": window_capture.PASSED}])
        self.assertEqual((passed["requests"]["requests"], passed["lowest_remaining"]), (0, None))
        self.assertEqual((result["recorded"], result["skipped"]), (1, 2))
        # The three windows fix the end of the run: it does not go on to record the 13:00 window.
        self.assertLess(clock(), closes[2] + timedelta(minutes=1))
        self.assertEqual(venue.paths.count("/markets/KXBTC15M-1300"), 0)

    def test_windows_that_go_by_stop_being_journaled_once_the_count_is_reached(self):
        boundary = T0 + timedelta(minutes=15)
        clock = Clock()
        stalled = []

        def hook(kind, query):
            # The first lookup after the 12:15 close, for the 12:30 window, hangs until 13:10, past that close and two more.
            if kind == "listing" and clock() > boundary and not stalled:
                stalled.append(clock())
                clock.now = boundary + timedelta(minutes=55)
            return None

        venue = Venue(clock, step=0.1, listing=every_boundary, hook=hook)
        client, _ = client_for(venue, clock)
        with tempfile.TemporaryDirectory() as directory:
            result = record(Path(directory), series=("KXBTC15M",), windows=3, period=10, client=client, now=clock,
                            sleep=clock.sleep)
            journal = journal_of(directory)
        # 12:30 is skipped, its lookups having run past the close, and 12:45, which went by during them,
        # fills the count: 13:00 went by too but gets no line.
        closes = [boundary + timedelta(minutes=15 * k) for k in range(3)]
        self.assertEqual([(window["close_time"], window["skipped"]) for window in journal],
                         [(closes[0].isoformat(), False), (closes[1].isoformat(), True), (closes[2].isoformat(), True)])
        self.assertEqual(journal[2]["series_missing"], [{"series": "KXBTC15M", "reason": window_capture.PASSED}])
        self.assertEqual((result["recorded"], result["skipped"]), (1, 2))
        self.assertEqual(venue.paths.count("/markets/KXBTC15M-1315"), 0)

    def test_eight_windows_without_a_market_end_the_run_even_when_lookups_hang(self):
        clock = Clock()

        def hook(kind, query):
            if kind == "listing":
                clock.now += timedelta(minutes=10)      # every listing hangs for ten minutes and finds nothing
            return None

        client, _ = client_for(Venue(clock, hook=hook), clock)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(WindowCaptureError, "eight consecutive windows"):
                record(Path(directory), series=("KXBTC15M",), windows=20, client=client, now=clock, sleep=clock.sleep)
            journal = journal_of(directory)
        # Every window gets a line, one after another, and the eighth ends the run.
        self.assertEqual([window["close_time"] for window in journal],
                         [(T0 + timedelta(minutes=15 * k)).isoformat() for k in range(1, 9)])
        self.assertTrue(all(window["skipped"] for window in journal))

    def test_options_are_checked_before_any_wait_or_lookup(self):
        clock = Clock()
        venue = Venue(clock, listing=every_boundary)
        client, _ = client_for(venue, clock)
        nan, inf = float("nan"), float("inf")
        bad = [({"period": nan}, "finite"), ({"period": 0.5}, "1 to 24 seconds"), ({"period": 25}, "1 to 24 seconds"),
               ({"stop_before": nan}, "finite"), ({"stop_before": inf}, "finite"), ({"stop_before": -1}, "negative"),
               ({"stop_before": 1000}, "exceed stop_before plus the period"), ({"min_left": inf}, "finite"),
               ({"min_left": 25}, "exceed stop_before plus the period"), ({"min_left": 870}, "under 870"),
               ({"min_left": 898}, "under 870"),
               ({"windows": 0}, "1 to 200 windows"), ({"series": ()}, "one to four series"),
               ({"series": ("KXBTC15M", "KXBTC15M")}, "each series once")]
        with tempfile.TemporaryDirectory() as directory:
            for options, message in bad:
                with self.subTest(options=options), self.assertRaisesRegex(WindowCaptureError, message):
                    record(Path(directory) / "run", **{"series": ("KXBTC15M",), **options}, client=client, now=clock,
                           sleep=clock.sleep)
            self.assertFalse((Path(directory) / "run").exists())
        self.assertEqual((venue.paths, clock.sleeps), ([], []))

    def test_each_line_counts_its_own_lookups_and_lowest_balance(self):
        boundary = T0 + timedelta(minutes=15)
        clock = Clock(boundary - timedelta(seconds=120))
        refused = []

        def hook(kind, query):
            # The second window's first listing is refused three times.
            if kind == "listing" and clock() > boundary and len(refused) < 3:
                refused.append(clock())
                return refusal(429, {"x-ratelimit-reset": "1"})
            return None

        def headers(kind):
            # The first window drains the bucket to 5 units; the second never goes below 550.
            return {"x-ratelimit-remaining": "5" if clock() < boundary else "550"}

        client, _ = client_for(Venue(clock, step=0.1, listing=every_boundary, hook=hook, headers=headers), clock)
        with tempfile.TemporaryDirectory() as directory:
            record(Path(directory), series=("KXBTC15M",), windows=2, period=10, client=client, now=clock,
                   sleep=clock.sleep)
            journal = journal_of(directory)
        self.assertEqual([window["lowest_remaining"] for window in journal], [5, 550])
        self.assertEqual([window["requests"]["refused"] for window in journal], [0, 3])
        for name in STATS:
            self.assertAlmostEqual(sum(window["requests"][name] for window in journal), client.stats[name])

    def test_a_slow_window_stretches_the_next_period_no_further_than_24_seconds(self):
        boundary = T0 + timedelta(minutes=15)
        clock = Clock(boundary - timedelta(seconds=90))

        def slow(kind, query):
            if clock() < boundary:          # every request takes ten seconds until the first close
                clock.now += timedelta(seconds=9.9)
            return None

        client, _ = client_for(Venue(clock, step=0.1, listing=every_boundary, hook=slow), clock)
        with tempfile.TemporaryDirectory() as directory:
            record(Path(directory), series=("KXBTC15M",), windows=2, period=5, client=client, now=clock,
                   sleep=clock.sleep)
            journal = journal_of(directory)
        self.assertEqual((journal[0]["busy_seconds_per_round"], journal[0]["planned_stop"]), (30, True))
        # 1.1 times 30 seconds would put every interval of the next window past the backtester's 30-second limit.
        self.assertEqual([window["period_seconds"] for window in journal], [5, 24])


class MainTest(TestCase):
    def interrupted_venue(self, clock, interrupt):
        """One market closing 100 s after T0; ``interrupt`` runs in the market request of round two."""
        venue = Venue(clock, step=0.1, listing=lambda series, now: [listed(series + "-A", T0 + timedelta(seconds=100))])

        def hook(kind, query):
            if kind == "market" and venue.paths.count("/markets/KXBTC15M-A") == 2:
                interrupt()
            return None

        venue.hook = hook
        return venue

    def test_a_user_interrupt_inside_a_window_exits_130(self):
        clock = Clock()

        def ctrl_c():
            raise KeyboardInterrupt

        client, _ = client_for(self.interrupted_venue(clock, ctrl_c), clock)
        with tempfile.TemporaryDirectory() as directory:
            code, out, err = run_main(["record", directory, "--series", "KXBTC15M", "--windows", "3", "--period", "10"],
                                      client, clock)
            journal = journal_of(directory)
        self.assertEqual((code, err), (130, "interrupted\n"))
        self.assertTrue(json.loads(out.splitlines()[-1])["interrupted"])
        self.assertTrue(journal[0]["user_interrupt"])

    def test_a_planned_stop_is_not_a_user_interrupt(self):
        clock = Clock()
        venue = Venue(clock, step=8.0, listing=lambda series, now: [listed(series + "-A", T0 + timedelta(seconds=120))])
        client, _ = client_for(venue, clock)
        with tempfile.TemporaryDirectory() as directory:
            code, _, err = run_main(["record", directory, "--series", "KXBTC15M", "--windows", "1", "--period", "10"],
                                    client, clock)
            journal = journal_of(directory)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((journal[0]["planned_stop"], journal[0]["user_interrupt"]), (True, False))

    def test_sigterm_takes_the_ctrl_c_path_while_main_runs(self):
        clock, handlers = Clock(), []

        def sigterm():
            # What the interpreter does when SIGTERM arrives: call the handler in place. No signal is sent.
            handlers.append(signal.getsignal(signal.SIGTERM))
            handlers[0](signal.SIGTERM, None)

        client, _ = client_for(self.interrupted_venue(clock, sigterm), clock)
        before = signal.getsignal(signal.SIGTERM)
        with tempfile.TemporaryDirectory() as directory:
            code, _, err = run_main(["record", directory, "--series", "KXBTC15M", "--windows", "3", "--period", "10"],
                                    client, clock)
            journal = journal_of(directory)
            for capture in journal[0]["captures"]:
                list(read_capture(Path(capture["path"])))          # read_capture refuses a file without its footer
        self.assertIs(handlers[0], signal.default_int_handler)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertEqual((code, err, journal[0]["user_interrupt"]), (130, "interrupted\n", True))

    def test_bad_options_exit_2_before_any_request(self):
        clock = Clock()
        venue = Venue(clock, listing=every_boundary)
        client, _ = client_for(venue, clock)
        with tempfile.TemporaryDirectory() as directory:
            for option in (["--stop-before", "inf"], ["--period", "nan"], ["--period", "30"], ["--min-left", "10"]):
                with self.subTest(option=option):
                    code, out, err = run_main(["record", directory, "--series", "KXBTC15M", *option], client, clock)
                    self.assertEqual((code, out), (2, ""))
                    self.assertTrue(err.startswith("error: "))
        self.assertEqual((venue.paths, clock.sleeps), ([], []))
