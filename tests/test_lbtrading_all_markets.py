"""Offline checks of experiment 6's all-markets study (synthetic listings, tapes and books, and a fake reader)."""

import contextlib
import inspect
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import io
import json
from math import fsum
from pathlib import Path
import random
import shutil
import sys
import tempfile
import time
from unittest import TestCase, mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

from taker_flow import FlowError, Print, read_prints  # noqa: E402
import all_markets  # noqa: E402
from all_markets import (  # noqa: E402
    HOUR, KEEP_FIELDS, TRADE_FIELDS, books, chunk_bounds, draw, fee_changes, fetch, main, maker_rate, place_in_queue,
    read_universe, report, scan, series_of, tape_path, why_left_out,
)
import round_trips  # noqa: E402
from round_trips import MIDDLE, THROUGH, TOUCH, TripError, Window, queue_rule, read_depth, replay  # noqa: E402

FIRST = 282 * 3600                  # on a third hour, so that hour h of the period is FIRST + h * 3600 onward
LAST = FIRST + 24 * 3600 - 1
GRID_REASON = "price grid without one-cent steps from 10 to 90 cents"
COMPLETE = {"live_only": False, "still_failing_lost": True, "the_frozen_settings": True}   # a complete-tapes report's settings
FROZEN = {**COMPLETE, "live_only": True}                                                    # a report of the frozen rule's reading


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def market(ticker, event, close, result="yes", volume="10.00", kind="binary", value=None, grid="linear_cent"):
    return {"ticker": ticker, "event_ticker": event, "market_type": kind, "open_time": iso(close - 7200), "close_time": iso(close),
            "settlement_ts": iso(close + 60), "result": result,
            "settlement_value_dollars": value if value is not None else ("1.0000" if result == "yes" else "0.0000"),
            "volume_fp": volume, "open_interest_fp": "0.00", "price_level_structure": grid, "strike_type": "greater",
            "status": "finalized", "rules_primary": "long text that the scan does not keep"}


SERIES = [{"ticker": "AAA", "category": "Sports", "frequency": "custom", "fee_type": "quadratic", "fee_multiplier": 1},
          {"ticker": "AAA-B", "category": "Sports", "frequency": "custom", "fee_type": "quadratic", "fee_multiplier": 1},
          {"ticker": "BBB", "category": "Sports", "frequency": "custom", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1},
          {"ticker": "CCC", "category": "Economics", "frequency": "daily", "fee_type": "quadratic", "fee_multiplier": 1},
          {"ticker": "DDD", "category": "Economics", "frequency": "daily", "fee_type": "made_up_type", "fee_multiplier": 1},
          {"ticker": "QQQ", "category": "Crypto", "frequency": "fifteen_min", "fee_type": "quadratic", "fee_multiplier": 1}]
BY_TICKER = {item["ticker"]: item for item in SERIES}


class FakeReader:
    """Answers GETs from a handler, records them, and raises FlowError where the handler says so."""

    def __init__(self, handler):
        self.handler, self.calls = handler, []

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        answer = self.handler(path, dict(params or {}))
        if isinstance(answer, Exception):
            raise answer
        return answer


def listing_handler(markets, page=2, fail=()):
    """Pages of ``page`` markets per chunk, filtered by close time; chunks whose low bound is in ``fail`` fail."""
    def handler(path, params):
        if path == "/series":
            return {"series": SERIES}
        assert path == "/markets" and params["status"] == "settled" and params["mve_filter"] == "exclude" and params["limit"] == 1000, (path, params)
        if params["min_close_ts"] in fail:
            return FlowError("request kept failing")
        inside = [item for item in markets if params["min_close_ts"] <= datetime.fromisoformat(
            item["close_time"].replace("Z", "+00:00")).timestamp() <= params["max_close_ts"]]
        start = int(params.get("cursor") or 0)
        chunk = inside[start:start + page]
        return {"markets": chunk, "cursor": str(start + page) if start + page < len(inside) else ""}
    return handler


class FrozenRuleTests(TestCase):
    """The module's constants, its functions' keyword defaults and the command line's defaults are the frozen rule's (ADR-036)."""
    RULE = Path(all_markets.__file__).with_name(all_markets.RULE_FILE)

    def test_the_rule_file_is_the_one_adr_036_froze(self):
        self.assertEqual(all_markets._digest([self.RULE]), "92ed5dcd6e96742a41f84b3deeeef578c80b9594f01b54f3c83c19555a6c81da")

    def test_the_constants_follow_the_rule(self):
        rule = json.loads(self.RULE.read_text())
        replayed, cell, reading, booked = rule["replay"], rule["confirmatory_cell"], rule["reading"], rule["places"]
        self.assertEqual((list(all_markets.THRESHOLDS), all_markets.LOT, all_markets.DELAY, list(round_trips.HORIZONS), list(all_markets.QUEUES),
                          round_trips.MARK_LAST),
                         (replayed["thresholds"], replayed["lot"], replayed["delay_seconds"], replayed["horizons_seconds"], replayed["queues"],
                          replayed["marks"]))
        self.assertEqual((all_markets.CONFIRM_THRESHOLD, all_markets.LOT, all_markets.FEE_QUANTUM), (cell["threshold"], cell["lot"], cell["fee_rounding"]))
        self.assertEqual(all_markets.READ_DRAWS, reading["draws"])
        phrases = [(reading["interval"], "1.25% and 98.75% quantiles"), (reading["lead"], "q = 0.10"), (rule["confirmation"]["rule"], "at 0.025"),
                   (rule["fees"]["evidence"], "the first 60 drawn events"), (rule["fees"]["rounding"], "$0.0001"), (rule["fees"]["rounding"], "a cent per fill"),
                   (rule["universe"]["listing"], "limit=1000"), (rule["universe"]["listing"], "chunks of 10,800 seconds"),
                   (rule["universe"]["kept"], "linear_cent or tapered_deci_cent"), (rule["fetch"]["trades"], "limit 1000"),
                   (rule["fetch"]["trades"], "GET " + all_markets.TRADE_SOURCES[0] + " by ticker")]
        phrases += [(reading["gate"], phrase) for phrase in ("at least 20 anchored hours", "is at least 10", "at most 25%", "at least 3 hours",
                                                             "at most 10% of its hits")]
        phrases += [(booked["books"], phrase) for phrase in ("at least 2 sessions", "at least 3 hours apart", "up to 5 open markets", "then 10 reads",
                                                             "batches of up to 100", "at least 60 seconds apart", "now + 7 days")]
        phrases += [(booked["too_few"], phrase) for phrase in ("fewer than 10 rows", "fewer than 3 distinct markets", "fewer than 2 sessions")]
        for text, phrase in phrases:
            self.assertIn(phrase, text)
        self.assertEqual((all_markets.LOW_Q, all_markets.HIGH_Q, all_markets.BH_Q, all_markets.CONFIRM_ALPHA), (0.0125, 0.9875, 0.10, 0.025))
        self.assertEqual((all_markets.LEAST_READ_HOURS, all_markets.LEAST_KISH, all_markets.MOST_HOUR_SHARE, all_markets.LEAST_LOSING_HOURS,
                          all_markets.MOST_LOST), (20, 10.0, 0.25, 3, 0.10))
        self.assertEqual((all_markets.LEAST_SESSIONS, all_markets.SESSION_GAP, all_markets.BOOK_MARKETS, all_markets.BOOK_READS, all_markets.BOOK_GAP,
                          all_markets.BOOK_WINDOW, all_markets.LEAST_BOOK_ROWS, all_markets.LEAST_BOOK_MARKETS), (2, 3 * 3600, 5, 10, 60.0, 7 * 24 * 3600, 10, 3))
        self.assertLessEqual(all_markets.BOOK_BATCH, 100)
        self.assertEqual((all_markets.AUDIT_EVENTS, all_markets.CHUNK, all_markets.GRIDS, all_markets.FEE_QUANTUM, all_markets.STRESS_QUANTUM),
                         (60, 10_800, ("linear_cent", "tapered_deci_cent"), 0.0001, 0.01))

    def test_the_periods_are_the_rule_weeks_and_the_commands_name_them(self):
        rule = json.loads(self.RULE.read_text())
        period, before = rule["period"], rule["confirmation_period"]
        self.assertEqual((before["last_ts"] + 1, period["last_ts"] - period["first_ts"], before["last_ts"] - before["first_ts"]),
                         (period["first_ts"], 7 * 24 * 3600 - 1, 7 * 24 * 3600 - 1))
        for week in (period, before):
            self.assertIn(f"--first {week['first_ts']} --last {week['last_ts']}", all_markets.__doc__)

    def test_keyword_and_command_line_defaults_are_the_constants(self):
        def defaults(function):
            return {name: value.default for name, value in inspect.signature(function).parameters.items() if value.default is not inspect.Parameter.empty}
        frozen = {"scan": {"size": all_markets.CHUNK},
                  "report": {"thresholds": all_markets.THRESHOLDS, "lot": all_markets.LOT, "delay": all_markets.DELAY, "queues": all_markets.QUEUES,
                             "resamples": all_markets.READ_DRAWS, "marks": round_trips.MARK_LAST, "seed": all_markets.SEED},
                  "fetch": {"max_pages": all_markets.MAX_PAGES, "audit_events": all_markets.AUDIT_EVENTS},
                  "places": {"queues": all_markets.QUEUES},
                  "books": {"reads": all_markets.BOOK_READS, "gap": all_markets.BOOK_GAP, "per_series": all_markets.BOOK_MARKETS},
                  "null_check": {"runs": all_markets.NULL_RUNS, "resamples": all_markets.READ_DRAWS, "seed": all_markets.SEED},
                  "confirm": {"alpha": all_markets.CONFIRM_ALPHA},
                  "draw": {"min_hours": all_markets.MIN_HOURS, "hits": all_markets.HITS, "context_hits": all_markets.CONTEXT_HITS, "seed": all_markets.SEED,
                           "skip_frequencies": all_markets.SKIP_FREQUENCIES, "grids": all_markets.GRIDS}}
        for name, want in frozen.items():
            got = defaults(getattr(all_markets, name))
            self.assertEqual({key: got[key] for key in want}, want, name)
        seen, kept = {}, {}
        commands = {"scan": ["scan", "x", "--first", "1", "--last", "2"], "report": ["report", "x"], "fetch": ["fetch", "x"], "places": ["places", "x"], "books": ["books", "x"], "null_check": ["null-check", "x"],
                    "confirm": ["confirm", "a", "b"], "draw": ["draw", "u", "x"]}
        for name in commands:
            kept[name] = getattr(all_markets, name)
            setattr(all_markets, name, lambda *args, _name=name, **kwargs: seen.setdefault(_name, kwargs) and {})
        try:
            for argv in commands.values():
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main(argv), 0)
            unflagged = seen.pop("report")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["report", "x", "--still-failing-lost"]), 0)
            flagged = seen.pop("report")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["report", "x", "--live-only"]), 0)
            live, seen["report"] = seen.pop("report"), unflagged
        finally:
            for name, function in kept.items():
                setattr(all_markets, name, function)
        for name, want in frozen.items():
            self.assertEqual({key: seen[name][key] for key in want if key in seen[name]},
                             {key: value for key, value in want.items() if key in seen[name]}, name)
        self.assertEqual((seen["report"]["workers"], seen["draw"]["only"]), (1, ()))
        self.assertEqual(set(seen["report"]) - {"progress", "workers", "still_failing_lost", "live_only"},
                         {"thresholds", "lot", "delay", "queues", "resamples", "marks"})
        self.assertEqual((seen["scan"]["size"], seen["report"]["still_failing_lost"], seen["report"]["live_only"]), (all_markets.CHUNK, False, False))
        self.assertEqual((flagged["still_failing_lost"], flagged["live_only"]), (True, False))
        self.assertEqual((live["still_failing_lost"], live["live_only"]), (False, True))


class ScanTests(TestCase):
    def test_chunks_cover_the_period_once(self):
        bounds = chunk_bounds(10, 35, size=10)
        self.assertEqual(bounds, [(10, 19), (20, 29), (30, 35)])
        self.assertEqual(chunk_bounds(5, 5, size=10), [(5, 5)])
        for first, last, size in ((10, 9, 5), (0, 10, 0)):
            with self.assertRaises(TripError):
                chunk_bounds(first, last, size)

    def test_the_listing_records_when_it_was_read(self):
        markets = [market(f"AAA-{index}", f"AAA-E{index}", FIRST + 600 * index) for index in range(4)]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.assertIsNone(all_markets._listed_at(folder))                          # nothing scanned yet
            asked, listing = {}, listing_handler(markets)

            def handler(path, params):
                if path == "/series":
                    asked["at"] = time.time()
                return listing(path, params)
            scan(FakeReader(handler), folder, FIRST, LAST)
            read_at = json.loads((folder / "series.json").read_text())["read_at"]
            self.assertTrue(asked["at"] <= read_at <= time.time())                     # when the answer came, not when the run began
            with open(folder / "scan_log.jsonl", "a") as handle:                       # earlier logged starts do not override it
                handle.write(json.dumps({"started": 5}) + "\n" + json.dumps({"started": 7}) + "\n")
            self.assertEqual(all_markets._listed_at(folder), read_at)
            listing = json.loads((folder / "series.json").read_text())
            del listing["read_at"]                                                     # a listing saved before read_at was recorded
            (folder / "series.json").write_text(json.dumps(listing))
            self.assertEqual(all_markets._listed_at(folder), 5.0)                      # the smallest logged start
            for bad in (True, "soon", float("nan"), None):                             # not a time: the log's start again
                (folder / "series.json").write_text(json.dumps({**listing, "read_at": bad}))
                self.assertEqual(all_markets._listed_at(folder), 5.0, bad)
            for broken in ("[]", "{"):
                (folder / "series.json").write_text(broken)
                self.assertEqual(all_markets._listed_at(folder), 5.0, broken)
            (folder / "series.json").write_text(json.dumps(listing))
            self.assertEqual(sorted(read_universe(folder)[1]), sorted(BY_TICKER))

    def test_a_failed_chunk_is_listed_again_by_the_next_run_and_only_it(self):
        markets = [market(f"AAA-{index}", f"AAA-E{index // 2}", FIRST + 600 * index) for index in range(30)]
        failing = FIRST + 3 * 3600
        with tempfile.TemporaryDirectory() as folder:
            reader = FakeReader(listing_handler(markets, fail=(failing,)))
            meta = scan(reader, Path(folder), FIRST, LAST, size=3 * 3600)
            self.assertEqual((meta["chunks"], meta["chunks_done"]), (8, 7))
            self.assertEqual(list(meta["failed"]), [f"{failing}-{failing + 3 * 3600 - 1}"])
            with self.assertRaisesRegex(TripError, "incomplete"):
                read_universe(Path(folder))
            again = FakeReader(listing_handler(markets))
            meta = scan(again, Path(folder), FIRST, LAST, size=3 * 3600)
            self.assertEqual((meta["chunks_done"], meta["failed"]), (8, {}))
            # The second run read only the missing chunk, and the series list was not read again.
            self.assertTrue(all(params["min_close_ts"] == failing for path, params in again.calls))
            listed, series, _ = read_universe(Path(folder))
            self.assertEqual([item["ticker"] for item in listed], [item["ticker"] for item in markets])
            self.assertEqual(set(listed[0]), set(KEEP_FIELDS))
            self.assertEqual(sorted(series), sorted(BY_TICKER))
            log = [json.loads(line) for line in (Path(folder) / "scan_log.jsonl").read_text().splitlines()]
            self.assertEqual([len(line["failed"]) for line in log], [1, 0])


class _Start:
    """A generator whose draws are fixed, to check the systematic draw by hand."""

    def __init__(self, value):
        self.value = value

    def random(self):
        return self.value


class AnchorTests(TestCase):
    def test_games_anchor_across_series_and_events_on_their_own(self):
        series = {"AAA": {"category": "Sports"}, "AAA-B": {"category": "Sports"}, "CCC": {"category": "Economics"}}
        hour = lambda h, minute=0: FIRST + h * 3600 + 60 * minute  # noqa: E731
        markets = [market("AAA-G1-X", "AAA-G1", hour(5, 10)), market("AAA-G1-Y", "AAA-G1", hour(5, 50)),
                   market("AAA-B-G1-T", "AAA-B-G1", hour(7, 20)),        # the same game in another series ends the game later
                   market("AAA-G2-X", "AAA-G2", hour(9)),
                   market("CCC-E1-A", "CCC-E1", hour(3)), market("CCC-E1-B", "CCC-E1", hour(4, 30)),
                   market("CCC-G1-A", "CCC-G1", hour(1)),                 # not Sports: an event of its own, whatever its name
                   market("ZZZ-E1-A", "ZZZ-E1", hour(2)), market("ZZZ-E1-B", "ZZZ-E1", hour(6))]
        broken = market("CCC-E1-C", "CCC-E1", hour(11))
        broken["close_time"] = "not a time"
        anchors = all_markets.anchor_hours(markets + [broken], series)
        base = FIRST // HOUR
        self.assertEqual({ticker: hour_ - base for ticker, hour_ in anchors.items()},
                         {"AAA-G1-X": 7, "AAA-G1-Y": 7, "AAA-B-G1-T": 7, "AAA-G2-X": 9, "CCC-E1-A": 4, "CCC-E1-B": 4, "CCC-E1-C": 4,
                          "CCC-G1-A": 1, "ZZZ-E1-A": 6, "ZZZ-E1-B": 6})

    def test_systematic_draws_and_their_expected_reach(self):
        chosen, start, step = all_markets._systematic([1.0, 2.0, 3.0, 4.0], 4, _Start(0.5))
        self.assertEqual((chosen, start, step), ([1, 2, 3, 3], 1.25, 2.5))       # points 1.25, 3.75, 6.25 and 8.75 on 1, 3, 6, 10
        self.assertEqual(all_markets._systematic([5.0], 3, _Start(0.0))[0], [0, 0, 0])
        self.assertAlmostEqual(all_markets.expected_hours([1.0, 2.0, 3.0, 4.0], 4), 0.4 + 0.8 + 1 + 1)
        self.assertEqual(all_markets.expected_hours([], 4), 0.0)
        for bad in ([], [1.0, 0.0], [1.0, float("nan")]):
            with self.subTest(bad=bad), self.assertRaises(TripError):
                all_markets._systematic(bad, 2, _Start(0.5))
        # Each unit is drawn at least once with chance min(1, hits * size / total).
        sizes, hits, runs = [1.0, 2.0, 3.0, 10.0, 0.5, 6.0], 3, 4000
        seen = [0] * len(sizes)
        for run in range(runs):
            for index in set(all_markets._systematic(sizes, hits, random.Random(run))[0]):
                seen[index] += 1
        for count, size in zip(seen, sizes):
            self.assertAlmostEqual(count / runs, min(1.0, hits * size / sum(sizes)), delta=0.03)


class DrawTests(TestCase):
    """AAA: 23 events in 23 hours (hour h: 1 + h % 3 markets). AAA-B and BBB: three hours, pooled as Sports. CCC: Economics, one big hour.

    With 6 draws and a test of 3 expected hours: AAA reaches more than 3; the Sports pool exactly 3 (each of its hours holds at
    least a sixth of its volume); CCC about 1, so it is context.
    """

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.universe = Path(self.folder.name) / "universe"
        markets = [market(f"AAA-E{hour:02d}-{number}", f"AAA-E{hour:02d}", FIRST + hour * 3600 + 60 * number, volume=f"{10 + 7 * number + hour}.00")
                   for hour in range(23) for number in range(1 + hour % 3)]
        markets += [market("AAA-B-E05-X", "AAA-B-E05", FIRST + 7 * 3600 + 100, volume="40.00")]       # AAA-E05's game ends in hour 7
        markets += [market(f"BBB-F{hour}-{side}", f"BBB-F{hour}", FIRST + hour * 3600 + 200, result="no" if side == "N" else "yes",
                           volume="40.00") for hour in (10, 11) for side in "YN"]
        markets += [market(f"CCC-{index}", f"CCC-E{index}", FIRST + 5 * 3600 * index + 100, result="no",
                           volume="1000.00" if index == 0 else "1.00") for index in range(4)]
        markets += [market(f"QQQ-{index}", f"QQQ-E{index}", FIRST + 900 * index) for index in range(3)]
        markets += [market("CCC-QUIET", "CCC-EQ", FIRST + 100, volume="0.00"),
                    market("CCC-SCALAR", "CCC-ES", FIRST + 100, result="scalar", value="0.4200"),
                    market("CCC-ODD", "CCC-EO", FIRST + 100, result="yes", value="0.0000"),
                    market("ZZZ-1", "ZZZ-E1", FIRST + 100),
                    market("CCC-RANGE", "CCC-ER", FIRST + 100, kind="scalar"),
                    market("CCC-DECI", "CCC-ED", FIRST + 100, grid="deci_cent")]
        scan(FakeReader(listing_handler(markets, page=50)), self.universe, FIRST, LAST)

    def tearDown(self):
        self.folder.cleanup()

    def read(self, folder):
        return json.loads((folder / "sample.json").read_text())

    def test_strata_draws_weights_and_order(self):
        out = Path(self.folder.name) / "sample"
        result = draw(self.universe, out, min_hours=3, hits=6, context_hits=4, seed=0)
        sample = self.read(out)
        self.assertEqual(result["left_out"], {"fifteen_min series, replayed in section 6": 3, "no volume": 1, "not binary": 1,
                                              GRID_REASON: 1, "result 'scalar'": 1, "settlement value does not match the result": 1,
                                              "unknown series": 1})
        self.assertEqual(result["strata"], {"context": 1, "pooled": 1, "series": 1})
        strata = sample["strata"]
        self.assertEqual({name: (info["kind"], info["series"], info["hits"]) for name, info in strata.items()},
                         {"AAA": ("series", ["AAA"], 6), "pool:Sports": ("pooled", ["AAA-B", "BBB"], 6),
                          "pool:Economics": ("context", ["CCC"], 4)})
        self.assertEqual((strata["AAA"]["anchored_hours"], strata["pool:Sports"]["anchored_hours"], strata["pool:Economics"]["anchored_hours"]),
                         (22, 3, 4))       # AAA's hour 5 moved to hour 7 with its game; the pool holds hours 7, 10 and 11
        self.assertEqual(sample["series"]["AAA-B"]["stratum"], "pool:Sports")
        for name, info in strata.items():
            drawn = [item for item in sample["markets"] if item["stratum"] == name]
            self.assertEqual(sum(item["hits"] for item in drawn), info["hits"])
            self.assertEqual(sorted(info["hit_tickers"]), sorted(item["ticker"] for item in drawn for _ in range(item["hits"])))
            for item in drawn:
                self.assertAlmostEqual(item["weight"], item["hits"] * info["volume"] / (info["hits"] * item["volume"]))
            self.assertAlmostEqual(sum(item["weight"] * item["volume"] for item in drawn), info["volume"])   # calibrated to volume
            # Shuffled within the stratum by its own generator.
            order = sorted({item["ticker"] for item in drawn})
            random.Random(f"0:order:{name}").shuffle(order)
            self.assertEqual([item["ticker"] for item in drawn], order)
        self.assertEqual([item["fetch_rank"] for item in sample["markets"]], list(range(len(sample["markets"]))))
        kinds = [item["kind"] for item in sample["markets"]]
        self.assertEqual(kinds, sorted(kinds, key=("series", "pooled", "context").index))
        aaa = {item["ticker"]: item for item in sample["markets"] if item["series"] == "AAA"}
        for ticker, item in aaa.items():
            hour = int(ticker[5:7])
            self.assertEqual(item["anchor_hour"] - FIRST // HOUR, 7 if hour == 5 else hour)
        self.assertTrue(all(item["settlement"] == 0.0 for item in sample["markets"] if item["series"] == "CCC"))
        self.assertIsNotNone(sample["listing_sha256"])
        self.assertEqual(result["sample_sha256"], all_markets._digest([out / "sample.json"]))
        with self.assertRaises(TripError):
            draw(self.universe, out, hits=0)

    def test_the_draw_follows_the_rules_sequence(self):
        markets, series, _ = read_universe(self.universe)
        anchors = all_markets.anchor_hours(markets, series)
        by_hour = defaultdict(list)
        for item in sorted((item for item in markets if item["ticker"].startswith("AAA-E")), key=lambda item: item["ticker"]):
            by_hour[anchors[item["ticker"]]].append(item)
        hours = sorted(by_hour)
        sizes = [fsum(float(item["volume_fp"]) for item in by_hour[hour]) for hour in hours]
        for seed in range(10):                    # hours of two or three markets of unequal volume: the pick within an hour is weighted
            out = Path(self.folder.name) / f"sample-{seed}"
            draw(self.universe, out, min_hours=3, hits=6, context_hits=4, seed=seed)
            rng = random.Random(f"{seed}:AAA")                             # start, systematic points, then one market per hit by volume
            step = fsum(sizes) / 6
            point, running, hits = rng.random() * step, 0.0, []
            for hour, size in zip(hours, sizes):
                running += size
                while len(hits) < 6 and point < running:
                    hits.append(hour)
                    point += step
            chosen = [rng.choices(by_hour[hour], weights=[float(item["volume_fp"]) for item in by_hour[hour]])[0]["ticker"] for hour in hits]
            self.assertEqual(self.read(out)["strata"]["AAA"]["hit_tickers"], chosen, msg=seed)

    def test_a_series_that_reaches_exactly_the_least_hours_is_its_own_stratum(self):
        markets = [market(f"CCC-E{hour}-1", f"CCC-E{hour}", FIRST + hour * 3600 + 60, volume="5.00") for hour in range(3)]
        universe, out = Path(self.folder.name) / "edge", Path(self.folder.name) / "edge-sample"
        scan(FakeReader(listing_handler(markets, page=50)), universe, FIRST, LAST)
        draw(universe, out, min_hours=3, hits=6, context_hits=4, seed=0)      # each of 3 equal hours is drawn for sure: 3.0 hours
        self.assertEqual(all_markets.expected_hours([5.0, 5.0, 5.0], 6), 3.0)
        self.assertEqual({name: info["kind"] for name, info in self.read(out)["strata"].items()}, {"CCC": "series"})

    def test_bigger_series_are_fetched_first_and_a_left_out_market_still_anchors_its_event(self):
        markets = [market(f"CCC-E{hour}-1", f"CCC-E{hour}", FIRST + hour * 3600 + 60, volume="5.00") for hour in range(8)]
        markets += [market(f"DDD-E{hour}-1", f"DDD-E{hour}", FIRST + hour * 3600 + 60, volume="50.00") for hour in range(8)]
        markets += [market("CCC-E0-Z", "CCC-E0", FIRST + 2 * 3600 + 60, volume="0.00")]        # no volume: left out, yet its close counts
        universe, out = Path(self.folder.name) / "small", Path(self.folder.name) / "small-sample"
        scan(FakeReader(listing_handler(markets, page=50)), universe, FIRST, LAST)
        draw(universe, out, min_hours=3, hits=6, context_hits=4, seed=0)
        sample = self.read(out)
        self.assertEqual({name: info["kind"] for name, info in sample["strata"].items()}, {"CCC": "series", "DDD": "series"})
        self.assertEqual((sample["strata"]["CCC"]["anchored_hours"], sample["strata"]["DDD"]["anchored_hours"]), (7, 8))   # CCC-E0 ends in hour 2
        ranks = {name: [item["fetch_rank"] for item in sample["markets"] if item["stratum"] == name] for name in ("CCC", "DDD")}
        self.assertLess(max(ranks["DDD"]), min(ranks["CCC"]))                # the larger series stratum first

    def test_the_frozen_defaults_and_the_rule_file_agree(self):
        rule = json.loads(Path(all_markets.__file__).with_name(all_markets.RULE_FILE).read_text())
        self.assertEqual(rule["strata"]["hits"], {"series": all_markets.HITS, "pooled": all_markets.HITS, "context": all_markets.CONTEXT_HITS})
        self.assertEqual(rule["draw"]["seed"], all_markets.SEED)
        self.assertEqual(rule["fetch"]["max_pages"], all_markets.MAX_PAGES)
        self.assertEqual(rule["universe"]["left_out_frequencies"], list(all_markets.SKIP_FREQUENCIES))
        self.assertEqual(rule["replay"]["queues"], list(all_markets.QUEUES))
        self.assertIn(f"at least {all_markets.MIN_HOURS} distinct anchored hours", rule["strata"]["series"])
        out = Path(self.folder.name) / "defaults"
        draw(self.universe, out)
        self.assertEqual(self.read(out)["rule"]["sha256"], all_markets._digest([Path(all_markets.__file__).with_name(all_markets.RULE_FILE)]))

    def test_the_draw_is_fixed_by_its_seed_and_only_limits_the_strata(self):
        first, same, other, only = (Path(self.folder.name) / name for name in ("a", "b", "c", "d"))
        for folder, seed in ((first, 0), (same, 0), (other, 5)):
            draw(self.universe, folder, min_hours=3, hits=6, context_hits=4, seed=seed)
        self.assertEqual(self.read(first)["markets"], self.read(same)["markets"])
        self.assertNotEqual([item["ticker"] for item in self.read(first)["markets"]], [item["ticker"] for item in self.read(other)["markets"]])
        draw(self.universe, only, min_hours=3, hits=6, context_hits=4, only=("pool:Sports",))
        sample = self.read(only)
        self.assertEqual(set(sample["strata"]), {"pool:Sports"})
        self.assertEqual(sample["left_out"]["stratum not asked for"], 45 + 4)        # AAA's 8 + 16 + 21 markets and CCC's 4
        self.assertEqual([item["ticker"] for item in sample["markets"]],
                         [item["ticker"] for item in self.read(first)["markets"] if item["stratum"] == "pool:Sports"])

    def test_reasons_and_series_names(self):
        series = {"AAA": {}}
        self.assertEqual(series_of("AAA-26DEC11-T5"), "AAA")
        named = {"AAA", "AAA-B"}           # a few old series tickers hold a hyphen
        self.assertEqual([series_of(event, named) for event in ("AAA-26DEC11-T5", "AAA-B-26DEC11", "AAA-B26DEC11", "ZZZ-1", "AAA")],
                         ["AAA", "AAA-B", "AAA", None, None])
        self.assertIsNone(why_left_out(market("AAA-1", "AAA-E", FIRST), series, FIRST, LAST))
        self.assertEqual(why_left_out(market("AAA-1", "AAA-E", LAST + 1), series, FIRST, LAST), "closed outside the period")
        for broken_time in ("2026-12-11T10:00:00", "not a time"):          # no zone; not a time at all
            broken = market("AAA-1", "AAA-E", FIRST)
            broken["close_time"] = broken_time
            self.assertEqual(why_left_out(broken, series, FIRST, LAST), "unreadable settlement, volume or close time")
        self.assertEqual(why_left_out(market("AAA-1", "AAA-E", FIRST, grid="tapered_deci_cent"), series, FIRST, LAST), None)


def trade(ticker, seconds, yes, count, price, trade_id):
    return {"ticker": ticker, "created_time": iso(seconds), "taker_outcome_side": "yes" if yes else "no",
            "count_fp": f"{count:.2f}", "yes_price_dollars": f"{price:.4f}", "trade_id": trade_id, "is_block_trade": False}


HISTORY = [{"id": "c1", "series_ticker": "BBB", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1,
            "scheduled_ts": "1970-01-01T00:00:00Z"}]


class FetchTests(TestCase):
    def sample(self, folder, markets):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sample.json").write_text(json.dumps({"markets": markets}))

    def drawn(self, ticker, volume, event="AAA-E"):
        return {"ticker": ticker, "event": event, "series": "AAA", "close_ts": FIRST + 60, "volume_fp": volume}

    def handler(self, tapes, events, failures=None, history=True, archive=None):
        failures = failures if failures is not None else {}
        archive = archive if archive is not None else {}

        def answer(path, params):
            if path == "/series/fee_changes":
                assert params == {"show_historical": "true"}, params
                return {"series_fee_change_arr": HISTORY} if history else FlowError("request kept failing")
            if path.startswith("/events/"):
                name = path.split("/")[-1]
                if failures.get(name):
                    failures[name] -= 1
                    return FlowError("request kept failing")
                return {"event": events[name], "markets": []}
            assert path in all_markets.TRADE_SOURCES and "is_block_trade" not in params and params["limit"] == 1000, (path, params)
            tape = tapes[params["ticker"]] if path == "/markets/trades" else archive.get(params["ticker"], [])
            start = int(params.get("cursor") or 0)
            return {"trades": tape[start:start + 2], "cursor": str(start + 2) if start + 2 < len(tape) else ""}
        return answer

    def test_tapes_are_saved_oldest_first_once_and_failures_are_kept(self):
        tapes = {"AAA-1": [trade("AAA-1", FIRST - 10 * index, index % 2 == 0, 1 + index, 0.40 + 0.01 * index, f"t{index}") for index in range(5)],
                 "AAA-2": [trade("AAA-2", FIRST - 10 * index, True, 1, 0.5, f"u{index}") for index in range(9)]}
        tapes["AAA-1"].insert(2, dict(tapes["AAA-1"][1]))      # the venue can repeat a print across pages
        tapes["AAA-1"].insert(4, {**trade("AAA-1", FIRST - 25, True, 5000, 0.45, "block"), "is_block_trade": True})
        events = {"AAA-E": {"event_ticker": "AAA-E", "series_ticker": "AAA"}}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            # AAA-1's listed volume counts its block trade: 1 + 2 + 3 + 4 + 5 + 5,000.
            self.sample(folder, [self.drawn("AAA-1", "5015.00"), self.drawn("AAA-2", "9.00")])
            meta = fetch(FakeReader(self.handler(tapes, events)), folder, max_pages=4)
            self.assertEqual((meta["saved_this_run"], meta["failed_this_run"], meta["tapes_saved"], meta["events_read"]), (1, 1, 1, 1))
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(tuple(rows[0]), TRADE_FIELDS)
            self.assertEqual([row["trade_id"] for row in rows], ["t4", "t3", "t2", "t1", "t0"])      # the block trade is left out
            self.assertFalse(tape_path(folder, "AAA-2").exists())       # nine prints are five pages: longer than four
            for cap in (4, 3):                                           # recorded once: not read again under the same or a lower cap
                reader = FakeReader(self.handler(tapes, events))
                fetch(reader, folder, max_pages=cap)
                self.assertFalse([path for path, params in reader.calls if path == "/markets/trades"])
            reader = FakeReader(self.handler(tapes, events))
            meta = fetch(reader, folder, max_pages=5)
            self.assertEqual((meta["saved_this_run"], meta["tapes_saved"]), (1, 2))
            # The event was read once; each run saved the fee history when it started and when it ended.
            self.assertEqual([path for path, params in reader.calls if not path.startswith("/markets/trades")], ["/series/fee_changes"] * 2)
            self.assertTrue(all(params.get("ticker") == "AAA-2" for path, params in reader.calls if path == "/markets/trades"))
            log = [json.loads(line) for line in (folder / "fetch_log.jsonl").read_text().splitlines()]
            self.assertEqual([(line.get("ticker"), line["status"]) for line in log if "ticker" in line],
                             [("AAA-1", "saved"), ("AAA-2", "over the page cap"), ("AAA-2", "saved")])
            self.assertEqual([(line["block_trades_left_out"], line["block_contracts_left_out"]) for line in log if line.get("status") == "saved"],
                             [(1, "5000.00"), (0, "0")])
            over = [line for line in log if line.get("status") == "over the page cap"][0]
            self.assertEqual((over["max_pages"], over["pages"], over["volume_fp"]), (4, 4, "9.00"))
            self.assertEqual(len((folder / "fee_changes.jsonl").read_text().splitlines()), 8)
            self.assertEqual(fee_changes(folder), HISTORY)                 # eight saved histories hold one change

    def test_a_tape_that_does_not_add_up_to_the_listed_volume_is_not_saved(self):
        tapes = {"AAA-1": [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(3)]}
        events = {"AAA-E": {"event_ticker": "AAA-E"}}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "4.00")])
            reader = FakeReader(self.handler(tapes, events, history=False))
            meta = fetch(reader, folder)
            self.assertEqual((meta["saved_this_run"], meta["failed_this_run"]), (0, 1))
            self.assertEqual([(path, params["ticker"]) for path, params in reader.calls if path in all_markets.TRADE_SOURCES],
                             [("/markets/trades", "AAA-1"), ("/markets/trades", "AAA-1"), ("/historical/trades", "AAA-1")])
            log = [json.loads(line) for line in (folder / "fetch_log.jsonl").read_text().splitlines()]
            self.assertIn("the prints add up to 3.00 contracts and the listing to 4.00", [line.get("reason") for line in log])
            self.assertEqual([(line["pages"], line["historical_pages"]) for line in log if line.get("status") == "failed"], [(3, 1)])
            self.assertEqual([line["fee_history"] for line in log if "fee_history" in line], ["failed", "failed"])
            self.assertFalse((folder / "fee_changes.jsonl").exists())
            # Tried once more, then left.
            reader = FakeReader(self.handler(tapes, events))
            fetch(reader, folder)
            self.assertTrue([path for path, params in reader.calls if path == "/markets/trades"])
            reader = FakeReader(self.handler(tapes, events))
            fetch(reader, folder)
            self.assertFalse([path for path, params in reader.calls if path == "/markets/trades"])

    def test_events_are_read_until_enough_are_and_one_that_failed_is_read_again(self):
        events = {"AAA-E": {"event_ticker": "AAA-E", "series_ticker": "AAA", "fee_type_override": "quadratic_with_maker_fees",
                            "fee_multiplier_override": "0.5"},
                  "AAA-F": {"event_ticker": "AAA-F", "series_ticker": "AAA"}}
        tapes = {"AAA-1": [trade("AAA-1", FIRST, True, 1, 0.5, "t0")], "AAA-2": [trade("AAA-2", FIRST, True, 1, 0.5, "u0")]}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "1.00"), self.drawn("AAA-2", "1.00", event="AAA-F")])
            fetch(FakeReader(self.handler(tapes, events, failures={"AAA-E": 1})), folder, audit_events=1)
            read = json.loads((folder / "events.json").read_text())
            self.assertEqual(set(read), {"AAA-E", "AAA-F"})          # the first failed, so the second was read in its place
            self.assertIn("error", read["AAA-E"])
            fetch(FakeReader(self.handler(tapes, events)), folder, audit_events=2)
            self.assertEqual(json.loads((folder / "events.json").read_text())["AAA-E"],
                             {"series_ticker": "AAA", "fee_keys": ["fee_multiplier_override", "fee_type_override"],
                              "fee_type_override": "quadratic_with_maker_fees", "fee_multiplier_override": "0.5"})
            reader = FakeReader(self.handler(tapes, events))
            fetch(reader, folder, audit_events=2)
            self.assertFalse([path for path, params in reader.calls if path.startswith("/events/")])     # enough have been read
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "1.00"), self.drawn("AAA-2", "1.00", event="AAA-F")])
            reader = FakeReader(self.handler(tapes, events))
            meta = fetch(reader, folder, audit_events=1)
            self.assertEqual([path for path, params in reader.calls if path.startswith("/events/")], ["/events/AAA-E"])
            self.assertEqual((meta["events_read"], meta["tapes_saved"]), (1, 2))

    def test_a_fixed_failure_in_two_runs_is_left_requests_that_kept_failing_are_retried_and_a_cut_line_is_mended(self):
        tapes = {ticker: [trade(ticker, FIRST, True, 1, 0.5, f"{ticker}-0")] for ticker in ("AAA-1", "AAA-2", "AAA-3")}
        events = {"AAA-E": {"event_ticker": "AAA-E"}}
        answer = self.handler(tapes, events)
        refusals = {"AAA-2": FlowError(all_markets.RETRYABLE), "AAA-3": FlowError("request refused with status 404")}

        def flaky(path, params):
            return refusals.get(params.get("ticker")) or answer(path, params)

        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn(ticker, "1.00") for ticker in ("AAA-1", "AAA-2", "AAA-3")])
            meta = fetch(FakeReader(flaky), folder)
            self.assertEqual((meta["tapes_saved"], meta["markets_left"], meta["markets_still_to_try"]), (1, 0, 2))
            self.assertEqual(meta["markets_whose_requests_kept_failing"], 1)
            with open(folder / "fetch_log.jsonl", "a") as handle:
                handle.write('{"ticker": "AAA-3", "stat')                   # a run stopped while writing a line
            meta = fetch(FakeReader(flaky), folder)
            self.assertEqual((meta["failed_this_run"], meta["markets_left"], meta["markets_still_to_try"]), (2, 1, 1))
            self.assertEqual(all_markets._settled_failures(folder, 2000), {"AAA-3": "failed twice"})
            reader = FakeReader(flaky)
            fetch(reader, folder)                                           # the refused market is left; the other is asked again
            self.assertEqual([params["ticker"] for path, params in reader.calls if path == "/markets/trades"], ["AAA-2"])
            lines = (folder / "fetch_log.jsonl").read_text().splitlines()
            self.assertEqual(sum(line.startswith('{"ticker": "AAA-3", "stat') and not line.endswith("}") for line in lines), 1)
            self.assertEqual(len(all_markets._log_entries(folder)), len(lines) - 1)

    def test_a_complete_tape_that_ends_at_the_page_cap_is_saved(self):
        tape = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(4)]

        def answer(path, params):
            if path == "/series/fee_changes":
                return {"series_fee_change_arr": HISTORY}
            if path.startswith("/events/"):
                return {"event": {"event_ticker": "AAA-E"}}
            start = int(params.get("cursor") or 0)
            return {"trades": tape[start:start + 2], "cursor": str(start + 2)}        # a cursor even with the last page

        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "4.00")])
            meta = fetch(FakeReader(answer), folder, max_pages=2)
            self.assertEqual((meta["saved_this_run"], meta["failed_this_run"]), (1, 0))
            self.sample(folder / "short", [self.drawn("AAA-1", "5.00")])               # more listed than two pages hold: over the cap
            meta = fetch(FakeReader(answer), folder / "short", max_pages=2)
            self.assertEqual((meta["saved_this_run"], meta["failed_this_run"]), (0, 1))
            self.assertEqual(all_markets._settled_failures(folder / "short", 2), {"AAA-1": "over the page cap"})

    def test_a_print_report_could_not_read_fails_the_market(self):
        bad = trade("AAA-1", FIRST, True, 1, 0.5, "t0")
        bad["taker_outcome_side"] = "maybe"
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "1.00")])
            meta = fetch(FakeReader(self.handler({"AAA-1": [bad]}, {"AAA-E": {"event_ticker": "AAA-E"}})), folder)
            self.assertEqual((meta["saved_this_run"], meta["failed_this_run"]), (0, 1))

    def test_tickers_that_cannot_be_file_names_are_refused(self):
        for bad in ("", "..", "A/B", "A B"):
            with self.subTest(bad=bad), self.assertRaises(TripError):
                tape_path(Path("x"), bad)

    def test_a_drawn_ticker_that_cannot_name_a_file_stops_the_run_before_any_request(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "1.00"), self.drawn("A/B", "1.00")])
            reader = FakeReader(self.handler({}, {}))
            with self.assertRaisesRegex(TripError, "file name"):
                fetch(reader, folder)
            self.assertEqual((reader.calls, (folder / "fetch_log.jsonl").exists()), ([], False))

    def test_a_cut_fee_history_line_is_skipped_and_the_next_starts_on_its_own_line(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "1.00")])
            (folder / "fee_changes.jsonl").write_text(json.dumps({"at": 1, "changes": HISTORY}) + "\n" + '{"at": 2, "changes": [{"id"')
            self.assertEqual((fee_changes(folder), all_markets._fee_history(folder)[1]), (HISTORY, 1))
            fetch(FakeReader(self.handler({"AAA-1": [trade("AAA-1", FIRST, True, 1, 0.5, "t0")]}, {"AAA-E": {"event_ticker": "AAA-E"}})), folder)
            self.assertEqual((fee_changes(folder), all_markets._fee_history(folder)[1]), (HISTORY, 3))   # saved when the run started and ended

    def test_prints_only_the_archive_holds_complete_a_short_tape_and_a_print_both_hold_counts_once(self):
        live = [trade("AAA-1", FIRST - 10 * index, True, 1 + index, 0.5, f"t{index}") for index in range(3)]       # t0 (newest) to t2
        older = [trade("AAA-1", FIRST - 10 * index, True, 1 + index, 0.5, f"t{index}") for index in range(2, 6)]    # t2, held by both, to t5
        older.insert(2, {**trade("AAA-1", FIRST - 35, False, 50, 0.4, "block"), "is_block_trade": True})
        tapes = {"AAA-1": live, "AAA-2": [trade("AAA-2", FIRST, True, 1, 0.5, "u0")]}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            # AAA-1's listed volume: 1 + 2 + ... + 6, t2 once, and the archived block trade's 50.
            self.sample(folder, [self.drawn("AAA-1", "71.00"), self.drawn("AAA-2", "1.00")])
            reader = FakeReader(self.handler(tapes, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older}))
            meta = fetch(reader, folder)
            self.assertEqual((meta["saved_this_run"], meta["tapes_saved"], meta["tapes_with_archived_prints"]), (2, 2, 1))
            self.assertEqual([(path, params["ticker"]) for path, params in reader.calls if path in all_markets.TRADE_SOURCES],
                             [("/markets/trades", "AAA-1")] * 2 + [("/historical/trades", "AAA-1")] * 3 + [("/markets/trades", "AAA-2")])
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["trade_id"] for row in csv.DictReader(handle)], ["t5", "t4", "t3", "t2", "t1", "t0"])
            log = [json.loads(line) for line in (folder / "fetch_log.jsonl").read_text().splitlines()]
            saved = {line["ticker"]: line for line in log if line.get("status") == "saved"}
            self.assertEqual({key: saved["AAA-1"][key] for key in ("prints", "block_trades_left_out", "block_contracts_left_out", "pages",
                                                                   "historical_pages", "historical_prints")},
                             {"prints": 6, "block_trades_left_out": 1, "block_contracts_left_out": "50.00", "pages": 5, "historical_pages": 3,
                              "historical_prints": 4})
            self.assertEqual((saved["AAA-2"]["historical_pages"], saved["AAA-2"]["historical_prints"]), (0, 0))
            self.assertEqual(all_markets._archived(folder), {"AAA-1"})

    def test_an_archived_print_later_than_a_live_one_is_saved_in_time_order(self):
        live = [trade("AAA-1", FIRST - 10 * index, True, 1, 0.5, f"t{index}") for index in (0, 2)]
        older = [trade("AAA-1", FIRST - 10 * index, True, 1, 0.5, f"t{index}") for index in (1, 3)]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "4.00")])
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["trade_id"] for row in csv.DictReader(handle)], ["t3", "t2", "t1", "t0"])

    def test_live_prints_beyond_the_listed_volume_are_not_read_from_the_archive(self):
        tapes = {"AAA-1": [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(3)]}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00")])
            reader = FakeReader(self.handler(tapes, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": tapes["AAA-1"]}))
            meta = fetch(reader, folder)
            self.assertEqual((meta["saved_this_run"], meta["failed_this_run"]), (0, 1))
            self.assertFalse([path for path, params in reader.calls if path == "/historical/trades"])
            failed = [json.loads(line) for line in (folder / "fetch_log.jsonl").read_text().splitlines() if '"failed"' in line][0]
            self.assertEqual((failed["reason"], failed["historical_pages"]), ("the prints add up to 3.00 contracts and the listing to 2.00", 0))

    def test_the_page_cap_counts_both_endpoints_pages(self):
        live = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(4)]               # two pages
        older = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(4, 8)]           # two pages
        expected = {2: ("over the page cap", 2, 0), 3: ("over the page cap", 3, 1), 4: ("saved", 4, 2)}
        for cap, (status, pages, archived) in expected.items():
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", "8.00")])
                reader = FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older}))
                fetch(reader, folder, max_pages=cap)
                line = [json.loads(text) for text in (folder / "fetch_log.jsonl").read_text().splitlines() if '"ticker"' in text][0]
                self.assertEqual((line["status"], line["pages"], line["historical_pages"]), (status, pages, archived))
                self.assertEqual(len([path for path, params in reader.calls if path == "/historical/trades"]), archived)
                self.assertEqual(all_markets._settled_failures(folder, cap), {} if status == "saved" else {"AAA-1": "over the page cap"})

    def test_a_mismatch_from_a_run_that_did_not_read_the_archive_does_not_leave_a_market(self):
        mismatch = {"status": "failed", "reason": "the prints add up to 2.00 contracts and the listing to 3.00", "pages": 1}
        refused = {"status": "failed", "reason": "request refused with status 404", "pages": 0}
        tapes = {ticker: [trade(ticker, FIRST - index, True, 1, 0.5, f"{ticker}-{index}") for index in range(2)] for ticker in ("AAA-1", "AAA-2", "AAA-3")}
        archive = {ticker: [trade(ticker, FIRST - 5, True, 1, 0.5, f"{ticker}-old")] for ticker in tapes}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn(ticker, "3.00") for ticker in tapes])
            lines = [{"ticker": "AAA-1", **mismatch}] * 2                                     # two runs before the amendment
            lines += [{"ticker": "AAA-2", **refused}] * 2                                      # a refusal is a refusal, whichever run
            lines += [{"ticker": "AAA-3", **mismatch}, {"ticker": "AAA-3", **mismatch, "historical_pages": 1}]
            (folder / "fetch_log.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
            self.assertEqual(all_markets._settled_failures(folder, 2000), {"AAA-2": "failed twice"})
            self.assertEqual(all_markets._frozen_rule(folder, {ticker: all_markets.Decimal("3.00") for ticker in tapes}),
                             {"AAA-1": ("left", "volume did not match twice"), "AAA-2": ("left", "failed twice"),
                              "AAA-3": ("left", "volume did not match twice")})
            reader = FakeReader(self.handler(tapes, {"AAA-E": {"event_ticker": "AAA-E"}}, archive=archive))
            meta = fetch(reader, folder)
            self.assertEqual((meta["saved_this_run"], meta["tapes_saved"], meta["markets_left"], meta["tapes_with_archived_prints"]), (2, 2, 1, 2))
            self.assertEqual(sorted({params["ticker"] for path, params in reader.calls if path == "/historical/trades"}), ["AAA-1", "AAA-3"])


    def ticker_lines(self, folder):
        return [json.loads(text) for text in (folder / "fetch_log.jsonl").read_text().splitlines() if '"ticker"' in text]

    def test_each_attempt_records_what_the_live_endpoint_added_up_to_once_it_was_read_to_its_end(self):
        events = {"AAA-E": {"event_ticker": "AAA-E"}}
        tickers = ("AAA-1", "AAA-2", "AAA-3", "AAA-4", "AAA-5")
        live = {ticker: [trade(ticker, FIRST - index, True, 1, 0.5, f"{ticker}-{index}") for index in range(3)] for ticker in tickers}
        archive = {ticker: [trade(ticker, FIRST - 50 - index, True, 1, 0.5, f"{ticker}-old{index}") for index in range(2)] for ticker in tickers}
        base = self.handler(live, events, archive=archive)

        def answer(path, params):
            if path == "/historical/trades" and params["ticker"] == "AAA-4":
                return FlowError(all_markets.RETRYABLE)             # short live prints, then an archive that keeps failing
            if path == "/markets/trades" and params["ticker"] == "AAA-5" and params.get("cursor") == "2":
                return FlowError(all_markets.RETRYABLE)             # the live endpoint keeps failing on its second page
            return base(path, params)

        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            listed = {"AAA-1": "3.00", "AAA-2": "5.00", "AAA-3": "2.00", "AAA-4": "5.00", "AAA-5": "3.00"}
            self.sample(folder, [self.drawn(ticker, volume) for ticker, volume in listed.items()])
            fetch(FakeReader(answer), folder)
            lines = {line["ticker"]: line for line in self.ticker_lines(folder)}
            keys = ("status", "reason", "pages", "historical_pages", "live_contracts", "historical_prints", "prints_in_both")
            got = {ticker: {key: line[key] for key in keys if key in line} for ticker, line in lines.items()}
            self.assertEqual(got, {
                "AAA-1": {"status": "saved", "pages": 2, "historical_pages": 0, "live_contracts": "3.00", "historical_prints": 0, "prints_in_both": 0},
                "AAA-2": {"status": "saved", "pages": 3, "historical_pages": 1, "live_contracts": "3.00", "historical_prints": 2, "prints_in_both": 0},
                "AAA-3": {"status": "failed", "reason": "the prints add up to 3.00 contracts and the listing to 2.00", "pages": 2,
                          "historical_pages": 0, "live_contracts": "3.00"},
                "AAA-4": {"status": "failed", "reason": all_markets.RETRYABLE, "pages": 2, "historical_pages": 0, "live_contracts": "3.00"},
                "AAA-5": {"status": "failed", "reason": all_markets.RETRYABLE, "pages": 1, "historical_pages": 0}})
            decimal = all_markets.Decimal
            self.assertEqual(all_markets._frozen_rule(folder, {ticker: decimal(volume) for ticker, volume in listed.items()}),
                             {"AAA-1": ("saved", None), "AAA-2": ("short", all_markets.ARCHIVED), "AAA-3": ("open", None),
                              "AAA-4": ("short", all_markets.ARCHIVED), "AAA-5": ("open", None)})
            self.assertEqual(all_markets._settled_failures(folder, 2000), {})

    def test_a_page_cap_line_records_the_live_sum_only_when_the_live_endpoint_was_read_to_its_end(self):
        events = {"AAA-E": {"event_ticker": "AAA-E"}}
        cases = {"live read, cap reached before the archive": (4, 2, ("over the page cap", 2, 0, "4.00")),
                 "live read, cap reached in the archive": (4, 3, ("over the page cap", 3, 1, "4.00")),
                 "cap reached while reading the live endpoint": (6, 2, ("over the page cap", 2, 0, None))}
        for label, (count, cap, expected) in cases.items():
            live = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(count)]
            older = [trade("AAA-1", FIRST - 100 - index, True, 1, 0.5, f"o{index}") for index in range(4)]
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", "20.00")])
                fetch(FakeReader(self.handler({"AAA-1": live}, events, archive={"AAA-1": older})), folder, max_pages=cap)
                line = self.ticker_lines(folder)[0]
                self.assertEqual((line["status"], line["pages"], line["historical_pages"], line.get("live_contracts")), expected)

    def test_the_saved_line_comes_before_the_tape_so_a_run_stopped_between_them_reads_the_market_again(self):
        events = {"AAA-E": {"event_ticker": "AAA-E"}}
        live, archive = {"AAA-1": [trade("AAA-1", FIRST, True, 1, 0.5, "t0")]}, {"AAA-1": [trade("AAA-1", FIRST - 50, True, 1, 0.5, "old")]}
        real = all_markets._write

        def stopping(path, text):
            if Path(path).suffix == ".csv":
                raise KeyboardInterrupt                             # the run stops as the tape is about to be written
            real(path, text)

        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00")])
            with mock.patch.object(all_markets, "_write", stopping), self.assertRaises(KeyboardInterrupt):
                fetch(FakeReader(self.handler(live, events, archive=archive)), folder)
            self.assertFalse(tape_path(folder, "AAA-1").exists())
            self.assertEqual([(line["status"], line["historical_prints"]) for line in self.ticker_lines(folder)], [("saved", 1)])
            meta = fetch(FakeReader(self.handler(live, events, archive=archive)), folder)
            self.assertEqual((meta["saved_this_run"], meta["tapes_saved"], meta["tapes_with_archived_prints"]), (1, 1, 1))
            self.assertEqual([line["status"] for line in self.ticker_lines(folder)], ["saved", "saved"])
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["trade_id"] for row in csv.DictReader(handle)], ["old", "t0"])

    def test_a_print_both_endpoints_hold_must_agree_in_both_or_the_market_fails(self):
        events = {"AAA-E": {"event_ticker": "AAA-E"}}
        shared = trade("AAA-1", FIRST - 10, True, 2, 0.5, "both")
        block = {**trade("AAA-1", FIRST - 20, False, 5, 0.4, "block"), "is_block_trade": True}
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "t0"), shared, block]                     # 1 + 2 + 5 contracts
        old = trade("AAA-1", FIRST - 50, False, 4, 0.3, "old")
        respelled = {**shared, "created_time": iso(FIRST - 10).replace("Z", ".000Z"), "count_fp": "2.0", "yes_price_dollars": "0.50"}
        cases = {
            "the same copies": ([shared, block, old], "saved", 2),
            "spelled otherwise": ([respelled, block, old], "saved", 2),
            "repeated across the archive's pages": ([shared, old, shared], "saved", 1),
            "another size": ([{**shared, "count_fp": "3.00"}, old], 1, None),
            "another price": ([{**shared, "yes_price_dollars": "0.5100"}, old], 1, None),
            "another side": ([{**shared, "taker_outcome_side": "no"}, old], 1, None),
            "another time": ([{**shared, "created_time": iso(FIRST - 11)}, old], 1, None),
            "a block trade only there": ([{**shared, "is_block_trade": True}, old], 1, None),
            "a block trade of another size": ([{**block, "count_fp": "6.00"}, old], 1, None),
            "a block trade not one there": ([{**block, "is_block_trade": False}, old], 1, None),
        }
        for label, (older, status, in_both) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", "12.00")])                       # 1 + 2 + 5 + 4, each print once
                fetch(FakeReader(self.handler({"AAA-1": live}, events, archive={"AAA-1": older})), folder)
                line = self.ticker_lines(folder)[0]
                if status == "saved":
                    self.assertEqual((line["status"], line["prints_in_both"], line["historical_prints"]), ("saved", in_both, 1))
                else:
                    self.assertEqual((line["status"], line["reason"], line["live_contracts"]), ("failed", f"{status} {all_markets.DIFFERING}", "8.00"))
                    self.assertFalse(tape_path(folder, "AAA-1").exists())

    def test_live_prints_beyond_the_listed_volume_leave_the_market_after_two_runs(self):
        tapes = {"AAA-1": [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(3)]}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00")])
            for run in range(3):
                reader = FakeReader(self.handler(tapes, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": tapes["AAA-1"]}))
                fetch(reader, folder)
                trades = [path for path, params in reader.calls if path in all_markets.TRADE_SOURCES]
                self.assertEqual(trades, ["/markets/trades"] * 2 if run < 2 else [])          # never the archive; nothing after two runs
            self.assertEqual(all_markets._settled_failures(folder, 2000), {"AAA-1": "volume did not match twice"})
            self.assertEqual([(line["historical_pages"], line["live_contracts"]) for line in self.ticker_lines(folder)], [(0, "3.00")] * 2)

    def test_a_tape_already_beyond_the_listed_volume_at_the_cap_is_over_the_cap(self):
        live = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(4)]          # two pages, more after the first
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "1.00")])                                         # the first page already holds 2
            reader = FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": live}))
            fetch(reader, folder, max_pages=1)
            line = self.ticker_lines(folder)[0]
            self.assertEqual((line["status"], line["pages"], line["historical_pages"]), ("over the page cap", 1, 0))
            self.assertFalse([path for path, params in reader.calls if path == "/historical/trades"])

    def test_a_tape_beyond_the_listed_volume_when_the_cap_is_reached_in_the_archive_is_over_the_cap(self):
        live = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(2)]          # one page, 2 contracts
        older = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(2, 8)]      # three pages
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "3.00")])                                         # 2 live + 2 archived > 3
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder, max_pages=2)
            line = self.ticker_lines(folder)[0]
            self.assertEqual((line["status"], line["pages"], line["historical_pages"]), ("over the page cap", 2, 1))

    def test_a_live_tape_read_to_its_end_in_exactly_the_cap_and_beyond_the_volume_is_a_mismatch(self):
        live = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(4)]          # two pages, the second the last
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "3.00")])
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": live})), folder, max_pages=2)
            line = self.ticker_lines(folder)[0]
            self.assertEqual((line["status"], line["reason"], line["historical_pages"]),
                             ("failed", "the prints add up to 4.00 contracts and the listing to 3.00", 0))

    def test_an_empty_live_page_that_names_a_cursor_still_reads_the_archive_from_its_start(self):
        live = [trade("AAA-1", FIRST - index, True, 1, 0.5, f"t{index}") for index in range(2)]
        older = [trade("AAA-1", FIRST - 100 - index, True, 1, 0.5, f"o{index}") for index in range(3)]
        base = self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})

        def answer(path, params):
            if path == "/markets/trades" and params.get("cursor") is None:
                return {"trades": live, "cursor": "2"}
            if path == "/markets/trades" and params.get("cursor") == "2":
                return {"trades": [], "cursor": "4"}                     # an empty last page that still names a cursor
            return base(path, params)

        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "5.00")])
            reader = FakeReader(answer)
            self.assertEqual(fetch(reader, folder)["saved_this_run"], 1)
            self.assertEqual([params.get("cursor") for path, params in reader.calls if path == "/historical/trades"], [None, "2"])
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["trade_id"] for row in csv.DictReader(handle)], ["o2", "o1", "o0", "t1", "t0"])

    def test_a_tape_with_archived_prints_is_sorted_by_parsed_time_not_by_its_text(self):
        # 10.25 s is after 10 s, but "...10.25Z" sorts before "...10Z" as text; the venue trims its fractions to 3 to 6 digits.
        live = [{**trade("AAA-1", FIRST, True, 1, 0.5, "late"), "created_time": "2026-10-10T00:00:10.25Z"}]
        older = [{**trade("AAA-1", FIRST, True, 1, 0.5, "early"), "created_time": "2026-10-10T00:00:10Z"}]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00")])
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["trade_id"] for row in csv.DictReader(handle)], ["early", "late"])

    def test_prints_of_one_instant_keep_the_live_only_order_when_archived_prints_are_sorted_in(self):
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "a"), trade("AAA-1", FIRST, True, 1, 0.5, "b")]       # one instant, venue order a, b
        older = [trade("AAA-1", FIRST - 50, True, 1, 0.5, "old")]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "3.00"), self.drawn("AAA-2", "2.00")])
            fetch(FakeReader(self.handler({"AAA-1": live, "AAA-2": [{**item, "ticker": "AAA-2"} for item in live]},
                                          {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                archived = [row["trade_id"] for row in csv.DictReader(handle)]
            with open(tape_path(folder, "AAA-2"), newline="") as handle:
                live_only = [row["trade_id"] for row in csv.DictReader(handle)]
            self.assertEqual((live_only, archived), (["b", "a"], ["old", "b", "a"]))

    def test_a_tape_from_the_live_endpoint_alone_is_the_venues_order_reversed_even_out_of_time_order(self):
        # As before the amendment: only a tape with archived prints is sorted by time.
        live = [trade("AAA-1", FIRST - 10, True, 1, 0.5, "a"), trade("AAA-1", FIRST, True, 1, 0.5, "b"), trade("AAA-1", FIRST - 20, True, 1, 0.5, "c")]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "3.00")])
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}})), folder)
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["trade_id"] for row in csv.DictReader(handle)], ["c", "b", "a"])

    def test_the_meta_counts_only_archived_tapes_on_disk(self):
        live, older = [trade("AAA-1", FIRST, True, 1, 0.5, "t0")], [trade("AAA-1", FIRST - 50, True, 1, 0.5, "old")]
        base = self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00")])
            self.assertEqual(fetch(FakeReader(base), folder)["tapes_with_archived_prints"], 1)
            tape_path(folder, "AAA-1").unlink()
            failing = lambda path, params: FlowError(all_markets.RETRYABLE) if path == "/historical/trades" else base(path, params)  # noqa: E731
            meta = fetch(FakeReader(failing), folder)
            self.assertEqual((meta["tapes_saved"], meta["tapes_with_archived_prints"]), (0, 0))

    def test_the_progress_line_names_the_archived_pages(self):
        live, older, said = [trade("AAA-1", FIRST, True, 1, 0.5, "t0")], [trade("AAA-1", FIRST - 50, True, 1, 0.5, "old")], []
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00"), self.drawn("AAA-2", "1.00")])
            fetch(FakeReader(self.handler({"AAA-1": live, "AAA-2": [trade("AAA-2", FIRST, True, 1, 0.5, "u0")]}, {"AAA-E": {"event_ticker": "AAA-E"}},
                                          archive={"AAA-1": older})), folder, progress=said.append)
        self.assertEqual(said, ["AAA-1: 2 prints in 2 pages, 1 of them archived", "AAA-2: 1 prints in 1 pages"])

    def test_a_close_time_sample_json_holds_as_a_float_is_saved_as_whole_seconds_that_read_prints_reads(self):
        # draw writes close_ts as _stamp's float; a tape whose slot_ts read '...0.0' would be refused by read_prints for good.
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [{**self.drawn("AAA-1", "1.00"), "close_ts": float(FIRST + 60)}])
            fetch(FakeReader(self.handler({"AAA-1": [trade("AAA-1", FIRST, True, 1, 0.5, "t0")]}, {"AAA-E": {"event_ticker": "AAA-E"}})), folder)
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["slot_ts"] for row in csv.DictReader(handle)], [str(FIRST + 60)])
            self.assertEqual([item.slot for item in read_prints(tape_path(folder, "AAA-1"))], [FIRST + 60])

    def test_every_live_print_the_archive_also_holds_is_compared_the_newest_included(self):
        live = [trade("AAA-1", FIRST - 10 * index, True, 1, 0.5, f"t{index}") for index in range(3)]     # t0, the newest, to t2
        old = trade("AAA-1", FIRST - 100, True, 1, 0.5, "old")
        cases = {"the same copies": (live + [old], ("saved", 3, 1)),
                 "the newest differs": ([{**live[0], "yes_price_dollars": "0.5100"}] + live[1:] + [old], ("failed", f"1 {all_markets.DIFFERING}"))}
        for label, (older, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", "4.00")])
                fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
                line = self.ticker_lines(folder)[0]
                got = (line["status"], line["prints_in_both"], line["historical_prints"]) if line["status"] == "saved" else (line["status"], line["reason"])
                self.assertEqual(got, expected)

    def test_a_print_whose_block_flag_is_the_text_false_or_absent_is_not_a_block_trade(self):
        spelled = {**trade("AAA-1", FIRST, True, 1, 0.5, "text"), "is_block_trade": "false"}
        absent = trade("AAA-1", FIRST - 10, True, 1, 0.5, "absent")
        del absent["is_block_trade"]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00")])
            fetch(FakeReader(self.handler({"AAA-1": [spelled, absent]}, {"AAA-E": {"event_ticker": "AAA-E"}})), folder)
            line = self.ticker_lines(folder)[0]
            self.assertEqual((line["status"], line["prints"], line["block_trades_left_out"]), ("saved", 2, 0))

    def test_a_block_trade_the_live_endpoint_repeats_is_compared_with_the_archives_copy_and_only_there(self):
        block = {**trade("AAA-1", FIRST - 20, False, 5, 0.4, "block"), "is_block_trade": True}
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "t0"), block, dict(block)]          # pages [t0, block], [block]
        old = trade("AAA-1", FIRST - 50, False, 4, 0.3, "old")
        cases = {"not archived": ([old], ("saved", 0)), "the same copy archived": ([dict(block), old], ("saved", 1)),
                 "archived with another size": ([{**block, "count_fp": "6.00"}, old], ("failed", f"1 {all_markets.DIFFERING}"))}
        for label, (older, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", "10.00")])                     # 1 + 5 + 4, each print once
                fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
                line = self.ticker_lines(folder)[0]
                self.assertEqual((line["status"], line.get("prints_in_both", line.get("reason"))), expected)

    def test_a_block_trade_the_archive_repeats_across_its_pages_is_compared_and_counted_once(self):
        shared = {**trade("AAA-1", FIRST - 20, False, 5, 0.4, "shared"), "is_block_trade": True}      # held by both endpoints
        only = {**trade("AAA-1", FIRST - 60, False, 7, 0.4, "only"), "is_block_trade": True}           # held by the archive alone
        old = trade("AAA-1", FIRST - 50, False, 4, 0.3, "old")
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "t0"), shared]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "17.00")])                         # 1 + 5 + 7 + 4
            archive = {"AAA-1": [shared, only, dict(shared), dict(only), old]}          # pages [shared, only], [shared, only], [old]
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive=archive)), folder)
            line = self.ticker_lines(folder)[0]
            self.assertEqual((line["status"], line["prints_in_both"], line["historical_prints"], line["block_trades_left_out"]),
                             ("saved", 1, 2, 2))

    def test_a_differing_print_fails_the_market_as_differing_even_when_the_volume_does_not_add_up(self):
        shared = trade("AAA-1", FIRST - 10, True, 2, 0.5, "both")
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "t0"), shared]
        older = [{**shared, "count_fp": "3.00"}, trade("AAA-1", FIRST - 50, False, 4, 0.3, "old")]
        for listed in ("8.00", "100.00"):                                              # 1 + 2 + 4 is 7: the volume misses too
            with self.subTest(listed=listed), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", listed)])
                fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
                line = self.ticker_lines(folder)[0]
                self.assertEqual((line["status"], line["reason"]), ("failed", f"1 {all_markets.DIFFERING}"))

    def test_each_differing_print_is_counted_once_however_often_the_archive_repeats_it(self):
        shared = trade("AAA-1", FIRST - 10, True, 2, 0.5, "both")
        other = trade("AAA-1", FIRST - 15, False, 3, 0.6, "other")
        block = {**trade("AAA-1", FIRST - 20, False, 5, 0.4, "block"), "is_block_trade": True}
        old = trade("AAA-1", FIRST - 50, False, 4, 0.3, "old")
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "t0"), shared, other, block]
        cases = {"a print the archive calls a block trade, twice": ([{**shared, "is_block_trade": True}, old, {**shared, "is_block_trade": True}], 1),
                 "a block trade the archive does not call one, twice": ([{**block, "is_block_trade": False}, old, {**block, "is_block_trade": False}], 1),
                 "another size, twice": ([{**shared, "count_fp": "9.00"}, old, {**shared, "count_fp": "9.00"}], 1),
                 "two prints that differ": ([{**shared, "count_fp": "9.00"}, {**other, "taker_outcome_side": "yes"}, old], 2)}
        for label, (older, count) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", "15.00")])                     # 1 + 2 + 3 + 5 + 4
                fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
                self.assertEqual(self.ticker_lines(folder)[0]["reason"], f"{count} {all_markets.DIFFERING}")

    def test_each_market_of_a_run_is_compared_on_its_own(self):
        tapes, archive = {}, {}
        for ticker, differ in (("AAA-1", True), ("AAA-2", False), ("AAA-3", False)):
            shared = trade(ticker, FIRST - 10, True, 2, 0.5, f"{ticker}-both")
            tapes[ticker] = [trade(ticker, FIRST, True, 1, 0.5, f"{ticker}-t0"), shared]
            archive[ticker] = [{**shared, "count_fp": "3.00"} if differ else shared, trade(ticker, FIRST - 50, False, 4, 0.3, f"{ticker}-old")]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn(ticker, "7.00") for ticker in tapes])
            fetch(FakeReader(self.handler(tapes, {"AAA-E": {"event_ticker": "AAA-E"}}, archive=archive)), folder)
            got = [(line["ticker"], line["status"], line.get("prints_in_both"), line.get("reason")) for line in self.ticker_lines(folder)]
            self.assertEqual(got, [("AAA-1", "failed", None, f"1 {all_markets.DIFFERING}"), ("AAA-2", "saved", 1, None),
                                   ("AAA-3", "saved", 1, None)])

    def test_a_tape_that_reaches_the_page_cap_in_the_archive_is_over_the_cap_whatever_its_copies(self):
        shared = trade("AAA-1", FIRST - 10, True, 2, 0.5, "both")
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "t0"), shared]
        older = [{**shared, "count_fp": "3.00"}] + [trade("AAA-1", FIRST - 50 - index, False, 1, 0.3, f"old{index}") for index in range(5)]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "9.00")])                          # 1 + 2 + 5 + 1 more than the archive gives
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder, max_pages=2)
            line = self.ticker_lines(folder)[0]
            self.assertEqual((line["status"], line["pages"], line["historical_pages"], line["live_contracts"], "reason" in line),
                             ("over the page cap", 2, 1, "3.00", False))

    def test_an_archive_only_and_a_live_only_print_of_one_instant_are_saved_archive_first(self):
        live, older = [trade("AAA-1", FIRST, True, 1, 0.5, "L")], [trade("AAA-1", FIRST, True, 1, 0.5, "H")]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.sample(folder, [self.drawn("AAA-1", "2.00")])
            fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": older})), folder)
            with open(tape_path(folder, "AAA-1"), newline="") as handle:
                self.assertEqual([row["trade_id"] for row in csv.DictReader(handle)], ["H", "L"])

    def test_an_archive_copy_that_could_not_be_saved_fails_the_market_with_its_own_reason(self):
        shared = trade("AAA-1", FIRST - 10, True, 2, 0.5, "both")
        live = [trade("AAA-1", FIRST, True, 1, 0.5, "t0"), shared]
        old = trade("AAA-1", FIRST - 50, False, 4, 0.3, "old")
        for label, copy in {"another ticker": {**shared, "ticker": "AAA-9"}, "a time without a zone": {**shared, "created_time": "1970-01-12T17:59:50"}}.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                self.sample(folder, [self.drawn("AAA-1", "7.00")])
                fetch(FakeReader(self.handler({"AAA-1": live}, {"AAA-E": {"event_ticker": "AAA-E"}}, archive={"AAA-1": [copy, old]})), folder)
                line = self.ticker_lines(folder)[0]
                self.assertEqual(line["status"], "failed")
                self.assertNotIn(all_markets.DIFFERING, line["reason"])

    def test_the_tape_on_disk_is_the_last_saved_lines(self):
        lines = {"archived, then from the live endpoint alone": ([{"historical_prints": 3}, {"historical_prints": 0}], set()),
                 "from the live endpoint alone, then archived": ([{"historical_prints": 0}, {"historical_prints": 3}], {"AAA-1"})}
        for label, (saves, expected) in lines.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                log = [{"ticker": "AAA-1", "status": "saved", "pages": 1, "historical_pages": 1, **save} for save in saves]
                (folder / "fetch_log.jsonl").write_text("".join(json.dumps(line) + "\n" for line in log))
                self.assertEqual(all_markets._archived(folder), expected)
                self.assertEqual(all_markets._last_saved(folder)["AAA-1"]["historical_prints"], saves[-1]["historical_prints"])


class FeeTests(TestCase):
    def drawn(self, series="BBB"):
        return {"event": "E", "series": series, "open_time": iso(FIRST), "close_ts": float(FIRST + 3600)}

    def change(self, moment, kind="quadratic_with_maker_fees", multiplier=1, series="BBB", name="c"):
        return {"id": f"{name}{moment}", "series_ticker": series, "fee_type": kind, "fee_multiplier": multiplier, "scheduled_ts": iso(moment)}

    def test_the_event_then_the_fee_history_then_the_series_listing(self):
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, [], {}), (0.0175, "series"))
        self.assertEqual(maker_rate(self.drawn("AAA"), BY_TICKER, [], {"E": {"error": "failed"}}), (0.0, "series"))
        override = {"E": {"series_ticker": "AAA", "fee_type_override": "quadratic_with_maker_fees", "fee_multiplier_override": "0.5"}}
        self.assertEqual(maker_rate(self.drawn("AAA"), BY_TICKER, [], override), (0.0175 * 0.5, "event"))
        before = [self.change(FIRST - 10), self.change(FIRST - 99, kind="quadratic")]
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, before, {}), (0.0175, "fee history"))
        # A change after the close: the market paid the fee of the last change before it opened.
        later = [self.change(FIRST - 10, kind="quadratic"), self.change(FIRST + 7200)]
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, later, {}), (0.0, "fee history"))
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, [self.change(FIRST - 10, series="AAA")], {}), (0.0175, "series"))

    def test_changes_after_the_listing_do_not_count_and_a_repeated_fee_is_no_change(self):
        listed = FIRST + 10_000
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, [self.change(FIRST + 20_000, kind="quadratic")], {}, listed), (0.0175, "series"))
        with self.assertRaises(TripError):                       # after the close, before the listing: the fee before it is not known
            maker_rate(self.drawn(), BY_TICKER, [self.change(FIRST + 7200, kind="quadratic")], {}, listed)
        same = [self.change(FIRST - 10), self.change(FIRST + 1800, name="again")]
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, same, {}), (0.0175, "fee history"))
        with self.assertRaises(TripError):                       # a real change while the market was open
            maker_rate(self.drawn(), BY_TICKER, same + [self.change(FIRST + 1900, kind="quadratic")], {})
        with self.assertRaisesRegex(TripError, "no readable time"):
            maker_rate(self.drawn(), BY_TICKER, [{"series_ticker": "BBB", "fee_type": "quadratic", "fee_multiplier": 1}], {}, listed)

    def test_empty_event_values_are_absent_and_a_change_at_the_close_comes_after_the_market(self):
        empty = {"E": {"series_ticker": "BBB", "fee_type_override": "", "fee_multiplier_override": None}}
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, [], empty), (0.0175, "series"))
        with self.assertRaisesRegex(TripError, "only one of"):
            maker_rate(self.drawn("AAA"), BY_TICKER, [], {"E": {"fee_type_override": "quadratic", "fee_multiplier_override": ""}})
        closing = [self.change(FIRST - 10, kind="quadratic"), self.change(FIRST + 3600)]
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, closing, {}), (0.0, "fee history"))
        with self.assertRaisesRegex(TripError, "while the market was open"):            # a second before the close it was open
            maker_rate(self.drawn(), BY_TICKER, [self.change(FIRST - 10, kind="quadratic"), self.change(FIRST + 3599)], {})
        self.assertEqual(maker_rate(self.drawn(), BY_TICKER, [self.change(FIRST)], {}), (0.0175, "fee history"))

    def test_unknown_partial_or_changing_fees_are_refused(self):
        cases = [({"E": {"fee_type_override": "quadratic"}}, [], "AAA"), ({"E": {"series_ticker": "CCC"}}, [], "AAA"),
                 ({}, [], "DDD"), ({"E": {"fee_type_override": "quadratic", "fee_multiplier_override": "-1"}}, [], "AAA"),
                 ({"E": {"fee_type_override": "quadratic", "fee_multiplier_override": "lots"}}, [], "AAA"),
                 ({}, [self.change(FIRST + 1800)], "BBB"),                        # changed while the market was open
                 ({}, [self.change(FIRST + 7200)], "BBB"),                        # its fee before the first change is not known
                 ({}, [self.change(FIRST - 10, kind="quadratic")], "BBB"),        # the history and the listing disagree
                 ({}, [{"series_ticker": "BBB", "fee_type": "quadratic"}], "BBB")]  # a change without a time
        for events, changes, series in cases:
            with self.subTest(events=events, changes=changes, series=series), self.assertRaises(TripError):
                maker_rate(self.drawn(series), BY_TICKER, changes, events)


def depth_row(series, bid, bid_size, ask, ask_size, ticker="T"):
    return (0.0, ticker, series, 100.0, bid, bid_size, ask, ask_size, bid_size, ask_size)


class PlaceTests(TestCase):
    def test_places_follow_section_six(self):
        self.assertEqual(place_in_queue([])[0], THROUGH)
        self.assertEqual(place_in_queue([depth_row("S", 0.95, 10, 0.97, 10)])[0], THROUGH)       # no book between 10 and 90 cents
        wide = [depth_row("S", 0.40, 500, 0.43, 500)] * 3 + [depth_row("S", 0.40, 500, 0.41, 500)] * 2
        self.assertEqual(place_in_queue(wide)[0], TOUCH)
        tight = [depth_row("S", 0.40, 120, 0.41, 400)] * 3 + [depth_row("S", 0.40, 500, 0.43, 500)] * 2
        rule, detail = place_in_queue(tight)
        self.assertEqual((rule, detail["median_at_best_one_cent_books"]), (queue_rule(100), 260.0))
        self.assertEqual(place_in_queue([depth_row("S", 0.40, 5, 0.41, 7)])[0], TOUCH)        # fewer than 10 at the best price
        self.assertEqual(place_in_queue([depth_row("S", 0.40, 5000, 0.41, 7000)])[0], queue_rule(1000))
        self.assertEqual(place_in_queue([depth_row("S", 0.40, 50, 0.41, 50)], queues=(10.0, 100.0))[0], queue_rule(10))
        half = [depth_row("S", 0.40, 500, 0.42, 500)] * 2 + [depth_row("S", 0.40, 120, 0.41, 400)] * 2     # exactly half wide: not mostly
        self.assertEqual(place_in_queue(half)[0], queue_rule(100))

    def test_the_confirmatory_column_is_the_result_at_settlement(self):
        # A taker sale fills a maker buy of 10 at 50 cents; nothing fills its exit; the market settles yes: 50 cents a contract.
        cells = replay([Print(0, float(FIRST), "T", False, 10.0, 0.50)], Window("S", FIRST + 60.0, 1.0), (0.01,), lot=100.0, delay=0.25,
                       queues=all_markets.QUEUES)
        filled = [cell for (step, rule, _side, band, _left), cell in cells.items() if (step, rule, band) == (0.01, TOUCH, MIDDLE) and cell[1]]
        self.assertEqual(len(filled), 1)
        self.assertEqual(len(filled[0]), 15)
        self.assertEqual((filled[0][all_markets.CONTRACTS], filled[0][all_markets.RESULT_CLOSE], filled[0][all_markets.HELD_CLOSE]), (10.0, 5.0, 5.0))
        self.assertEqual((all_markets.POINTS["close"], all_markets.FILLED_CLOSE), (all_markets.RESULT_CLOSE, all_markets.RESULT_CLOSE - 1))


class BookTests(TestCase):
    """One session: a listing per drawn series chooses its two-sided middle books, then timed batch reads of them."""

    def listed(self, ticker, bid, bid_size, ask, ask_size, day_volume="0", close=None, volume="5.00"):
        return {"ticker": ticker, "close_time": iso(close if close is not None else FIRST + 7200), "yes_bid_dollars": bid,
                "yes_bid_size_fp": bid_size, "yes_ask_dollars": ask, "yes_ask_size_fp": ask_size, "volume_24h_fp": day_volume,
                "volume_fp": volume, "status": "initialized" if ticker == "AAA-5" else "active"}

    def test_markets_of_equal_day_volume_are_chosen_by_volume_then_ticker(self):
        listing = [self.listed("AAA-1", "0.4000", "5.00", "0.4100", "5.00", "10", volume="5.00"),
                   self.listed("AAA-2", "0.4000", "5.00", "0.4100", "5.00", "10", volume="9.00"),
                   self.listed("AAA-3", "0.4000", "5.00", "0.4100", "5.00", "10", volume="5.00"),
                   self.listed("AAA-4", "0.4000", "5.00", "0.4100", "5.00", "11", volume="1.00")]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "sample.json").write_text(json.dumps({"markets": [{"series": "AAA"}]}))
            books(FakeReader(lambda path, params: {"markets": listing}), folder, reads=1, gap=60.0, per_series=3, sleep=lambda seconds: None,
                  clock=lambda: float(FIRST))
            self.assertEqual(json.loads((folder / "books_meta.json").read_text())["sessions"][0]["chosen"], {"AAA": ["AAA-4", "AAA-2", "AAA-1"]})

    def test_a_session_chooses_middle_books_and_reads_them_in_timed_batches(self):
        listings = {
            "AAA": [self.listed("AAA-1", "0.4000", "120.00", "0.4100", "400.00", "10"), self.listed("AAA-2", "0.0500", "9.00", "0.0700", "9.00", "999"),
                    self.listed("AAA-3", "0.5000", "0.00", "0.5100", "3.00", "50"), self.listed("AAA-4", "0.5500", "10.00", "0.5600", "30.00", "70"),
                    self.listed("AAA-5", "0.3000", "4.00", "0.3200", "4.00", "70"), self.listed("AAA-6", "0.6000", "1.00", "0.9500", "1.00", "80"),
                    {"ticker": "AAA-7", "yes_bid_dollars": "x"}],
            "CCC": [self.listed("CCC-1", "0.9500", "5.00", "0.9700", "5.00")],
        }
        reads = {"AAA-1": ("0.4000", "100.00", "0.4100", "300.00"), "AAA-4": ("0.5500", "0.00", "0.5600", "30.00"),
                 "AAA-5": ("0.3100", "6.00", "0.3200", "8.00")}
        clock = {"now": float(FIRST)}
        calls = []

        def answer(path, params):
            assert path == "/markets", path
            clock["now"] += 1.0
            calls.append(dict(params))
            if "series_ticker" in params:
                assert params["max_close_ts"] - params["min_close_ts"] == 7 * 24 * 3600 and params["limit"] == 1000, params
                if params["series_ticker"] == "BBB":
                    return FlowError("request kept failing")
                return {"markets": listings.get(params["series_ticker"], [])}
            asked = params["tickers"].split(",")
            assert len(asked) <= 2, asked
            return {"markets": [self.listed(ticker, *reads[ticker]) for ticker in asked] + [self.listed("ZZZ-9", "0.5", "1", "0.6", "1")]}

        def sleep(seconds):
            clock["now"] += seconds
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "sample.json").write_text(json.dumps({"markets": [{"series": "AAA"}, {"series": "BBB"}, {"series": "CCC"}, {"series": "AAA"}]}))
            batch = all_markets.BOOK_BATCH
            all_markets.BOOK_BATCH = 2
            try:
                meta = books(FakeReader(answer), folder, reads=3, gap=60.0, per_series=3, sleep=sleep, clock=lambda: clock["now"])
                clock["now"] += 6 * 3600
                books(FakeReader(answer), folder, reads=1, gap=60.0, per_series=3, sleep=sleep, clock=lambda: clock["now"])
            finally:
                all_markets.BOOK_BATCH = batch
            # AAA-2 lies below 10 cents, AAA-3 has an empty side, AAA-6 an ask above 90 cents: AAA-4, AAA-5 and AAA-1 by day volume.
            self.assertEqual(json.loads((folder / "books_meta.json").read_text())["sessions"][0]["chosen"], {"AAA": ["AAA-4", "AAA-5", "AAA-1"], "CCC": []})
            batches = [call["tickers"] for call in calls if "tickers" in call]
            self.assertEqual(batches, ["AAA-4,AAA-5", "AAA-1"] * 4)
            with open(folder / "depth.csv", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(tuple(rows[0]), all_markets.SESSION_FIELDS)
            self.assertEqual([row["ticker"] for row in rows], ["AAA-5", "AAA-1"] * 4)       # AAA-4's bid side is empty when read
            self.assertEqual([row["session"] for row in rows].count(str(float(FIRST))), 6)
            starts = [float(rows[index]["observed_ts"]) for index in (0, 2, 4)]
            self.assertTrue(all(later - earlier >= 60.0 for earlier, later in zip(starts, starts[1:])))
            self.assertEqual(len(read_depth(folder / "depth.csv")), 8)
            self.assertEqual((meta["rows"], meta["counts"]["a side empty or crossed"], meta["counts"]["markets not asked for"],
                              meta["counts"]["listed markets unreadable"], meta["series_drawn"]), (6, 3, 6, 1, 3))
            self.assertEqual(meta["failures"], [{"series": "BBB", "step": "listing", "reason": "request kept failing"}])
            self.assertEqual((meta["counts"]["chosen markets with status active"], meta["counts"]["chosen markets with status initialized"]), (2, 1))
            self.assertEqual(json.loads((folder / "books_meta.json").read_text())["sessions"][0]["statuses"],
                             {"AAA-4": "active", "AAA-5": "initialized", "AAA-1": "active"})
            self.assertNotIn("statuses", meta)
            # The second session appended to the same files.
            self.assertEqual(len(json.loads((folder / "books_meta.json").read_text())["sessions"]), 2)

    def test_a_session_after_a_stopped_one_starts_on_a_new_line(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "sample.json").write_text(json.dumps({"markets": [{"series": "AAA"}]}))
            with open(folder / "depth.csv", "w", newline="") as handle:
                csv.writer(handle).writerow(all_markets.SESSION_FIELDS)
                handle.write("1797000000.0,AAA-9,AA")                 # the last row of a stopped session, cut off
            market = self.listed("AAA-1", "0.4000", "120.00", "0.4100", "400.00", "10")
            books(FakeReader(lambda path, params: {"markets": [market]}), folder, reads=1, gap=60.0, per_series=1,
                  sleep=lambda seconds: None, clock=lambda: float(FIRST))
            with open(folder / "depth.csv", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(row["ticker"], row["session"]) for row in rows], [("AAA-9", None), ("AAA-1", str(float(FIRST)))])


class PlacesTests(TestCase):
    def write(self, folder, rows, series=("AAA", "BBB", "CCC", "DDD", "EEE"), finished=(), short=()):
        (folder / "sample.json").write_text(json.dumps({"markets": [{"series": name} for name in series]}))
        with open(folder / "depth.csv", "w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(all_markets.SESSION_FIELDS)
            writer.writerows(rows)
        sessions = [{"session": session, "reads": all_markets.BOOK_READS} for session in finished]
        sessions += [{"session": session, "reads": all_markets.BOOK_READS - 6} for session in short]
        (folder / "books_meta.json").write_text(json.dumps({"sessions": sessions}))

    def test_places_need_enough_books_from_two_counted_sessions(self):
        day = 1797033600                                  # 2026-12-12 00:00 UTC
        first, second, third = day + 20 * 3600, day + 25 * 3600, day + 26 * 3600     # the third is the second's day, an hour later
        row = lambda session, series, ticker, bid, bid_size, ask, ask_size: (session + 5, ticker, series, 900, bid, bid_size, ask, ask_size, "nan", "nan", session)  # noqa: E731
        rows = []
        for session in (first, second):
            rows += [row(session, "AAA", f"AAA-{index % 3}", 0.40, 150, 0.41, 160) for index in range(6)]
            rows += [row(session, "DDD", f"DDD-{index % 3}", 0.40, 500, 0.45, 500) for index in range(6)]
            rows += [row(session, "CCC", f"CCC-{index % 2}", 0.40, 150, 0.41, 160) for index in range(6)]
        rows += [row(first, "BBB", f"BBB-{index % 3}", 0.40, 5000, 0.41, 5000) for index in range(12)]
        rows += [row(third, "BBB", f"BBB-{index % 3}", 0.40, 5000, 0.41, 5000) for index in range(12)]     # its rows enter; the session does not count
        rows += [row(first, "EEE", f"EEE-{index % 3}", 0.95, 50, 0.96, 50) for index in range(12)]
        rows += [row(second, "EEE", f"EEE-{index % 3}", 0.95, 50, 0.96, 50) for index in range(12)]       # outside 10 to 90 cents
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.write(folder, rows, finished=(first, second, third))
            result = all_markets.places(folder)
            placed = json.loads((folder / "places.json").read_text())
            self.assertEqual(placed["sessions_counted"], [first, second])
            self.assertEqual(placed["sessions_read"], [first, second, third])
            self.assertEqual((placed["sessions_finished"], placed["rows_unreadable"]), ([first, second, third], 0))
            got = {name: (item["place"], item["enough_books"], item["middle_rows"], item["markets"], item["sessions"])
                   for name, item in placed["series"].items()}
            self.assertEqual(got, {"AAA": (queue_rule(100), True, 12, 3, 2), "BBB": (THROUGH, False, 24, 3, 1),
                                   "CCC": (THROUGH, False, 12, 2, 2), "DDD": (TOUCH, True, 12, 3, 2), "EEE": (THROUGH, False, 0, 0, 0)})
            self.assertEqual(placed["series"]["AAA"]["back"], queue_rule(300))
            self.assertEqual(result["series_with_enough_books"], 2)
            self.assertEqual(result["places_sha256"], all_markets._digest([folder / "places.json"]))
        with tempfile.TemporaryDirectory() as name:                # no books at all: every series is placed last
            folder = Path(name)
            (folder / "sample.json").write_text(json.dumps({"markets": [{"series": "AAA"}]}))
            self.assertEqual(all_markets.places(folder)["places"], {THROUGH: 1})

    def test_only_sessions_recorded_as_finished_count_and_unreadable_rows_are_left_out(self):
        day = 1797033600                                  # 2026-12-12 00:00 UTC
        first, stopped, short, later = day + 20 * 3600, day + 25 * 3600, day + 26 * 3600, day + 28 * 3600
        row = lambda session, ticker: (session + 5, ticker, "AAA", 900, 0.40, 150, 0.41, 160, "nan", "nan", session)  # noqa: E731
        rows = [row(session, f"AAA-{index % 3}") for session in (first, stopped, short, later) for index in range(6)]
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            # The stopped session left rows but no record and was the first of its day; the short one read fewer times.
            self.write(folder, rows, series=("AAA",), finished=(first, later), short=(short,))
            with open(folder / "depth.csv", "a", newline="") as handle:
                handle.write(f"{later + 9},AAA-1,AA")             # a row cut off by a stopped write
            all_markets.places(folder)
            placed = json.loads((folder / "places.json").read_text())
            self.assertEqual(placed["sessions_read"], [first, stopped, short, later])
            self.assertEqual((placed["sessions_finished"], placed["sessions_counted"]), ([first, later], [first, later]))
            self.assertEqual(placed["rows_unreadable"], 1)
            self.assertEqual(placed["rows_of_unfinished_sessions"], 12)                 # the stopped and the short sessions' rows
            self.assertEqual((placed["series"]["AAA"]["middle_rows"], placed["series"]["AAA"]["sessions"]), (12, 2))

    def test_a_series_with_exactly_ten_middle_rows_from_three_markets_and_two_sessions_has_enough_books(self):
        day = 1797033600
        first, second = day + 20 * 3600, day + 25 * 3600
        row = lambda session, ticker: (session + 5, ticker, "FFF", 900, 0.40, 150, 0.41, 160, "nan", "nan", session)  # noqa: E731
        for count, enough in ((10, True), (9, False)):
            with self.subTest(rows=count), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                rows = [row(first if index < 5 else second, f"FFF-{index % 3}") for index in range(count)]
                self.write(folder, rows, series=("FFF",), finished=(first, second))
                all_markets.places(folder)
                placed = json.loads((folder / "places.json").read_text())["series"]["FFF"]
                self.assertEqual((placed["enough_books"], placed["place"]), (enough, queue_rule(100) if enough else THROUGH))

    def test_one_step_back(self):
        self.assertEqual([all_markets.one_step_back(rule) for rule in (TOUCH, queue_rule(10), queue_rule(300), queue_rule(1000), THROUGH)],
                         [queue_rule(10), queue_rule(30), queue_rule(1000), THROUGH, THROUGH])
        with self.assertRaises(TripError):
            all_markets.one_step_back("queue_7")


def write_tape(folder, ticker, prints, close):
    path = tape_path(folder, ticker)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(TRADE_FIELDS)
        for number, item in enumerate(prints):
            writer.writerow((int(close), iso(item.seconds), ticker, "yes" if item.yes else "no", f"{item.contracts:.2f}",
                             f"{item.price:.4f}", f"{ticker}-{number}"))


def random_tape(rng, ticker, start, close, count=120):
    level, tape = rng.randrange(30, 70), []
    for seconds in sorted(rng.uniform(start, close - 1) for _ in range(count)):
        level = min(95, max(5, level + rng.choice((-2, -1, 0, 0, 1, 2))))
        tape.append(Print(0, round(seconds, 3), ticker, rng.random() < 0.5, rng.randrange(1, 20_000) / 100, level / 100))
    return tape


def sums_of(per_hour):
    return {hour: tuple(value) for hour, value in per_hour.items()}


class FrozenRuleReadingTests(TestCase):
    """The frozen rule's reading of one market's log lines, read in order as the rule's own runs (ADR-036's amendment of 2026-12-13)."""

    def read(self, lines, listed="4.00", tickers=("AAA-1",)):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "fetch_log.jsonl").write_text("".join(json.dumps({"ticker": "AAA-1", **line}) + "\n" for line in lines))
            return all_markets._frozen_rule(folder, {ticker: all_markets.Decimal(listed) for ticker in tickers})

    def test_each_attempt_counts_as_the_rules_endpoint_saw_it(self):
        beyond = {"status": "failed", "pages": 1, "historical_pages": 0, "live_contracts": "5.00",
                  "reason": "the prints add up to 5.00 contracts and the listing to 4.00"}
        unreadable = {"status": "failed", "pages": 1, "historical_pages": 0, "live_contracts": "4.00",
                      "reason": "a print lacks a usable taker side, size, price, time or ticker"}
        refused = {"status": "failed", "pages": 2, "historical_pages": 1, "live_contracts": "3.00", "reason": "request refused with status 404"}
        smaller_cap = {"status": "over the page cap", "pages": 2, "historical_pages": 0, "max_pages": 2}
        archive = all_markets.ARCHIVED
        cases = {
            "two reads beyond the listing": ([beyond, beyond], ("left", "volume did not match twice")),
            "an exact read in an attempt that failed for another reason, twice": ([unreadable, unreadable], ("left", "failed twice")),
            "a short read, then requests that kept failing before that endpoint's end": (
                [refused, {"status": "failed", "pages": 1, "historical_pages": 0, "reason": all_markets.RETRYABLE}], ("short", archive)),
            "a short read, then a refusal before that endpoint's end": (
                [refused, {"status": "failed", "pages": 0, "historical_pages": 0, "reason": "request refused with status 404"}],
                ("left", "failed twice")),
            "a save of the earlier amended format that needed the archive": (
                [{"status": "saved", "pages": 2, "historical_pages": 1, "historical_prints": 2}], ("short", archive)),
            "a union beyond the listing in the earlier amended format": (
                [{"status": "failed", "pages": 2, "historical_pages": 1, "reason": "the prints add up to 5.00 contracts and the listing to 4.00"}],
                ("short", archive)),
            "two runs over a smaller page cap": ([smaller_cap, smaller_cap], ("open", None)),
            "an attempt that read more of that endpoint than the rule's cap": (
                [{**beyond, "pages": all_markets.MAX_PAGES + 1}], ("left", "over the page cap")),
            "an attempt within the rule's cap on that endpoint, past it with the archive": (
                [{**refused, "pages": all_markets.MAX_PAGES + 1, "historical_pages": 2}], ("short", archive)),
            "an old reason whose total cannot be read": ([{"status": "failed", "pages": 1, "reason": "the prints add up to many contracts and the listing to 4.00"}],
                                                         ("open", None)),
        }
        for label, (lines, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.read(lines), {"AAA-1": expected})
        self.assertEqual(self.read([beyond], tickers=("AAA-2",)), {})                  # only the tickers it is given

    def test_a_fractional_total_is_read_as_a_decimal(self):
        self.assertEqual(self.read([{"status": "saved", "live_contracts": "136582.76", "historical_prints": 0}], listed="136582.76"),
                         {"AAA-1": ("saved", None)})
        self.assertEqual(all_markets._live_total({"status": "failed", "reason": "the prints add up to 89604.43 contracts and the listing to 136582.76"}),
                         all_markets.Decimal("89604.43"))
        for entry in ({"status": "saved", "reason": "the prints add up to 1 contracts and the listing to 2"},
                      {"status": "failed", "historical_pages": 0, "reason": "the prints add up to 1 contracts and the listing to 2"},
                      {"status": "failed", "reason": "request refused with status 404"}):
            with self.subTest(entry):
                self.assertIsNone(all_markets._live_total(entry))


class ReportTests(TestCase):
    UNSAVED = ("AAA-LOST", "CCC-OPEN", "BBB-RETRY")
    """A sample of three strata saved as ``fetch`` saves it, read against direct replays at the frozen places.

    AAA (a series stratum, 8 draws over 6 markets, one drawn twice and one lost after failing in two runs), pool:Sports (BBB, which
    pays maker fees, and AAA-B; one market failed once and is not finished) and pool:Economics (context, one market never attempted).
    One saved tape has no saved line in the log, and one (AAA-3) needed prints only the archive held. Anchored hours overlap across strata.
    """

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(cls.folder.name)
        universe, sample = root / "universe", root / "sample"
        universe.mkdir()
        (universe / "series.json").write_text(json.dumps({"series": SERIES}))
        rng = random.Random(3)
        cls.tapes, drawn = {}, []
        plan = [("AAA", "AAA", "series", hour, 2 if hour == 2 else 1) for hour in range(6)]
        plan += [("pool:Sports", "BBB", "pooled", hour, 1) for hour in (1, 3, 5, 7)] + [("pool:Sports", "AAA-B", "pooled", 8, 2)]
        plan += [("pool:Economics", "CCC", "context", hour, 1) for hour in (0, 4)]
        volumes = {"AAA": 1000.0, "pool:Sports": 5000.0, "pool:Economics": 300.0}
        hits = {"AAA": 8, "pool:Sports": 7, "pool:Economics": 4}
        categories = {"AAA": "Sports", "AAA-B": "Sports", "BBB": "Sports", "CCC": "Economics"}
        for number, (stratum, name, kind, hour, times) in enumerate(plan):
            close = FIRST + hour * HOUR + 1800
            ticker = f"{name}-{number}"
            tape = random_tape(rng, ticker, close - 3000, close, count=160)
            cls.tapes[ticker] = tape
            write_tape(sample, ticker, tape, close)
            volume = 10.0 + 7 * number
            drawn.append({"ticker": ticker, "event": f"{name}-E{number}", "series": name, "category": categories[name], "stratum": stratum,
                          "kind": kind, "anchor_hour": FIRST // HOUR + hour, "hits": times, "stratum_hits": hits[stratum],
                          "stratum_volume": volumes[stratum], "volume": volume, "volume_fp": f"{volume:.2f}",
                          "weight": times * volumes[stratum] / (hits[stratum] * volume), "open_time": iso(close - 3000), "close_ts": float(close),
                          "close_time": iso(close), "result": "yes" if number % 2 else "no", "settlement": float(number % 2),
                          "price_level_structure": "linear_cent", "fetch_rank": number})
        lost = {**drawn[0], "ticker": "AAA-LOST", "hits": 1, "fetch_rank": 90}
        unseen = {**drawn[-1], "ticker": "CCC-OPEN", "hits": 1, "fetch_rank": 91}
        retry = {**drawn[6], "ticker": "BBB-RETRY", "hits": 1, "fetch_rank": 92}
        drawn += [lost, unseen, retry]
        strata = {name: {"kind": kind, "category": category, "series": members, "markets": 50, "volume": volumes[name], "anchored_hours": 9,
                         "expected_hours": 9.0, "hits": hits[name]}
                  for name, kind, category, members in (("AAA", "series", "Sports", ["AAA"]), ("pool:Sports", "pooled", "Sports", ["AAA-B", "BBB"]),
                                                         ("pool:Economics", "context", "Economics", ["CCC"]))}
        (sample / "sample.json").write_text(json.dumps({
            "universe": str(universe), "first_ts": FIRST, "last_ts": LAST, "draw": {}, "listed": 99, "kept": 50, "left_out": {},
            "rule": {"file": "x", "sha256": None}, "listing_sha256": "y", "strata": strata, "series": {}, "markets": drawn}))
        cls.events = {"AAA-E0": {"series_ticker": "AAA", "fee_keys": ["fee_multiplier_override", "fee_type_override"],
                                 "fee_type_override": "quadratic_with_maker_fees", "fee_multiplier_override": "1"}}
        (sample / "events.json").write_text(json.dumps(cls.events))
        log = [{"ticker": item["ticker"], "status": "saved", **({"historical_pages": 1, "historical_prints": 4} if item["ticker"] == "AAA-3" else {})}
               for item in drawn if item["ticker"] not in cls.UNSAVED + ("AAA-1",)]
        log.insert(3, {"ticker": "AAA-LOST", "status": "failed", "reason": "trade row has an invalid side, size, price or ticker"})
        log.insert(5, {"ticker": "BBB-RETRY", "status": "failed", "reason": "request kept failing"})
        log.insert(7, {"ticker": "BBB-RETRY", "status": "failed", "reason": "request kept failing"})
        log.insert(9, {"ticker": "AAA-LOST", "status": "failed", "reason": "the prints add up to 3 contracts and the listing to 4", "historical_pages": 1})
        (sample / "fetch_log.jsonl").write_text("".join(json.dumps(line) + "\n" for line in log) + '{"ticker": "cut off')
        (sample / "fee_changes.jsonl").write_text(json.dumps({"at": 1.0, "changes": []}) + "\n" + '{"at": 2.0, "chan')
        cls.places = {"AAA": (queue_rule(100), queue_rule(300)), "AAA-B": (TOUCH, queue_rule(10)), "BBB": (THROUGH, THROUGH),
                      "CCC": (TOUCH, queue_rule(10))}
        (sample / "places.json").write_text(json.dumps({"series": {name: {"place": place, "back": back} for name, (place, back) in cls.places.items()}}))
        cls.sample, cls.drawn = sample, drawn
        cls.result = report(sample, thresholds=(0.01, 0.02), resamples=300)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_once_fetching_has_stopped_a_market_whose_requests_still_fail_can_be_counted_lost(self):
        self.assertFalse(self.result["settings"]["still_failing_lost"])
        self.assertEqual(self.result["markets"]["not finished"], 1)                     # BBB-RETRY: fetch would try it again
        stopped = report(self.sample, thresholds=(0.01, 0.02), resamples=300, still_failing_lost=True)
        self.assertTrue(stopped["settings"]["still_failing_lost"])
        self.assertNotIn("not finished", stopped["markets"])
        self.assertEqual(stopped["markets"]["lost_by_reason"]["requests kept failing when fetching stopped"], 1)
        self.assertIn({"ticker": "BBB-RETRY", "stratum": "pool:Sports", "reason": "requests kept failing when fetching stopped"},
                      stopped["markets"]["lost_markets"])
        self.assertEqual(stopped["markets"]["lost_by_reason"]["failed twice"], 1)       # AAA-LOST stays lost for its own reason

    def test_only_a_market_whose_last_failure_was_requests_that_kept_failing_counts_lost_at_the_stop(self):
        with tempfile.TemporaryDirectory() as name:
            copy = Path(name) / "sample"
            shutil.copytree(self.sample, copy)
            with open(copy / "fetch_log.jsonl", "a") as handle:      # one refusal each, after BBB-RETRY's two that kept failing
                handle.write("\n" + json.dumps({"ticker": "CCC-OPEN", "status": "failed", "reason": "request refused with status 404"}) + "\n")
                handle.write(json.dumps({"ticker": "BBB-RETRY", "status": "failed", "reason": "request refused with status 404"}) + "\n")
            stopped = report(copy, thresholds=(0.01, 0.02), resamples=60, still_failing_lost=True)
        self.assertEqual(stopped["markets"]["not finished"], 2)                         # fetch would try each once more
        self.assertNotIn("requests kept failing when fetching stopped", stopped["markets"]["lost_by_reason"])

    def test_at_the_stop_a_settled_market_keeps_its_reason_and_event_lines_are_not_markets(self):
        with tempfile.TemporaryDirectory() as name:
            copy = Path(name) / "sample"
            shutil.copytree(self.sample, copy)
            with open(copy / "fetch_log.jsonl", "a") as handle:
                handle.write("\n" + json.dumps({"ticker": "AAA-LOST", "status": "failed", "reason": "request kept failing"}) + "\n")
                handle.write(json.dumps({"event": "CCC-E9", "status": "failed", "error": "request kept failing"}) + "\n")
            stopped = report(copy, thresholds=(0.01, 0.02), resamples=60, still_failing_lost=True)
        self.assertEqual(stopped["markets"]["lost_by_reason"]["failed twice"], 1)                       # AAA-LOST, settled before
        self.assertEqual(stopped["markets"]["lost_by_reason"]["requests kept failing when fetching stopped"], 1)    # BBB-RETRY only

    def test_a_tape_over_a_smaller_page_cap_than_the_rules_is_not_lost(self):
        smaller = all_markets.MAX_PAGES - 1
        over = {"ticker": "CCC-OPEN", "status": "over the page cap", "pages": smaller, "volume_fp": "9.00"}
        with tempfile.TemporaryDirectory() as name:
            copy = Path(name) / "sample"
            shutil.copytree(self.sample, copy)
            with open(copy / "fetch_log.jsonl", "a") as handle:      # requests that kept failing, then a run at a smaller cap
                handle.write("\n" + json.dumps({"ticker": "CCC-OPEN", "status": "failed", "reason": "request kept failing"}) + "\n")
                handle.write(json.dumps({**over, "max_pages": smaller}) + "\n")
            small = report(copy, thresholds=(0.01, 0.02), resamples=60)
            stopped = report(copy, thresholds=(0.01, 0.02), resamples=60, still_failing_lost=True)
            with open(copy / "fetch_log.jsonl", "a") as handle:
                handle.write(json.dumps({**over, "max_pages": all_markets.MAX_PAGES}) + "\n")
            capped = report(copy, thresholds=(0.01, 0.02), resamples=60)
        self.assertEqual(small["markets"]["not finished"], 2)            # BBB-RETRY and CCC-OPEN: fetch at the rule's cap would try it
        self.assertNotIn("over the page cap", small["markets"]["lost_by_reason"])
        self.assertEqual(stopped["markets"]["not finished"], 1)          # CCC-OPEN's last attempt read its pages: it is not still failing
        self.assertEqual(stopped["markets"]["lost_by_reason"]["requests kept failing when fetching stopped"], 1)    # BBB-RETRY
        self.assertEqual(capped["markets"]["lost_by_reason"]["over the page cap"], 1)
        self.assertEqual(capped["markets"]["not finished"], 1)

    def test_read_live_only_a_tape_that_needed_archived_prints_and_mismatches_before_the_archive_are_lost(self):
        self.assertFalse(self.result["settings"]["live_only"])
        with tempfile.TemporaryDirectory() as name:
            copy = Path(name) / "sample"
            shutil.copytree(self.sample, copy)
            with open(copy / "fetch_log.jsonl", "a") as handle:      # two runs before the amendment, which read only /markets/trades
                handle.write("\n")
                for _ in range(2):
                    handle.write(json.dumps({"ticker": "CCC-OPEN", "status": "failed", "reason": "the prints add up to 1 contracts and the listing to 2"}) + "\n")
            amended = report(copy, thresholds=(0.01, 0.02), resamples=60)
            live = report(copy, thresholds=(0.01, 0.02), resamples=60, live_only=True)
        self.assertEqual((amended["markets"]["not finished"], amended["markets"]["replayed"], amended["markets"]["lost_by_reason"]),
                         (2, 13, {"failed twice": 1}))                      # fetch would read CCC-OPEN again, with the archive
        self.assertTrue(live["settings"]["live_only"])
        self.assertEqual(live["markets"]["lost_by_reason"], {"failed twice": 1, "volume did not match twice": 1, all_markets.ARCHIVED: 1})
        self.assertEqual((live["markets"]["replayed"], live["markets"]["not finished"], live["markets"]["replayed_with_archived_prints"]), (12, 1, 0))
        self.assertIn({"ticker": "AAA-3", "stratum": "AAA", "reason": all_markets.ARCHIVED}, live["markets"]["lost_markets"])
        self.assertEqual(live["reading"]["strata"]["AAA"]["hits_lost"], 2)

    def copy_with_lines(self, folder, lines, drop=None):
        """A copy of the fixture whose log gains ``lines`` and loses ``drop``'s saved line."""
        copy = Path(folder) / "sample"
        shutil.copytree(self.sample, copy)
        kept = [text for text in (copy / "fetch_log.jsonl").read_text().splitlines()
                if text.strip() and not (drop and f'"ticker": "{drop}", "status": "saved"' in text)]
        (copy / "fetch_log.jsonl").write_text("\n".join(kept + [json.dumps(line) for line in lines]) + "\n")
        return copy

    def test_read_live_only_a_market_the_rule_left_is_lost_even_when_a_later_run_saved_it_from_the_live_endpoint(self):
        listed = next(item["volume_fp"] for item in self.drawn if item["ticker"] == "AAA-2")
        mismatch = {"ticker": "AAA-2", "status": "failed", "reason": "the prints add up to 1 contracts and the listing to 2", "pages": 1}
        saved = {"ticker": "AAA-2", "status": "saved", "pages": 1, "historical_pages": 0, "live_contracts": listed, "historical_prints": 0,
                 "prints_in_both": 0}
        with tempfile.TemporaryDirectory() as name:
            copy = self.copy_with_lines(name, [mismatch, mismatch, saved], drop="AAA-2")
            amended = report(copy, thresholds=(0.01, 0.02), resamples=60)
            live = report(copy, thresholds=(0.01, 0.02), resamples=60, live_only=True)
        self.assertEqual((amended["markets"]["replayed"], amended["markets"]["lost_by_reason"]), (13, {"failed twice": 1}))
        self.assertIn({"ticker": "AAA-2", "stratum": "AAA", "reason": "volume did not match twice"}, live["markets"]["lost_markets"])
        self.assertEqual(live["markets"]["lost_by_reason"], {"failed twice": 1, "volume did not match twice": 1, all_markets.ARCHIVED: 1})

    def test_read_live_only_an_attempt_whose_live_prints_fell_short_loses_the_market_whatever_came_after(self):
        listed = float(next(item["volume_fp"] for item in self.drawn if item["ticker"] == "CCC-OPEN"))
        short, beyond = f"{listed - 1:.2f}", f"{listed + 1:.2f}"
        failed = {"ticker": "CCC-OPEN", "status": "failed", "pages": 1, "historical_pages": 0}
        cases = {   # CCC-OPEN's log line: (default, with --still-failing-lost, --live-only, --live-only --still-failing-lost)
            "the archive kept failing": ({**failed, "reason": all_markets.RETRYABLE, "live_contracts": short},
                                         ("not finished", "requests kept failing when fetching stopped", all_markets.ARCHIVED, all_markets.ARCHIVED)),
            "the archive refused": ({**failed, "reason": "request refused with status 404", "live_contracts": short},
                                    ("not finished", "not finished", all_markets.ARCHIVED, all_markets.ARCHIVED)),
            "both endpoints fell short": ({**failed, "reason": "the prints add up to 1 contracts and the listing to 2", "historical_pages": 1,
                                           "live_contracts": short},
                                          ("not finished", "not finished", all_markets.ARCHIVED, all_markets.ARCHIVED)),
            "the live prints went beyond": ({**failed, "reason": "the prints add up to 1 contracts and the listing to 2", "live_contracts": beyond},
                                            ("not finished",) * 4),
            "the live endpoint kept failing": ({**failed, "reason": all_markets.RETRYABLE},
                                               ("not finished", "requests kept failing when fetching stopped", "not finished",
                                                "requests kept failing when fetching stopped")),
            "over the cap in the archive": ({"ticker": "CCC-OPEN", "status": "over the page cap", "max_pages": all_markets.MAX_PAGES, "pages": 9,
                                             "historical_pages": 4, "live_contracts": short, "volume_fp": f"{listed:.2f}"},
                                            ("over the page cap", "over the page cap", all_markets.ARCHIVED, all_markets.ARCHIVED)),
            "a short read before the amendment": ({"ticker": "CCC-OPEN", "status": "failed", "pages": 1,
                                                   "reason": f"the prints add up to {short} contracts and the listing to {listed:.2f}"},
                                                  ("not finished", "not finished", all_markets.ARCHIVED, all_markets.ARCHIVED)),
            "a read beyond the listing before the amendment": ({"ticker": "CCC-OPEN", "status": "failed", "pages": 1,
                                                                "reason": f"the prints add up to {beyond} contracts and the listing to {listed:.2f}"},
                                                               ("not finished",) * 4),
            "saved, then stopped before its tape": ({"ticker": "CCC-OPEN", "status": "saved", "pages": 2, "historical_pages": 1, "live_contracts": short,
                                                     "historical_prints": 1, "prints_in_both": 0},
                                                    ("not finished", "not finished", all_markets.ARCHIVED, all_markets.ARCHIVED)),
        }
        for label, (line, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                copy = self.copy_with_lines(name, [line])
                got = []
                for live_only, still in ((False, False), (False, True), (True, False), (True, True)):
                    result = report(copy, thresholds=(0.01, 0.02), resamples=60, live_only=live_only, still_failing_lost=still)
                    reasons = [item["reason"] for item in result["markets"]["lost_markets"] if item["ticker"] == "CCC-OPEN"]
                    got.append(reasons[0] if reasons else "not finished")
                self.assertEqual(tuple(got), expected)

    def test_each_report_names_its_reading(self):
        self.assertEqual(self.result["settings"]["reading"], "context")
        for live_only, still, expected in ((False, True, "complete tapes"), (True, True, "the frozen rule"), (True, False, "context")):
            with self.subTest(live_only=live_only, still_failing_lost=still):
                result = report(self.sample, thresholds=(0.01, 0.02), resamples=60, live_only=live_only, still_failing_lost=still)
                self.assertEqual((result["settings"]["reading"], result["settings"]["live_only"], result["settings"]["still_failing_lost"]),
                                 (expected, live_only, still))

    def statuses_of(self, copy, ticker, markets=None):
        """``ticker``'s status in the two deciding readings, complete tapes first, replaying nothing."""
        return tuple(all_markets._market_statuses(copy, markets or self.drawn, live_only, True)[ticker] for live_only in (False, True))

    def test_read_live_only_each_markets_attempts_are_read_in_order_as_the_rules_runs_would_have_gone(self):
        listed = next(item["volume_fp"] for item in self.drawn if item["ticker"] == "AAA-2")
        short = f"{float(listed) - 1:.2f}"
        reason = f"the prints add up to {short} contracts and the listing to {listed}"
        old_short = {"ticker": "AAA-2", "status": "failed", "pages": 1, "reason": reason}          # logged before the amendment
        new_short = {"ticker": "AAA-2", "status": "failed", "pages": 2, "historical_pages": 1, "live_contracts": short, "reason": reason}
        kept_failing = {**new_short, "historical_pages": 0, "reason": all_markets.RETRYABLE}      # short, then an archive that kept failing
        exact = {"ticker": "AAA-2", "status": "saved", "pages": 1, "historical_pages": 0, "live_contracts": listed, "historical_prints": 0,
                 "prints_in_both": 0}
        completed = {**exact, "pages": 2, "historical_pages": 1, "live_contracts": short, "historical_prints": 1}
        over = {"ticker": "AAA-2", "status": "over the page cap", "max_pages": all_markets.MAX_PAGES, "pages": all_markets.MAX_PAGES,
                "historical_pages": 0, "volume_fp": listed}
        refused = {"ticker": "AAA-2", "status": "failed", "pages": 0, "reason": "request refused with status 404"}
        tape, archived = ("tape", None), ("lost", all_markets.ARCHIVED)
        cases = {   # AAA-2's lines, its tape on disk: (complete tapes, the frozen rule)
            "a short read, then an exact one": ([new_short, exact], (tape, tape)),
            "a short read whose archive kept failing, then an exact one": ([kept_failing, exact], (tape, tape)),
            "a short read before the amendment, then an exact one": ([old_short, exact], (tape, tape)),
            "a short read before the amendment, then a save before it": ([old_short, {"ticker": "AAA-2", "status": "saved"}], (tape, tape)),
            "a short read completed from the archive": ([completed], (tape, archived)),
            "a save completed from the archive, then an exact one": ([completed, exact], (tape, tape)),
            "an exact save, then one completed from the archive": ([exact, completed], (tape, archived)),
            "two short reads before the amendment, then an exact one": ([old_short, old_short, exact], (tape, ("lost", "volume did not match twice"))),
            "over the rule's page cap, then saved at a raised cap": ([over, {**exact, "pages": all_markets.MAX_PAGES + 1}],
                                                                    (("lost", "over the page cap"), ("lost", "over the page cap"))),
            "saved at a raised cap, past the rule's": ([{**exact, "pages": all_markets.MAX_PAGES + 1}],
                                                       (("lost", "over the page cap"), ("lost", "over the page cap"))),
            "saved at a raised cap, past the rule's with the archive only": (
                [{**completed, "pages": all_markets.MAX_PAGES + 1, "historical_pages": 2}], (("lost", "over the page cap"), archived)),
            "saved at the rule's cap exactly": ([{**exact, "pages": all_markets.MAX_PAGES}], (tape, tape)),
            "two refusals, then an exact save (the first fetch code left only mismatches)": (
                [refused, refused, exact], (tape, ("lost", "failed twice"))),
            "over a smaller page cap, then an exact one": ([{**over, "max_pages": 2, "pages": 2}, exact], (tape, tape)),
        }
        for label, (lines, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as name:
                self.assertEqual(self.statuses_of(self.copy_with_lines(name, lines, drop="AAA-2"), "AAA-2"), expected)
        with tempfile.TemporaryDirectory() as name:
            live = report(self.copy_with_lines(name, [new_short, exact], drop="AAA-2"), thresholds=(0.01, 0.02), resamples=60, live_only=True,
                          still_failing_lost=True)
        self.assertNotIn("AAA-2", [item["ticker"] for item in live["markets"]["lost_markets"]])      # one mismatch, then the rule's tape
        self.assertEqual(live["markets"]["lost_by_reason"], {"failed twice": 1, all_markets.STILL_FAILING: 1, all_markets.ARCHIVED: 1})

    def test_read_live_only_a_fractional_listed_volume_the_live_endpoint_matched_exactly_is_not_short(self):
        # KXFED-26DEC-T3.75's listed 136,582.76 (ADR-036's table) is 136582.76000000000931... as a float: compared as decimals.
        saved = {"ticker": "AAA-2", "status": "saved", "pages": 1, "historical_pages": 0, "live_contracts": "136582.76", "historical_prints": 0,
                 "prints_in_both": 0}
        markets = [{**item, "volume_fp": "136582.76"} if item["ticker"] == "AAA-2" else item for item in self.drawn]
        with tempfile.TemporaryDirectory() as name:
            copy = self.copy_with_lines(name, [saved], drop="AAA-2")
            self.assertEqual(self.statuses_of(copy, "AAA-2", markets), (("tape", None), ("tape", None)))
            self.assertEqual(all_markets._frozen_rule(copy, {"AAA-2": all_markets.Decimal("136582.76")}), {"AAA-2": ("saved", None)})

    def test_statuses_give_each_reading_and_the_markets_the_deciding_readings_treat_differently(self):
        listing = all_markets.statuses(self.sample)
        readings = {(item["live_only"], item["still_failing_lost"]): item for item in listing["readings"]}
        self.assertEqual({key: item["reading"] for key, item in readings.items()}, all_markets.READINGS)
        self.assertEqual(readings[(False, True)]["markets"], {"lost": 2, "not attempted": 1, "replayed": 13})
        self.assertEqual(readings[(False, True)]["lost_by_reason"], {"failed twice": 1, all_markets.STILL_FAILING: 1})
        self.assertEqual(readings[(True, True)]["markets"], {"lost": 3, "not attempted": 1, "replayed": 12})
        self.assertEqual(readings[(True, True)]["lost_by_reason"], {"failed twice": 1, all_markets.STILL_FAILING: 1, all_markets.ARCHIVED: 1})
        self.assertEqual(readings[(False, False)]["markets"], {"lost": 1, "not attempted": 1, "not finished": 1, "replayed": 13})
        self.assertEqual(readings[(True, False)]["markets"], {"lost": 2, "not attempted": 1, "not finished": 1, "replayed": 12})
        self.assertEqual(listing["differ"], [{"ticker": "AAA-3", "stratum": "AAA", "kind": "series", "complete tapes": ["replayed", None],
                                              "the frozen rule": ["lost", all_markets.ARCHIVED]}])
        self.assertEqual(listing["strata_that_differ"], {"AAA": {"kind": "series", "hits": 8,
                                                                 "complete tapes": {"hits_lost": 1, "hits_open": 0, "lost_share": 0.125},
                                                                 "the frozen rule": {"hits_lost": 2, "hits_open": 0, "lost_share": 0.25}}})
        self.assertEqual(listing["checks"], {"saved_lines_without_a_tape": [], "markets_with_more_than_one_saved_line": [], "live_totals_that_grew": {}})
        stopped = report(self.sample, thresholds=(0.01, 0.02), resamples=60, still_failing_lost=True)
        self.assertEqual((stopped["markets"]["replayed"], stopped["markets"]["lost_by_reason"]),
                         (readings[(False, True)]["markets"]["replayed"], readings[(False, True)]["lost_by_reason"]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["statuses", str(self.sample)]), 0)
        self.assertEqual(json.loads(out.getvalue())["differ"], listing["differ"])

    def test_statuses_check_the_log_for_saved_lines_without_a_tape_second_saves_and_live_totals_that_grew(self):
        lines = [{"ticker": "CCC-OPEN", "status": "saved"}, {"ticker": "AAA-4", "status": "saved"},
                 {"ticker": "BBB-RETRY", "status": "failed", "reason": all_markets.RETRYABLE, "live_contracts": "1.00"},
                 {"ticker": "BBB-RETRY", "status": "failed", "reason": all_markets.RETRYABLE, "live_contracts": "2.00"},
                 {"ticker": "BBB-RETRY", "status": "failed", "reason": all_markets.RETRYABLE, "live_contracts": "2.00"},
                 {"ticker": "AAA-LOST", "status": "failed", "reason": all_markets.RETRYABLE, "live_contracts": "3.00"},
                 {"ticker": "AAA-LOST", "status": "failed", "reason": all_markets.RETRYABLE, "live_contracts": "2.00"}]   # shrank: not listed
        with tempfile.TemporaryDirectory() as name:
            copy = self.copy_with_lines(name, lines)
            checks = all_markets.statuses(copy)["checks"]
            saved_without_a_tape = self.statuses_of(copy, "CCC-OPEN")
        self.assertEqual(checks, {"saved_lines_without_a_tape": ["CCC-OPEN"], "markets_with_more_than_one_saved_line": ["AAA-4"],
                                  "live_totals_that_grew": {"BBB-RETRY": ["1.00", "2.00", "2.00"]}})
        self.assertEqual(saved_without_a_tape, (("not finished", None), ("not finished", None)))       # fetch reads it again

    def test_statuses_count_each_differing_stratums_open_draws(self):
        with tempfile.TemporaryDirectory() as name:
            copy = self.copy_with_lines(name, [])
            tape_path(copy, "AAA-1").unlink()                    # AAA-1 had a tape and no line: now it was never attempted
            figures = all_markets.statuses(copy)["strata_that_differ"]["AAA"]
        self.assertEqual((figures["complete tapes"], figures["the frozen rule"]),
                         ({"hits_lost": 1, "hits_open": 1, "lost_share": 0.125}, {"hits_lost": 2, "hits_open": 1, "lost_share": 0.25}))

    def replayed(self):
        return [item for item in self.drawn if item["ticker"] not in self.UNSAVED]

    def direct(self, chosen, which="place", quantum=0.0001, threshold=0.01, rule=None, band=MIDDLE):
        """Per anchored hour: (weighted result at settlement, weighted entry contracts) of the chosen markets, weights from replayed draws."""
        replayed_hits = Counter()
        for item in self.replayed():
            replayed_hits[item["stratum"]] += item["hits"]
        volumes = {"AAA": 1000.0, "pool:Sports": 5000.0, "pool:Economics": 300.0}
        hours = {}
        for item in chosen:
            rate = 0.0175 if item["series"] == "BBB" or item["event"] == "AAA-E0" else 0.0
            cells = replay(self.tapes[item["ticker"]], Window(item["series"], item["close_ts"], item["settlement"]), (0.01, 0.02),
                           lot=100.0, delay=0.25, queues=all_markets.QUEUES, fee_rate=rate, fee_quantum=quantum)
            weight = item["hits"] * volumes[item["stratum"]] / (replayed_hits[item["stratum"]] * item["volume"])
            want = rule or self.places[item["series"]][0 if which == "place" else 1]
            for (step, kind, _side, part, _left), cell in cells.items():
                if (step, kind, part) == (threshold, want, band):
                    total = hours.setdefault(item["anchor_hour"], [0.0, 0.0])
                    total[0] += weight * cell[10]
                    total[1] += weight * cell[1]
        return hours

    def test_each_stratum_equals_direct_replays_at_its_places_with_fees_and_recomputed_weights(self):
        for name in ("AAA", "pool:Sports", "pool:Economics"):
            per_hour = self.direct([item for item in self.replayed() if item["stratum"] == name])
            line = self.result["reading"]["strata"][name]
            self.assertAlmostEqual(line["value"], 100 * sum(top for top, _ in per_hour.values()) / sum(bottom for _, bottom in per_hour.values()),
                                   places=9)
            # Nine hours at most: no stratum is read, so each gets its point value only (context or not).
            self.assertEqual((line["low"], line["high"], line["p"], line["read"]), (None, None, None, False))
        # One step back and fees rounded to the cent are the same reading of other cells.
        for label, which, quantum in (("one_step_back", "back", 0.0001), ("cent_fees", "place", 0.01)):
            per_hour = self.direct([item for item in self.replayed() if item["stratum"] == "pool:Sports"], which=which, quantum=quantum)
            self.assertAlmostEqual(self.result["sensitivities"][label]["strata"]["pool:Sports"]["value"],
                                   100 * sum(top for top, _ in per_hour.values()) / sum(bottom for _, bottom in per_hour.values()), places=9)
        self.assertLess(self.result["sensitivities"]["cent_fees"]["strata"]["pool:Sports"]["value"],
                        self.result["reading"]["strata"]["pool:Sports"]["value"])
        self.assertEqual(self.result["sensitivities"]["cent_fees"]["strata"]["pool:Economics"]["value"],
                         self.result["reading"]["strata"]["pool:Economics"]["value"])          # no maker fee there

    def test_statuses_lost_draws_and_incomplete_strata(self):
        self.assertEqual(self.result["markets"], {"drawn": 16, "lost": 1, "not attempted": 1, "not finished": 1, "replayed": 13,
                                                  "lost_by_reason": {"failed twice": 1},
                                                  "lost_markets": [{"ticker": "AAA-LOST", "stratum": "AAA", "reason": "failed twice"}],
                                                  "placed_through_without_a_frozen_place": {}, "replayed_with_archived_prints": 1})
        aaa, economics = self.result["reading"]["strata"]["AAA"], self.result["reading"]["strata"]["pool:Economics"]
        sports = self.result["reading"]["strata"]["pool:Sports"]
        self.assertEqual((aaa["hits"], aaa["hits_replayed"], aaa["hits_lost"], aaa["hits_open"]), (8, 7, 1, 0))
        self.assertEqual((sports["hits"], sports["hits_replayed"], sports["hits_lost"], sports["hits_open"]), (7, 6, 0, 1))
        self.assertEqual(aaa["gate"]["lost_share"], 1 / 8)
        self.assertTrue(aaa["gate"]["fetch_complete"])
        self.assertFalse(sports["gate"]["fetch_complete"])                # a market that failed once is tried again: not finished
        self.assertFalse(economics["gate"]["fetch_complete"])
        self.assertTrue(self.result["places_made_for_this_sample"])
        self.assertIsNone(self.result["series_listed_at"])                 # no scan log in this universe
        self.assertFalse(any(line["read"] for line in self.result["reading"]["strata"].values()))      # nine hours at most: none is read
        self.assertEqual(self.result["reading"]["strata"]["pool:Sports"]["places"], {THROUGH: 5, TOUCH: 1})       # drawn markets, replayed or not
        self.assertEqual(self.result["fee_rates"], [{"source": "event", "rate": 0.0175, "markets": 1},
                                                    {"source": "series", "rate": 0.0, "markets": 8},
                                                    {"source": "series", "rate": 0.0175, "markets": 4}])

    def test_pooled_rows_add_every_stratum_and_categories_are_description(self):
        per_hour = self.direct(self.replayed())
        self.assertAlmostEqual(self.result["pooled"]["value"],
                               100 * sum(top for top, _ in per_hour.values()) / sum(bottom for _, bottom in per_hour.values()), places=9)
        self.assertEqual(self.result["pooled"]["name"], "all non-15-minute series")
        self.assertGreater(self.result["pooled"]["kish_markets"], 1.0)
        self.assertIsNone(self.result["pooled"]["equal_weight_over_read_strata"])        # no stratum is read
        rows = [row for row in self.result["rows"] if row["group"] == "category" and row["name"] == "Sports" and row["threshold"] == 0.02
                and row["rule"] == TOUCH and row["band"] == MIDDLE]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["description_only"] and rows[0]["not_readable"])
        self.assertEqual((rows[0]["result_at_settlement"]["low"], rows[0]["result_at_settlement"]["p"]), (None, None))
        pooled = [row for row in self.result["rows"] if row["group"] == "all" and row["band"] == MIDDLE]
        self.assertTrue(pooled and all(row["result_at_settlement"]["low"] is not None and "not_readable" not in row for row in pooled))
        sports = self.direct([item for item in self.replayed() if item["category"] == "Sports"], threshold=0.02, rule=TOUCH)
        self.assertAlmostEqual(rows[0]["result_at_settlement"]["value"],
                               100 * sum(top for top, _ in sports.values()) / sum(bottom for _, bottom in sports.values()), places=9)

    def test_the_report_needs_frozen_places_and_every_drawn_series_placed(self):
        with tempfile.TemporaryDirectory() as name:
            copy = Path(name) / "sample"
            shutil.copytree(self.sample, copy)
            (copy / "places.json").unlink()
            with self.assertRaises(TripError):
                report(copy, resamples=10)
            (copy / "places.json").write_text(json.dumps({"series": {"AAA": {"place": TOUCH, "back": queue_rule(10)}}}))
            with self.assertRaises(TripError):
                report(copy, resamples=10)
            frozen = {name: {"place": place, "back": back} for name, (place, back) in self.places.items()}
            (copy / "places.json").write_text(json.dumps({"series": {**frozen, "CCC": {"place": queue_rule(7), "back": queue_rule(10)}}}))
            with self.assertRaisesRegex(TripError, "not among the replayed queues"):
                report(copy, resamples=10)
            (copy / "places.json").write_text(json.dumps({"series": frozen}))
            (copy / "fee_changes.jsonl").unlink()
            with self.assertRaisesRegex(TripError, "fee history was never saved"):
                report(copy, resamples=10)

    def test_the_maker_account_rows_recount_with_fees(self):
        replayed_hits = Counter()
        for item in self.replayed():
            replayed_hits[item["stratum"]] += item["hits"]
        volumes = {"AAA": 1000.0, "pool:Sports": 5000.0, "pool:Economics": 300.0}
        totals = defaultdict(lambda: [0.0] * len(all_markets.ACCOUNT))
        for item in self.replayed():
            rate = 0.0175 if item["series"] == "BBB" or item["event"] == "AAA-E0" else 0.0
            made = round_trips.maker_account(self.tapes[item["ticker"]], item["settlement"], fee_rate=rate, fee_quantum=0.0001)
            weight = item["hits"] * volumes[item["stratum"]] / (replayed_hits[item["stratum"]] * item["volume"])
            totals[item["stratum"]] = [total + weight * made[key] for total, key in zip(totals[item["stratum"]], all_markets.ACCOUNT)]
        rows = {row["stratum"]: row for row in self.result["maker_account"]}
        for name, total in totals.items():
            self.assertAlmostEqual(rows[name]["total_cents_per_contract"], 100 * (total[2] + total[4] - total[5]) / total[0], places=9)
            self.assertAlmostEqual(rows[name]["fees_cents_per_contract"], 100 * total[5] / total[0], places=9)
        self.assertGreater(rows["pool:Sports"]["fees_cents_per_contract"], 0.0)

    def test_the_settings_the_report_ran_with_are_recorded(self):
        settings = self.result["settings"]
        self.assertEqual((settings["fee_histories_saved"], settings["the_frozen_settings"]), (1, False))
        self.assertEqual(settings["thresholds"], [0.01, 0.02])

    def test_a_relative_universe_not_found_here_is_read_under_the_repository(self):
        kept = all_markets.REPOSITORY
        all_markets.REPOSITORY = Path("/elsewhere")
        try:
            self.assertEqual(all_markets._universe_of({"universe": "no-such-universe-here/u"}), Path("/elsewhere/no-such-universe-here/u"))
            self.assertEqual(all_markets._universe_of({"universe": "."}), Path("."))                  # found here
            self.assertEqual(all_markets._universe_of({"universe": "/abs/u"}), Path("/abs/u"))
        finally:
            all_markets.REPOSITORY = kept

    def test_another_samples_places_place_its_missing_series_through(self):
        with tempfile.TemporaryDirectory() as name:
            copy = Path(name) / "sample"
            shutil.copytree(self.sample, copy)
            frozen = json.loads((copy / "places.json").read_text())
            del frozen["series"]["BBB"]
            (copy / "places.json").write_text(json.dumps({**frozen, "sample_sha256": "the period's sample"}))
            result = report(copy, thresholds=(0.01, 0.02), resamples=300)
            self.assertFalse(result["places_made_for_this_sample"])
            self.assertEqual(result["markets"]["placed_through_without_a_frozen_place"], {"BBB": 4})
            self.assertEqual(result["reading"]["strata"]["pool:Sports"]["value"], self.result["reading"]["strata"]["pool:Sports"]["value"])
            (copy / "places.json").write_text(json.dumps({**frozen, "sample_sha256": all_markets._digest([copy / "sample.json"])}))
            with self.assertRaises(TripError):                              # this sample's own places must place every series
                report(copy, resamples=10)

    def test_sensitivities_are_exploratory_and_blocks_keep_the_confirmatory_read_set(self):
        for label in ("one_step_back", "cent_fees"):
            line = self.result["sensitivities"][label]
            self.assertTrue(line["exploratory"])
            self.assertNotIn("leads", line)
            self.assertIn("would_pass_lead_tests", line)
            self.assertTrue(all("would_lead" in item and "lead" not in item for item in line["strata"].values()))
        for label in ("6-hour blocks", "UTC days"):
            line = self.result["sensitivities"][label]
            self.assertEqual((line["strata_read_in_the_confirmatory_reading"], line["strata"], line["low_above_zero_and_bh_rejected"]), (0, {}, []))


class ReadPathTests(TestCase):
    """Strata that pass the gate, read through ``report`` (the frozen read path), against ``read_strata`` on direct replays.

    GAIN (a series stratum) and pool:Mix gain at the touch in 21 of 24 anchored hours and lose in 3. Three of pool:Mix's 30
    hits are markets of a series whose fee type has no known maker rate (lost, 10%: still read), four of pool:Over's are
    (13%: not read). pool:Ctx is context: never read. Six markets of each stratum are drawn twice. Volumes differ, so that
    two workers replay the markets in another order than one does.
    """
    SERIES = [{"ticker": name, "category": category, "frequency": "daily", "fee_type": kind, "fee_multiplier": 1}
              for name, category, kind in (("GAIN", "Sports", "quadratic"), ("MIX", "Mix", "quadratic"), ("BAD", "Mix", "made_up_type"),
                                           ("OVR", "Over", "quadratic"), ("OBAD", "Over", "made_up_type"), ("CTX", "Ctx", "quadratic"))]
    PLAN = {"GAIN": ("series", ["GAIN"], "GAIN", None, 0), "pool:Mix": ("pooled", ["BAD", "MIX"], "MIX", "BAD", 3),
            "pool:Over": ("pooled", ["OBAD", "OVR"], "OVR", "OBAD", 4), "pool:Ctx": ("context", ["CTX"], "CTX", None, 0)}

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(cls.folder.name)
        universe, sample = root / "universe", root / "sample"
        universe.mkdir()
        (universe / "series.json").write_text(json.dumps({"series": cls.SERIES}))
        cls.tapes, drawn, volume = {}, [], 2400.0
        for stratum, (kind, members, good, bad, refused) in cls.PLAN.items():
            for hour in range(24):
                name = bad if hour >= 24 - refused else good
                ticker, close = f"{name}-{stratum.replace(':', '')}-{hour}", FIRST + hour * HOUR + 1800
                # Taker sales at 50 and buys at 51 fill makers at the touch; 21 prints end on a maker buy that settles yes (a gain),
                # 20 on a maker sale (a loss).
                tape = [Print(0, close - 1500 + 30 * number, ticker, number % 2 == 1, 10.0, 0.51 if number % 2 else 0.50)
                        for number in range(21 if hour >= 3 else 20)]
                cls.tapes[ticker] = tape
                write_tape(sample, ticker, tape, close)
                drawn.append({"ticker": ticker, "event": f"{name}-E{hour}", "series": name, "category": None, "stratum": stratum, "kind": kind,
                              "anchor_hour": FIRST // HOUR + hour, "hits": 1, "stratum_hits": 30, "stratum_volume": volume, "volume": 100.0 + hour,
                              "volume_fp": f"{100.0 + hour:.2f}", "open_time": iso(close - 3000), "close_ts": float(close), "close_time": iso(close),
                              "result": "yes", "settlement": 1.0, "price_level_structure": "linear_cent"})
            twice = [item for item in drawn if item["stratum"] == stratum and item["series"] == good][:6]
            for item in twice:
                item["hits"] = 2
            for item in drawn:
                if item["stratum"] == stratum:
                    item["weight"] = item["hits"] * volume / (30 * item["volume"])
        for number, item in enumerate(drawn):
            item["fetch_rank"] = number
        strata = {name: {"kind": kind, "category": None, "series": members, "markets": 24, "volume": volume, "anchored_hours": 24,
                         "expected_hours": 24.0, "hits": 30} for name, (kind, members, _, _, _) in cls.PLAN.items()}
        (sample / "sample.json").write_text(json.dumps({
            "universe": str(universe), "first_ts": FIRST, "last_ts": LAST, "draw": {}, "listed": 1, "kept": 1, "left_out": {},
            "rule": {"file": "x", "sha256": None}, "listing_sha256": "y", "strata": strata, "series": {}, "markets": drawn}))
        (sample / "fetch_log.jsonl").write_text("".join(json.dumps({"ticker": item["ticker"], "status": "saved"}) + "\n" for item in drawn))
        (sample / "fee_changes.jsonl").write_text(json.dumps({"at": 1.0, "changes": []}) + "\n")
        (sample / "places.json").write_text(json.dumps({"series": {item["ticker"]: {"place": TOUCH, "back": queue_rule(10)} for item in cls.SERIES}}))
        cls.drawn, cls.strata, cls.sample = drawn, strata, sample
        cls.one = report(sample, resamples=400, workers=1)
        cls.two = report(sample, resamples=400, workers=2)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_the_report_counts_prints_after_the_close(self):
        self.assertEqual((self.one["prints_after_close"], self.two["prints_after_close"]), (0, 0))
        market = self.drawn[0]
        with tempfile.TemporaryDirectory() as name:
            copy = Path(name) / "sample"
            shutil.copytree(Path(self.folder.name) / "sample", copy)
            late = [Print(0, market["close_ts"] + 60 * number, market["ticker"], True, 10.0, 0.51) for number in (1, 2)]
            write_tape(copy, market["ticker"], self.tapes[market["ticker"]] + late, market["close_ts"])
            result = report(copy, resamples=40)
        self.assertEqual(result["prints_after_close"], 2)
        self.assertEqual(result["prints"], self.one["prints"] + 2)

    def direct_sums(self):
        used = [item for item in self.drawn if item["series"] not in ("BAD", "OBAD")]
        replayed_hits = Counter()
        for item in used:
            replayed_hits[item["stratum"]] += item["hits"]
        sums = defaultdict(dict)
        for item in used:
            cells = replay(self.tapes[item["ticker"]], Window(item["series"], item["close_ts"], item["settlement"]), (0.01, 0.02, 0.05),
                           lot=100.0, delay=0.25, queues=all_markets.QUEUES, fee_rate=0.0, fee_quantum=0.0001)
            weight = item["hits"] * 2400.0 / (replayed_hits[item["stratum"]] * item["volume"])
            total = sums[item["stratum"]].setdefault(item["anchor_hour"], [0.0, 0.0])
            for (step, rule, _side, band, _left), cell in cells.items():         # both maker sides, every time left
                if (step, rule, band) == (0.01, TOUCH, MIDDLE):
                    total[0] += weight * cell[all_markets.RESULT_CLOSE]
                    total[1] += weight * cell[all_markets.CONTRACTS]
        return {name: {hour: tuple(value) for hour, value in table.items()} for name, table in sums.items()}, used

    def test_one_worker_and_two_give_the_same_report(self):
        self.assertEqual(json.dumps(self.one, sort_keys=True), json.dumps(self.two, sort_keys=True))

    def test_the_reading_equals_read_strata_on_direct_replays(self):
        sums, used = self.direct_sums()
        joint = all_markets._Joint({item["anchor_hour"] for item in used}, 400, "0:joint")
        kinds = {name: info["kind"] for name, info in self.strata.items()}
        want = all_markets.read_strata(sums, kinds, {"GAIN": 0.0, "pool:Mix": 3 / 30, "pool:Over": 4 / 30, "pool:Ctx": 0.0},
                                       dict.fromkeys(kinds, True), joint)
        got = self.one["reading"]
        self.assertEqual({name: line["read"] for name, line in got["strata"].items()},
                         {"GAIN": True, "pool:Mix": True, "pool:Over": False, "pool:Ctx": False})
        self.assertEqual((got["leads"], want["leads"], got["read"]), (["GAIN", "pool:Mix"], ["GAIN", "pool:Mix"], 2))
        self.assertEqual(got["count"], want["count"])
        self.assertEqual(got["count"]["observed"], 2)
        for name in ("GAIN", "pool:Mix"):
            for key in ("value", "low", "high", "p", "low_without_best", "low_with_worst_twice"):
                self.assertAlmostEqual(got["strata"][name][key], want["strata"][name][key], places=9, msg=(name, key))
            self.assertEqual((got["strata"][name]["bh_rejected"], got["strata"][name]["clear_loss"]), (True, False))
            self.assertEqual(got["strata"][name]["gate"]["losing_hours"], 3)
        self.assertEqual(got["strata"]["pool:Mix"]["gate"]["lost_share"], 0.1)
        self.assertEqual((got["strata"]["pool:Ctx"]["kind"], got["strata"]["pool:Ctx"]["low"]), ("context", None))
        ratios = sorted(value for value in joint.ratios(sums["GAIN"]) if value is not None)       # the interval, recomputed
        self.assertAlmostEqual(got["strata"]["GAIN"]["low"], ratios[round(0.0125 * (len(ratios) - 1))], places=9)
        self.assertAlmostEqual(got["strata"]["GAIN"]["high"], ratios[round(0.9875 * (len(ratios) - 1))], places=9)
        self.assertAlmostEqual(got["strata"]["GAIN"]["p"], (1 + sum(value <= 0 for value in ratios)) / (len(ratios) + 1))
        self.assertEqual((got["strata"]["pool:Over"]["low"], got["strata"]["pool:Over"]["p"]), (None, None))     # unread: point value only
        self.assertIsNotNone(got["strata"]["pool:Over"]["value"])
        rows = {row["name"]: row for row in self.one["rows"] if row["group"] == "stratum" and (row["threshold"], row["rule"], row["band"]) == (0.01, TOUCH, MIDDLE)}
        self.assertEqual((rows["GAIN"]["result_at_settlement"]["low"], "not_readable" in rows["GAIN"]), (got["strata"]["GAIN"]["low"], False))
        self.assertTrue(rows["pool:Over"]["not_readable"] and rows["pool:Over"]["result_at_settlement"]["low"] is None)
        values = [got["strata"][name]["value"] for name in ("GAIN", "pool:Mix")]
        self.assertAlmostEqual(self.one["pooled"]["equal_weight_over_read_strata"]["value"], fsum(values) / 2, places=12)
        self.assertEqual(self.one["pooled"]["equal_weight_over_read_strata"]["strata"], 2)

    def test_block_sensitivities_pooled_figures_rows_and_accounts_recount(self):
        sums, used = self.direct_sums()
        hours = {item["anchor_hour"] for item in used}
        for label, size in all_markets.BLOCKS.items():
            joint = all_markets._Joint({hour // size for hour in hours}, 400, f"0:{label}")
            for name in ("GAIN", "pool:Mix"):
                blocked = defaultdict(lambda: [0.0, 0.0])
                for hour, (top, bottom) in sums[name].items():
                    blocked[hour // size][0] += top
                    blocked[hour // size][1] += bottom
                want = all_markets._interval({key: tuple(value) for key, value in blocked.items()}, joint)[0]
                got = self.one["sensitivities"][label]["strata"][name]
                for key in ("value", "low", "high", "p", "draws_without_entries"):
                    self.assertAlmostEqual(got[key], want[key], places=9, msg=(label, name, key))
        bottoms = {name: fsum(bottom for _, bottom in table.values()) for name, table in sums.items()}
        by_hour = defaultdict(float)
        for table in sums.values():
            for hour, (_, bottom) in table.items():
                by_hour[hour] += bottom
        pooled = self.one["pooled"]
        self.assertEqual(pooled["largest_stratum"], max(bottoms, key=bottoms.get))
        self.assertAlmostEqual(pooled["largest_stratum_share"], max(bottoms.values()) / fsum(bottoms.values()), places=12)
        self.assertAlmostEqual(pooled["kish_hours"], fsum(by_hour.values()) ** 2 / fsum(value * value for value in by_hour.values()), places=9)
        replayed_hits = Counter()
        for item in used:
            replayed_hits[item["stratum"]] += item["hits"]
        totals, account = [0.0] * 15, [0.0] * len(all_markets.ACCOUNT)
        for item in (item for item in used if item["stratum"] == "GAIN"):
            weight = item["hits"] * 2400.0 / (replayed_hits["GAIN"] * item["volume"])
            cells = replay(self.tapes[item["ticker"]], Window(item["series"], item["close_ts"], 1.0), (0.01, 0.02, 0.05), lot=100.0, delay=0.25,
                           queues=all_markets.QUEUES, fee_quantum=0.0001)
            for (step, rule, _side, band, _left), cell in cells.items():
                if (step, rule, band) == (0.01, TOUCH, MIDDLE):
                    totals = [total + weight * value for total, value in zip(totals, cell)]
            made = round_trips.maker_account(self.tapes[item["ticker"]], 1.0, fee_rate=0.0, fee_quantum=0.0001)
            account = [total + weight * made[key] for total, key in zip(account, all_markets.ACCOUNT)]
        row = next(row for row in self.one["rows"] if (row["group"], row["name"], row["threshold"], row["rule"], row["band"]) == ("stratum", "GAIN", 0.01, TOUCH, MIDDLE))
        self.assertAlmostEqual(row["completed_share_at_settlement"], totals[all_markets.FILLED_CLOSE] / totals[all_markets.CONTRACTS], places=12)
        self.assertAlmostEqual(row["change_from_hold_at_settlement_cents"],
                               100 * (totals[all_markets.RESULT_CLOSE] - totals[all_markets.HELD_CLOSE]) / totals[all_markets.CONTRACTS], places=9)
        made = next(line for line in self.one["maker_account"] if line["stratum"] == "GAIN")
        self.assertAlmostEqual(made["total_cents_per_contract"], 100 * (account[2] + account[4] - account[5]) / account[0], places=9)
        self.assertAlmostEqual(made["paired_share_of_contracts"], 2 * account[1] / account[0], places=12)

    def test_fee_rows_say_whether_markets_pay_a_maker_fee(self):
        names = {row["name"] for row in self.one["rows"] if row["group"] == "fee"}
        self.assertEqual(names, {"no maker fee"})                                  # quadratic series pay no maker fee
        fee = next(row for row in self.one["rows"] if (row["group"], row["threshold"], row["rule"], row["band"]) == ("fee", 0.01, TOUCH, MIDDLE))
        every = next(row for row in self.one["rows"] if (row["group"], row["threshold"], row["rule"], row["band"]) == ("all", 0.01, TOUCH, MIDDLE))
        self.assertAlmostEqual(fee["weighted_contracts"], every["weighted_contracts"], places=9)

    def test_prints_after_the_close_are_counted(self):
        close = FIRST + 1800
        tape = [Print(0, close - 60, "AAA-1", True, 10.0, 0.51), Print(0, close, "AAA-1", False, 10.0, 0.50),
                Print(0, close + 5, "AAA-1", False, 10.0, 0.50), Print(0, close + 9, "AAA-1", True, 10.0, 0.51)]
        with tempfile.TemporaryDirectory() as name:
            write_tape(Path(name), "AAA-1", tape, close)
            result = all_markets._market_sums((tape_path(Path(name), "AAA-1"), "AAA", float(close), 1.0, 0.0, (0.0001,), (0.01,), 100.0, 0.25,
                                               all_markets.QUEUES, round_trips.MARK_LAST))
        self.assertEqual((result["prints"], result["after_close"]), (4, 2))         # a print at the close is not after it

    def test_blocks_with_fewer_clusters_than_the_gates_hours_are_description_only(self):
        hours = {item["anchor_hour"] for item in self.drawn}                  # 24 anchored hours, all replayed
        for label, size in all_markets.BLOCKS.items():
            line = self.one["sensitivities"][label]
            self.assertEqual((line["clusters"], line["descriptive_only"]), (len({hour // size for hour in hours}), True))
        original = all_markets.BLOCKS
        all_markets.BLOCKS = {"hours": 1, "hour pairs": 2}
        try:
            result = report(Path(self.folder.name) / "sample", resamples=60, workers=1)
        finally:
            all_markets.BLOCKS = original
        hourly, pairs = result["sensitivities"]["hours"], result["sensitivities"]["hour pairs"]
        self.assertEqual((hourly["clusters"], hourly["descriptive_only"]), (24, False))          # 24 >= the gate's 20 hours
        self.assertEqual((pairs["clusters"], pairs["descriptive_only"]), (len({hour // 2 for hour in hours}), True))
        self.assertEqual(sorted(hourly["strata"]), ["GAIN", "pool:Mix"])

    def test_refused_fees_are_lost_and_the_sensitivities_keep_the_confirmatory_read_set(self):
        markets = self.one["markets"]
        self.assertEqual((markets["replayed"], markets["lost"]), (89, 7))
        self.assertEqual(markets["lost_by_reason"], {"fee type 'made_up_type' has no known maker rate": 7})
        listed = all_markets.statuses(self.sample)["readings"]
        self.assertTrue(all(item["markets"] == {"lost": 7, "replayed": 89} and item["lost_by_reason"] == markets["lost_by_reason"] for item in listed))
        for label in all_markets.BLOCKS:
            line = self.one["sensitivities"][label]
            self.assertEqual((line["strata_read_in_the_confirmatory_reading"], sorted(line["strata"])), (2, ["GAIN", "pool:Mix"]))
        self.assertEqual(self.one["sensitivities"]["one_step_back"]["would_pass_lead_tests"],
                         sorted(name for name, line in self.one["sensitivities"]["one_step_back"]["strata"].items() if line["would_lead"]))


class ReadingTests(TestCase):
    """The frozen gate, leads, Benjamini-Hochberg and the null count on hand-made sums."""

    def stratum(self, hours=24, top=40.0, bottom=100.0, losing=3, loss=-10.0, big=None):
        sums = {}
        for hour in range(hours):
            sums[hour] = (loss if hour < losing else top, bottom)
        if big is not None:
            sums[hours - 1] = (top * big, bottom * big)
        return sums

    def test_the_gate_reads_only_well_spread_complete_strata(self):
        sums = {"GOOD": self.stratum(), "FEW": self.stratum(hours=15), "BIG": self.stratum(hours=60, big=21.82), "NOLOSS": self.stratum(losing=0),
                "CTX": self.stratum(), "OPEN": self.stratum(), "LOST": self.stratum(), "BAD": self.stratum(top=-40.0, loss=10.0, losing=4),
                "THIN": {hour: (5.0, 22.0) for hour in range(4)} | {hour: (-0.1 if hour < 7 else 0.1, 0.6) for hour in range(4, 24)}}
        kinds = {name: ("context" if name == "CTX" else "series") for name in sums}
        complete = {name: name != "OPEN" for name in sums}
        joint = all_markets._Joint(range(60), 400, "0:joint")
        result = all_markets.read_strata(sums, kinds, {"LOST": 0.2}, complete, joint)
        strata = result["strata"]
        self.assertEqual({name for name, line in strata.items() if line["read"]}, {"GOOD", "BAD"})
        self.assertEqual(strata["FEW"]["gate"]["hours_with_entries"], 15)
        self.assertGreater(strata["BIG"]["gate"]["largest_hour_share"], 0.25)
        self.assertGreaterEqual(strata["BIG"]["gate"]["kish_hours"], 10)              # only its largest hour keeps it out
        self.assertLess(strata["THIN"]["gate"]["kish_hours"], 10)                     # four hours hold 88%, none more than 25%
        self.assertLessEqual(strata["THIN"]["gate"]["largest_hour_share"], 0.25)
        self.assertEqual((strata["THIN"]["gate"]["hours_with_entries"], strata["THIN"]["gate"]["losing_hours"]), (24, 3))
        self.assertEqual(strata["NOLOSS"]["gate"]["losing_hours"], 0)
        self.assertEqual(result["leads"], ["GOOD"])
        self.assertEqual(result["clear_losses"], ["BAD"])
        self.assertTrue(strata["GOOD"]["bh_rejected"] and not strata["BAD"]["bh_rejected"])
        self.assertEqual((strata["GOOD"]["best_hour"], strata["GOOD"]["worst_hour"]), (3, 0))
        self.assertEqual(result["count"]["observed"], 1)
        self.assertEqual(result["count"]["strata"], 2)
        self.assertAlmostEqual(strata["GOOD"]["value"], 100 * (21 * 40 - 3 * 10) / 2400)
        # The robustness bounds are the same reading without the best hour and with the worst counted twice.
        good = sums["GOOD"]
        without = {hour: value for hour, value in good.items() if hour != 3}
        twice = {hour: ((2 * value[0], 2 * value[1]) if hour == 0 else value) for hour, value in good.items()}
        self.assertEqual(strata["GOOD"]["low_without_best"], all_markets._interval(without, joint)[0]["low"])
        self.assertEqual(strata["GOOD"]["low_with_worst_twice"], all_markets._interval(twice, joint)[0]["low"])

    def test_a_gain_that_rests_on_one_hour_is_not_a_lead(self):
        sums = {hour: (-2.0, 100.0) for hour in range(24)}
        sums[5], sums[9] = (900.0, 100.0), (700.0, 100.0)
        joint = all_markets._Joint(range(24), 400, "0:joint")
        line = all_markets.read_strata({"ONE": sums}, {"ONE": "series"}, {}, {"ONE": True}, joint)["strata"]["ONE"]
        self.assertTrue(line["read"])
        self.assertGreater(line["value"], 0)
        self.assertFalse(line["lead"])

    def test_a_lead_needs_benjamini_hochberg_and_both_robustness_bounds(self):
        joint = _FixedDraws([-1.0] * 5 + [step / 100 for step in range(395)])      # low = value; p = 6 / 401 for a value in (0, 1)
        sole = {hour: (-1.0 if hour < 3 else 1.0, 100.0) for hour in range(24)}
        best = {hour: (-2.0 if hour < 3 else 0.05, 100.0) for hour in range(23)} | {23: (10.0, 100.0)}     # nothing without its best hour
        worst = {hour: (-0.1 if hour < 3 else 0.5, 100.0) for hour in range(39)} | {39: (-15.0, 100.0)}   # nothing with its worst twice
        for name, sums, lead in (("SOLE", sole, True), ("BEST", best, False), ("WORST", worst, False)):
            line = all_markets.read_strata({name: sums}, {name: "series"}, {}, {name: True}, joint)["strata"][name]
            self.assertTrue(line["read"] and line["low"] > 0 and line["bh_rejected"], name)
            self.assertAlmostEqual(line["p"], 6 / 401)
            self.assertEqual(line["lead"], lead, name)
        self.assertLess(all_markets.read_strata({"B": best}, {"B": "series"}, {}, {"B": True}, joint)["strata"]["B"]["low_without_best"], 0)
        self.assertLess(all_markets.read_strata({"W": worst}, {"W": "series"}, {}, {"W": True}, joint)["strata"]["W"]["low_with_worst_twice"], 0)
        # Beside eleven read strata that lose, the same gain is no longer rejected at q = 0.10 (6 / 401 > 0.1 / 12).
        losers = {f"L{number}": {hour: (-1.0, 100.0) for hour in range(24)} for number in range(11)}
        names = ["SOLE", *losers]
        result = all_markets.read_strata({"SOLE": sole, **losers}, dict.fromkeys(names, "series"), {}, dict.fromkeys(names, True), joint)
        self.assertEqual(result["read"], 12)
        self.assertFalse(result["strata"]["SOLE"]["bh_rejected"])
        self.assertEqual(result["leads"], [])
        self.assertEqual(result["clear_losses"], [])          # they lose, but their upper quantiles (2.89) are above zero
        self.assertEqual(result["strata"]["L0"]["high"], -1.0 + 3.89)

    def test_the_equal_weight_mean_counts_each_read_stratum_once(self):
        joint = _FixedDraws([-1.0] * 5 + [step / 100 for step in range(395)])
        small = {hour: (1.0, 100.0) for hour in range(30)}                    # 1 cent on far more contracts
        large = {hour: (5.0, 1.0) for hour in range(30)}                      # 500 cents
        equal = all_markets._equal_weight({"S": small, "L": large}, joint)
        self.assertEqual((equal["strata"], equal["value"]), (2, 250.5))
        self.assertAlmostEqual(equal["low"], 250.5)
        self.assertAlmostEqual(equal["high"], 250.5 + 3.89)
        self.assertIsNone(all_markets._equal_weight({}, joint))

    def test_an_interval_with_no_draw_holding_entries_is_empty_and_context_has_none(self):
        joint = all_markets._Joint(range(200), 2, "s14")                           # these two draws never take hour 0
        self.assertTrue(all(times[0] == 0 for times in joint.counts))
        line, draws = all_markets._interval({0: (1.0, 2.0)}, joint)
        self.assertEqual((line["value"], line["low"], line["high"], line["p"], line["draws_without_entries"]), (50.0, None, None, None, 2))
        self.assertEqual(draws, [None, None])
        context = all_markets.read_strata({"C": self.stratum()}, {"C": "context"}, {}, {"C": True}, all_markets._Joint(range(24), 50, "j"))
        line = context["strata"]["C"]
        self.assertEqual((line["read"], line["low"], line["high"], line["p"]), (False, None, None, None))
        self.assertAlmostEqual(line["value"], 100 * (21 * 40 - 3 * 10) / 2400)

    def test_wider_clusters_reread_only_the_primary_read_set(self):
        joint = all_markets._Joint(range(60), 400, "0:joint")
        sums = {"GOOD": self.stratum(), "FEW": self.stratum(hours=15)}
        primary = all_markets.read_strata(sums, dict.fromkeys(sums, "series"), {}, dict.fromkeys(sums, True), joint)
        blocks = {name: {} for name in sums}
        for name, table in sums.items():
            for hour, (top, bottom) in table.items():
                total = blocks[name].setdefault(hour // 6, [0.0, 0.0])
                total[0] += top
                total[1] += bottom
        blocked = {name: {key: tuple(value) for key, value in table.items()} for name, table in blocks.items()}
        block_joint = all_markets._Joint(range(10), 400, "0:6-hour blocks")
        result = all_markets._reblocked(primary, blocked, block_joint)
        self.assertEqual(list(result["strata"]), ["GOOD"])                  # four blocks: no gate is applied again
        self.assertEqual(result["strata"]["GOOD"]["low"], all_markets._interval(blocked["GOOD"], block_joint)[0]["low"])
        self.assertEqual(result["low_above_zero_and_bh_rejected"], ["GOOD"] if result["strata"]["GOOD"]["low"] > 0 else [])
        renamed = all_markets._as_exploratory(primary)
        self.assertEqual((renamed["would_pass_lead_tests"], renamed["exploratory"]), (primary.get("leads", ["GOOD"]), True))
        self.assertNotIn("leads", renamed)

    def test_the_gate_at_its_boundaries(self):
        def table(weights, losing=3):
            return {hour: ((-1.0 if hour < losing else 1.0) * weight, weight) for hour, weight in enumerate(weights)}

        def read(sums, lost=0.0, complete=True):
            return all_markets._gate(sums, lost, complete)[0]
        self.assertTrue(read(table([1.0] * 20)))
        self.assertFalse(read(table([1.0] * 19)))                          # 19 hours with entries
        self.assertTrue(read(table([1.0] * 20), lost=3 / 30))              # 3 of 30 hits lost: 10%
        self.assertFalse(read(table([1.0] * 20), lost=4 / 30))
        self.assertTrue(read(table([6.0, 6.0] + [1.0] * 18)))              # Kish exactly 30 ** 2 / 90 = 10
        self.assertFalse(read(table([7.0, 7.0] + [1.0] * 18)))             # Kish 32 ** 2 / 116, below 10
        self.assertTrue(read(table([10.0] + [1.0] * 30)))                  # the largest hour exactly a quarter
        self.assertFalse(read(table([10.5] + [1.0] * 30)))
        self.assertFalse(read(table([1.0] * 20, losing=2)))                # two losing hours
        self.assertFalse(read(table([1.0] * 20), complete=False))         # a stratum the fetch has not finished
        self.assertEqual(all_markets._gate(table([6.0, 6.0] + [1.0] * 18), 0.0, True)[1]["kish_hours"], 10.0)

    def test_the_robustness_bounds_drop_the_best_hour_and_double_the_worst(self):
        sums = {hour: (float(hour - 3), 1.0 + hour % 2) for hour in range(24)}
        sums[30] = (23.0, 2.0)                                             # the best hour, a tie for the largest result with hour 31
        sums[31] = (23.0, 1.0)
        joint = all_markets._Joint(sums, 200, "robust")
        got = all_markets._robust(sums, joint)
        self.assertEqual((got["best_hour"], got["worst_hour"]), (30, 0))
        without = {hour: value for hour, value in sums.items() if hour != 30}
        twice = {hour: ((2 * value[0], 2 * value[1]) if hour == 0 else value) for hour, value in sums.items()}
        self.assertEqual(got["low_without_best"], all_markets._interval(without, joint)[0]["low"])
        self.assertEqual(got["low_with_worst_twice"], all_markets._interval(twice, joint)[0]["low"])

    def test_the_best_hour_is_the_largest_weighted_result_not_the_largest_ratio(self):
        sums = {hour: (1.0, 100.0) for hour in range(20)}
        sums[50] = (50.0, 1000.0)                                          # the largest result, on a thin margin
        sums[51] = (20.0, 10.0)                                            # the largest ratio
        got = all_markets._robust(sums, all_markets._Joint(sums, 50, "ratio"))
        self.assertEqual((got["best_hour"], got["worst_hour"]), (50, 0))

    def test_the_count_null_by_brute_force(self):
        joint = all_markets._Joint(range(30), 300, "count")
        rng = random.Random(9)
        read = {}
        for name in ("A", "B", "C"):
            sums = {hour: (rng.gauss(0.3, 1.0), 1.0 + rng.random()) for hour in range(30)}
            interval, draws = all_markets._interval(sums, joint)
            read[name] = (interval["value"], draws, interval["low"])
        got = all_markets._count_null(read)
        edges = {name: -sorted(draw - value for draw in draws)[round(0.0125 * 299)] for name, (value, draws, _) in read.items()}
        null = sorted(sum(read[name][1][index] - read[name][0] > edges[name] for name in read) for index in range(300))
        self.assertEqual(got["observed"], sum(low > 0 for _, _, low in read.values()))
        self.assertEqual(got["null_95th"], null[round(0.95 * 299)])
        self.assertAlmostEqual(got["null_mean"], fsum(null) / 300)
        self.assertEqual(got["share_of_null_at_or_above_observed"], sum(value >= got["observed"] for value in null) / 300)

    def test_counted_sessions_are_on_later_utc_days_and_three_hours_apart(self):
        day = 20 * 86_400
        sessions = [day + 3_600, day + 5 * 3_600, day + 86_400 + 1_800, day + 86_400 + 2 * 3_600, day + 3 * 86_400 - 1_800,
                    day + 3 * 86_400 + 1_800]
        self.assertEqual(all_markets._valid_sessions(sessions), [day + 3_600, day + 86_400 + 1_800, day + 3 * 86_400 - 1_800])

    def test_multiplicity(self):
        bh = all_markets.benjamini_hochberg
        self.assertEqual(bh({"a": 0.001, "b": 0.01, "c": 0.03, "d": 0.04, "e": 0.5}), {"a", "b", "c", "d"})
        self.assertEqual(bh({"a": 0.07, "b": 0.08}), {"a", "b"})            # step-up: the second rank carries the first
        self.assertEqual(bh({"a": 0.06, "b": 0.5}), set())
        self.assertEqual(bh({}), set())
        holm = all_markets.holm
        self.assertEqual(holm({"a": 0.001, "b": 0.02, "c": 0.04}, 0.05), {"a", "b", "c"})
        self.assertEqual(holm({"a": 0.02, "b": 0.03}, 0.025), set())
        self.assertEqual(holm({"a": 0.01, "b": 0.03}, 0.025), {"a"})

    def test_joint_draws_are_shared_and_ratios_equal_brute_force(self):
        joint = all_markets._Joint([7, 3, 5, 3], 50, "s")
        self.assertEqual(joint.order, [3, 5, 7])
        self.assertTrue(all(sum(times) == 3 for times in joint.counts))
        self.assertEqual(joint.counts, all_markets._Joint([3, 5, 7], 50, "s").counts)
        sums = {3: (1.0, 2.0), 7: (-1.0, 4.0)}
        for times, ratio in zip(joint.counts, joint.ratios(sums)):
            bottom = times[0] * 2.0 + times[2] * 4.0
            self.assertEqual(ratio, None if bottom == 0 else 100 * (times[0] * 1.0 - times[2] * 1.0) / bottom)
        self.assertEqual(all_markets._Joint([], 50, "s").counts, [])

    def test_the_null_count_centres_each_stratum_on_the_shared_draws(self):
        draws = [float(value) for value in range(-50, 51)]
        count = all_markets._count_null({"A": (0.0, draws, -49.0)})
        self.assertEqual((count["observed"], count["strata"]), (0, 1))
        self.assertAlmostEqual(count["null_mean"], 1 / 101)                 # only the draw at 50 lies above 49
        both = all_markets._count_null({"A": (0.0, draws, -49.0), "B": (10.0, [value + 10 for value in draws], 1.0)})
        self.assertEqual(both["observed"], 1)
        self.assertAlmostEqual(both["null_mean"], 2 / 101)
        self.assertEqual(both["share_of_null_at_or_above_observed"], 1 / 101)      # the two strata gain together, on one draw


class _FixedDraws:
    """Draws that are the value of the sums plus fixed offsets, so that quantiles and p-values are known."""

    def __init__(self, offsets):
        self.offsets = list(offsets)
        self.counts = [None] * len(self.offsets)

    def ratios(self, sums):
        value = 100 * fsum(top for top, _ in sums.values()) / fsum(bottom for _, bottom in sums.values())
        return [value + offset for offset in self.offsets]


class NullCheckTests(TestCase):
    MARKETS = [{"ticker": f"{stratum}-{hour}", "stratum": stratum, "anchor_hour": 1000 + hour, "volume": 50.0 + hour, "weight": 1.0 + hour % 3}
               for stratum, count in (("S1", 22), ("S2", 22), ("C", 3)) for hour in range(count)]
    STRATA = {name: {"kind": kind, "hits": 22} for name, kind in (("S1", "series"), ("S2", "series"), ("C", "context"))}

    def write(self, folder):
        (folder / "sample.json").write_text(json.dumps({"strata": self.STRATA, "markets": self.MARKETS}))

    def test_each_run_lays_weighted_results_of_mean_zero_on_the_sample(self):
        seen, calls, original = [], [], all_markets.read_strata

        def spy(sums, *rest):
            seen.append(sums)
            calls.append(rest)
            return original(sums, *rest)

        with tempfile.TemporaryDirectory() as name:
            self.write(Path(name))
            all_markets.read_strata = spy
            try:
                all_markets.null_check(Path(name), runs=1, resamples=10)
            finally:
                all_markets.read_strata = original
        rng = random.Random("0:null:normal:0")
        shock = {hour: rng.gauss(0.0, 0.01) for hour in sorted({item["anchor_hour"] for item in self.MARKETS})}
        want = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
        for item in self.MARKETS:
            contracts = item["volume"] * rng.lognormvariate(0.0, 1.0) * 0.3
            result = contracts * (shock[item["anchor_hour"]] + rng.gauss(0.0, 0.02))
            want[item["stratum"]][item["anchor_hour"]][0] += item["weight"] * result
            want[item["stratum"]][item["anchor_hour"]][1] += item["weight"] * contracts
        self.assertEqual(len(seen), 2)                                       # one run of each shape
        self.assertEqual(seen[0], {name: {hour: tuple(value) for hour, value in table.items()} for name, table in want.items()})
        for kinds, lost, complete, joint in calls:                          # the sample's strata, none lost, all complete
            self.assertEqual(kinds, {"S1": "series", "S2": "series", "C": "context"})
            self.assertEqual((lost, complete), ({}, {"S1": True, "S2": True, "C": True}))
            self.assertEqual(joint.order, sorted({item["anchor_hour"] for item in self.MARKETS}))
            self.assertEqual(joint.counts, all_markets._Joint({item["anchor_hour"] for item in self.MARKETS}, 10, "0:null-joint").counts)
        rng = random.Random("0:null:rare loss:0")                          # the rare-loss shape: +0.5 cents 95% of the time, -9.5 otherwise
        shock = {hour: 0.005 if rng.random() < 0.95 else -0.095 for hour in sorted({item["anchor_hour"] for item in self.MARKETS})}
        rare = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
        for item in self.MARKETS:
            contracts = item["volume"] * rng.lognormvariate(0.0, 1.0) * 0.3
            result = contracts * (shock[item["anchor_hour"]] + rng.gauss(0.0, 0.02))
            rare[item["stratum"]][item["anchor_hour"]][0] += item["weight"] * result
            rare[item["stratum"]][item["anchor_hour"]][1] += item["weight"] * contracts
        self.assertEqual(seen[1], {name: {hour: tuple(value) for hour, value in table.items()} for name, table in rare.items()})
        self.assertAlmostEqual(0.95 * 0.005 + 0.05 * -0.095, 0.0, places=15)

    def test_clear_losses_null_shares_and_null_95ths_are_counted_per_run(self):
        def reading(read, observed, null_95th, share, losses):
            lines = {name: {"read": name in read, "p": {"S1": 0.3, "S2": 0.05, "C": 0.7}[name] if name in read else None}
                     for name in ("S1", "S2", "C")}
            count = {"observed": observed, "strata": len(read)}
            if read:
                count.update(null_mean=0.1, null_95th=null_95th, share_of_null_at_or_above_observed=share)
            return {"strata": lines, "count": count, "read": len(read), "leads": [], "clear_losses": losses}

        readings = iter([reading(["S1", "S2"], 1, 1.0, 0.05, ["S1", "S2"]), reading([], 0, None, None, []),         # normal, runs 0 and 1
                         reading(["S1", "S2", "C"], 2, 1.0, 0.06, ["S1"]), reading(["S2"], 0, 0.0, 1.0, [])])         # rare loss
        original = all_markets.read_strata
        all_markets.read_strata = lambda *arguments: next(readings)
        try:
            with tempfile.TemporaryDirectory() as name:
                self.write(Path(name))
                shapes = all_markets.null_check(Path(name), runs=2, resamples=10)["shapes"]
        finally:
            all_markets.read_strata = original
        normal, rare = shapes["normal"], shapes["rare loss"]
        self.assertEqual((normal["share_of_runs_with_a_clear_loss"], normal["mean_clear_losses"]), (0.5, 1.0))
        self.assertEqual(normal["share_of_read_strata_with_upper_quantile_below_zero"], 1.0)        # 2 of the 2 strata read
        self.assertEqual(normal["share_of_runs_with_null_share_at_or_below_5_percent"], 0.5)         # exactly 0.05 counts
        self.assertEqual((normal["null_95th_by_run"], normal["mean_null_95th"]), ([1.0, None], 1.0))
        self.assertEqual((normal["share_of_runs_with_count_above_null_95th"],
                          normal["share_of_runs_with_count_at_or_above_null_95th_and_above_zero"]), (0.0, 0.5))
        self.assertEqual((rare["share_of_runs_with_a_clear_loss"], rare["mean_clear_losses"]), (0.5, 0.5))
        self.assertEqual(rare["share_of_read_strata_with_upper_quantile_below_zero"], 0.25)          # 1 of the 4 strata read
        self.assertEqual(rare["share_of_runs_with_null_share_at_or_below_5_percent"], 0.0)
        self.assertEqual((rare["null_95th_by_run"], rare["mean_null_95th"]), ([1.0, 0.0], 0.5))
        self.assertEqual((rare["share_of_runs_with_count_above_null_95th"],
                          rare["share_of_runs_with_count_at_or_above_null_95th_and_above_zero"]), (0.5, 0.5))
        self.assertEqual((normal["smallest_read_p_by_run"], rare["smallest_read_p_by_run"]), ([0.05, None], [0.05, 0.05]))
        self.assertEqual((normal["mean_strata_read"], normal["mean_strata_with_lower_quantile_above_zero"],
                          normal["share_of_read_strata_with_lower_quantile_above_zero"]), (1.0, 0.5, 0.5))     # counts, not leads (none)
        self.assertEqual((rare["mean_strata_read"], rare["mean_strata_with_lower_quantile_above_zero"],
                          rare["share_of_read_strata_with_lower_quantile_above_zero"]), (2.0, 1.0, 0.5))

    def test_the_reading_runs_on_synthetic_results_with_no_edge(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            self.write(folder)
            result = all_markets.null_check(folder, runs=4, resamples=60)
            saved = json.loads((folder / "null_check.json").read_text())
        self.assertEqual(saved, result)
        self.assertEqual(set(result["shapes"]), {"normal", "rare loss"})
        for shape in result["shapes"].values():
            self.assertEqual(len(shape["leads_by_run"]), 4)
            self.assertEqual(len(shape["smallest_read_p_by_run"]), 4)
            self.assertAlmostEqual(sum(shape["leads_by_run"]) / 4, shape["mean_leads"])
            self.assertEqual(sum(count > 0 for count in shape["leads_by_run"]) / 4, shape["share_of_runs_with_a_lead"])
            self.assertTrue(0.0 <= shape["share_of_runs_with_count_above_null_95th"] <= 1.0)
        for shape in result["shapes"].values():
            self.assertEqual(shape["runs"], 4)
            self.assertTrue(0.0 <= shape["share_of_runs_with_a_lead"] <= 1.0)
            self.assertLessEqual(shape["mean_strata_read"], 2.0)
        # The fixture's runs read strata (a null check that read none would show no lead by construction).
        self.assertEqual((result["shapes"]["normal"]["mean_strata_read"], result["shapes"]["rare loss"]["mean_strata_read"]), (1.0, 0.5))


class ConfirmWeekTests(TestCase):
    def test_the_confirmation_week_must_be_the_one_before_the_period(self):
        base = {"sample_sha256": "a", "places_sha256": "p", "reading": {"leads": [], "strata": {}}, "settings": COMPLETE, "markets": {}}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            for label, before in (("gap", (0, 8)), ("short", (1, 9)), ("after", (20, 29)), ("early", (-1, 8)), ("long", (-1, 9))):
                with self.subTest(label=label):
                    (folder / "p.json").write_text(json.dumps({**base, "sample": {"first_ts": 10, "last_ts": 19}}))
                    (folder / "c.json").write_text(json.dumps({**base, "sample": {"first_ts": before[0], "last_ts": before[1]}}))
                    with self.assertRaisesRegex(TripError, "not the one before the period"):
                        all_markets.confirm(folder / "p.json", folder / "c.json")
            (folder / "c.json").write_text(json.dumps({**base, "sample": {"first_ts": 0, "last_ts": 9}}))
            self.assertEqual(all_markets.confirm(folder / "p.json", folder / "c.json")["confirmed"], [])


class ConfirmTests(TestCase):
    """The confirmation reads the period's leads in the preceding week with Holm at 0.025 (the frozen rule)."""

    def reports(self, folder, there, settings=COMPLETE):
        markets = {"drawn": 3, "replayed": 2, "lost": 1}
        period = {"sample": {"first_ts": 10, "last_ts": 19}, "sample_sha256": "a", "places_sha256": "p", "settings": settings, "markets": markets,
                  "reading": {"leads": ["S1", "S2", "POOL"], "strata": {"S1": {"kind": "series"}, "S2": {"kind": "series"},
                                                                       "POOL": {"kind": "pooled"}}}}
        confirmation = {"sample": {"first_ts": 0, "last_ts": 9}, "sample_sha256": "b", "places_sha256": "p", "settings": settings, "markets": markets,
                        "reading": {"strata": there}}
        (folder / "period.json").write_text(json.dumps(period))
        (folder / "there.json").write_text(json.dumps(confirmation))
        return folder / "period.json", folder / "there.json"

    def test_holm_over_every_lead_with_those_not_read_at_one(self):
        there = {"S1": {"kind": "series", "read": True, "value": 2.0, "low": 0.5, "p": 0.004},
                 "S2": {"kind": "series", "read": True, "value": 1.0, "low": 0.1, "p": 0.013},
                 "POOL": {"kind": "series", "read": True, "value": 3.0, "low": 1.0, "p": 0.0001}}      # not the same kind of stratum
        with tempfile.TemporaryDirectory() as name:
            result = all_markets.confirm(*self.reports(Path(name), there))
        lines = result["strata"]
        self.assertEqual((lines["POOL"]["drawn_there_as_its_own_stratum"], lines["POOL"]["p_there"]), (False, 1.0))
        self.assertEqual(result["confirmed"], ["S1"])               # 0.004 <= 0.025 / 3; then 0.013 > 0.025 / 2 stops the steps
        self.assertFalse(lines["S2"]["holm_rejected"])
        self.assertEqual(result["period"], [10, 19])

    def test_a_lower_quantile_of_exactly_zero_there_confirms_nothing(self):
        there = {"S1": {"kind": "series", "read": True, "value": 2.0, "low": 0.0, "p": 0.001}}
        with tempfile.TemporaryDirectory() as name:
            result = all_markets.confirm(*self.reports(Path(name), there))
        self.assertTrue(result["strata"]["S1"]["holm_rejected"])                         # 0.001 <= 0.025 / 3
        self.assertEqual(result["confirmed"], [])

    def test_a_lead_needs_a_lower_quantile_above_zero_there_and_the_same_places(self):
        there = {"S1": {"kind": "series", "read": True, "value": 2.0, "low": -0.1, "p": 0.001},
                 "S2": {"kind": "series", "read": False, "value": 1.0, "low": 0.3, "p": 0.001}}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            result = all_markets.confirm(*self.reports(folder, there))
            self.assertEqual(result["confirmed"], [])
            self.assertTrue(result["strata"]["S1"]["holm_rejected"])
            self.assertEqual(result["strata"]["S2"]["p_there"], 1.0)
            period, other = self.reports(folder, there)
            changed = json.loads(other.read_text())
            other.write_text(json.dumps({**changed, "places_sha256": "q"}))
            with self.assertRaises(TripError):
                all_markets.confirm(period, other)


    def test_both_weeks_must_be_read_in_one_deciding_reading_and_the_reading_is_recorded(self):
        there = {"S1": {"kind": "series", "read": True, "value": 2.0, "low": 0.5, "p": 0.004}}
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            for settings, reading in ((COMPLETE, "complete tapes"), (FROZEN, "the frozen rule")):
                with self.subTest(reading=reading):           # complete tapes, (False, True), tells the two recorded options apart
                    result = all_markets.confirm(*self.reports(folder, there, settings))
                    self.assertEqual((result["live_only"], result["still_failing_lost"], result["reading"], result["confirmed"]),
                                     (settings["live_only"], True, reading, ["S1"]))
            for which in (0, 1):
                with self.subTest(week=("period", "confirmation")[which]):
                    paths = self.reports(folder, there)
                    changed = json.loads(paths[which].read_text())
                    paths[which].write_text(json.dumps({**changed, "settings": FROZEN}))
                    with self.assertRaisesRegex(TripError, "not read the same way"):
                        all_markets.confirm(*paths)

    def test_only_a_deciding_reading_made_once_fetching_stopped_at_the_frozen_settings_is_read(self):
        there = {"S1": {"kind": "series", "read": True, "value": 2.0, "low": 0.5, "p": 0.004}}
        cases = {
            "a context reading": ({"settings": {**COMPLETE, "still_failing_lost": False}}, "a context reading"),
            "the other context reading": ({"settings": {**FROZEN, "still_failing_lost": False}}, "a context reading"),
            "no settings": ({"settings": None}, "does not record"),
            "settings left out": ({"settings": {"live_only": False, "still_failing_lost": True}}, "does not record"),
            "a setting as text": ({"settings": {**COMPLETE, "live_only": "false"}}, "does not record"),
            "a setting as a number": ({"settings": {**COMPLETE, "still_failing_lost": 1}}, "does not record"),
            "settings as a list": ({"settings": [False, True, True]}, "does not record"),
            "other replay settings": ({"settings": {**COMPLETE, "the_frozen_settings": False}}, "not replayed at the frozen settings"),
            "a market not finished": ({"markets": {"drawn": 3, "replayed": 2, "not finished": 1}}, "before fetching stopped"),
            "a market not attempted": ({"markets": {"drawn": 3, "replayed": 2, "not attempted": 1}}, "before fetching stopped"),
            "no market counts": ({"markets": None}, "before fetching stopped"),
        }
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            for label, (change, message) in cases.items():
                for which in (0, 1):
                    with self.subTest(label, week=("period", "confirmation")[which]):
                        paths = self.reports(folder, there)
                        paths[which].write_text(json.dumps({**json.loads(paths[which].read_text()), **change}))
                        with self.assertRaisesRegex(TripError, ("the period report", "the confirmation week report")[which] + ".*" + message):
                            all_markets.confirm(*paths)
            paths = self.reports(folder, there)
            paths[0].write_text(json.dumps([COMPLETE]))
            with self.assertRaisesRegex(TripError, "the period report does not record"):
                all_markets.confirm(*paths)

    def test_the_holm_family_can_be_given_and_each_of_its_leads_must_be_a_lead_of_the_period(self):
        there = {"S1": {"kind": "series", "read": True, "value": 2.0, "low": 0.5, "p": 0.01},
                 "S2": {"kind": "series", "read": True, "value": 1.0, "low": 0.1, "p": 0.2}}
        with tempfile.TemporaryDirectory() as name:
            paths = self.reports(Path(name), there)
            own = all_markets.confirm(*paths)
            given = all_markets.confirm(*paths, leads=["S1", "S2", "S1"])
            none = all_markets.confirm(*paths, leads=[])
            with self.assertRaisesRegex(TripError, "S9 is not a lead of the period report"):
                all_markets.confirm(*paths, leads=["S1", "S9"])
        self.assertEqual((own["leads"], own["confirmed"]), (["S1", "S2", "POOL"], []))     # 0.01 > 0.025 / 3: POOL was not drawn there
        self.assertEqual((given["leads"], given["leads_of_the_period_report"], given["confirmed"]), (["S1", "S2"], ["S1", "S2", "POOL"], ["S1"]))
        self.assertEqual((none["leads"], none["strata"], none["confirmed"]), ([], {}, []))


class DecideTests(TestCase):
    """The two deciding readings decide together: a lead of both, confirmed in both (ADR-036's amendment of 2026-12-13)."""

    STRATA = {"S1": {"kind": "series"}, "S2": {"kind": "series"}, "S3": {"kind": "series"}}

    def write(self, folder, name, settings, leads=(), there=None, sample=("a", 10, 19), places="p"):
        digest, first, last = sample
        path = Path(folder) / f"{name}.json"
        path.write_text(json.dumps({"sample": {"first_ts": first, "last_ts": last}, "sample_sha256": digest, "places_sha256": places,
                                    "settings": settings, "markets": {"drawn": 3, "replayed": 3},
                                    "reading": {"leads": list(leads), "strata": self.STRATA if there is None else there}}))
        return path

    def line(self, low, p):
        return {"kind": "series", "read": True, "value": 1.0, "low": low, "p": p}

    def test_a_lead_is_a_stratum_both_readings_give_and_it_is_confirmed_only_when_both_confirm_it(self):
        week = ("b", 0, 9)
        with tempfile.TemporaryDirectory() as name:
            complete, frozen = self.write(name, "ct", COMPLETE, ["S1", "S2"]), self.write(name, "fr", FROZEN, ["S1", "S2", "S3"])
            complete_there = self.write(name, "ct_there", COMPLETE, there={"S1": self.line(0.5, 0.01), "S2": self.line(0.2, 0.012)}, sample=week)
            frozen_there = self.write(name, "fr_there", FROZEN, there={"S1": self.line(0.4, 0.01), "S2": self.line(0.3, 0.2)}, sample=week)
            leads = all_markets.deciding_leads(complete, frozen)
            result = all_markets.decide(complete, complete_there, frozen, frozen_there)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                codes = (main(["leads", str(complete), str(frozen)]),
                         main(["decide", str(complete), str(complete_there), str(frozen), str(frozen_there)]),
                         main(["confirm", str(frozen), str(frozen_there), "--leads", "S1,S2"]))
        self.assertEqual(leads, {"leads": ["S1", "S2"], "only": "S1,S2",
                                 "leads_of_one_reading_only": {"complete tapes": [], "the frozen rule": ["S3"]}})
        self.assertEqual((result["complete tapes"]["confirmed"], result["the frozen rule"]["confirmed"], result["confirmed"]),
                         (["S1", "S2"], ["S1"], ["S1"]))
        # S3, a lead of the frozen rule's reading only, is not in its Holm family: 0.01 <= 0.025 / 2, though 0.01 > 0.025 / 3.
        self.assertEqual((result["the frozen rule"]["leads"], result["the frozen rule"]["leads_of_the_period_report"]), (["S1", "S2"], ["S1", "S2", "S3"]))
        self.assertEqual((result["complete tapes"]["reading"], result["the frozen rule"]["reading"]), ("complete tapes", "the frozen rule"))
        self.assertEqual(codes, (0, 0, 0))
        printed = json.loads("[" + out.getvalue().replace("}\n{", "},\n{") + "]")
        self.assertEqual((printed[0], printed[1]["confirmed"], printed[2]["confirmed"]), (leads, ["S1"], ["S1"]))

    def test_the_leads_need_both_deciding_readings_of_one_sample_at_one_set_of_places(self):
        with tempfile.TemporaryDirectory() as name:
            complete, frozen = self.write(name, "ct", COMPLETE, ["S1"]), self.write(name, "fr", FROZEN, ["S1"])
            cases = {"swapped": ((frozen, complete), "the first report is not the complete-tapes reading"),
                     "both complete tapes": ((complete, complete), "the second report is not the frozen rule's reading"),
                     "a context reading": ((complete, self.write(name, "ctx", {**FROZEN, "still_failing_lost": False}, ["S1"])), "a context reading"),
                     "another sample": ((complete, self.write(name, "other", FROZEN, ["S1"], sample=("z", 10, 19))), "not of one sample"),
                     "other places": ((complete, self.write(name, "moved", FROZEN, ["S1"], places="q")), "not of one sample")}
            for label, (paths, message) in cases.items():
                with self.subTest(label), self.assertRaisesRegex(TripError, message):
                    all_markets.deciding_leads(*paths)
            none = all_markets.deciding_leads(complete, self.write(name, "fr2", FROZEN, ["S2"]))
        self.assertEqual(none, {"leads": [], "only": "", "leads_of_one_reading_only": {"complete tapes": ["S1"], "the frozen rule": ["S2"]}})

    def test_each_reading_reads_its_own_confirmation_week_and_both_weeks_are_of_one_sample(self):
        there = {"S1": self.line(0.5, 0.01)}
        with tempfile.TemporaryDirectory() as name:
            complete, frozen = self.write(name, "ct", COMPLETE, ["S1"]), self.write(name, "fr", FROZEN, ["S1"])
            complete_there = self.write(name, "ct_there", COMPLETE, there=there, sample=("b", 0, 9))
            frozen_there = self.write(name, "fr_there", FROZEN, there=there, sample=("b", 0, 9))
            elsewhere = self.write(name, "fr_elsewhere", FROZEN, there=there, sample=("c", 0, 9))
            self.assertEqual(all_markets.decide(complete, complete_there, frozen, frozen_there)["confirmed"], ["S1"])
            with self.assertRaisesRegex(TripError, "not read the same way"):
                all_markets.decide(complete, frozen_there, frozen, complete_there)
            with self.assertRaisesRegex(TripError, "the confirmation week's two reports are not of one sample"):
                all_markets.decide(complete, complete_there, frozen, elsewhere)


class CommandTests(TestCase):
    def test_errors_are_reported_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as name:
            error = io.StringIO()
            with contextlib.redirect_stderr(error), contextlib.redirect_stdout(io.StringIO()):
                code = main(["draw", str(Path(name) / "nothing"), str(Path(name) / "out")])
            self.assertEqual(code, 1)
            self.assertTrue(error.getvalue().startswith("error: "))

    def test_a_malformed_report_or_an_empty_only_is_an_error_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            texts = ('{"settings": null}', "[1, 2]", json.dumps({"settings": {**COMPLETE, "live_only": "false"}}), "{}")
            for text in texts:
                with self.subTest(text):
                    for item in ("p.json", "c.json"):
                        (folder / item).write_text(text)
                    for command in (["confirm", "p.json", "c.json"], ["leads", "p.json", "c.json"]):
                        error = io.StringIO()
                        with contextlib.redirect_stderr(error), contextlib.redirect_stdout(io.StringIO()):
                            code = main([command[0]] + [str(folder / item) for item in command[1:]])
                        self.assertEqual(code, 1)
                        self.assertRegex(error.getvalue(), "^error: the (period|first) report does not record")
            error = io.StringIO()
            with contextlib.redirect_stderr(error), contextlib.redirect_stdout(io.StringIO()):
                code = main(["draw", str(folder / "nothing"), str(folder / "out"), "--only", ","])
            self.assertEqual((code, error.getvalue()), (1, "error: --only names no stratum: with no leads there is no confirmation week to draw\n"))
            self.assertFalse((folder / "out").exists())
