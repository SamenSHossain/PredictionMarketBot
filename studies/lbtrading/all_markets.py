"""Experiment 6: section 6's micro round trip on a frozen sample of every other Kalshi series (ADR-036).

Section 6 replayed a resting exit a set distance from every maker fill (``round_trips.replay``)
on complete public tapes of Kalshi's 15-minute markets. This module applies the same replay, with
each market's maker fee, to a sample of every other series that settled markets in one week, by
the rule frozen in ``all_markets_rule.json`` before any tape was fetched:

1. ``scan`` lists every settled market of the period except combos (``mve_filter=exclude``), in
   chunks of close times, so that a chunk that keeps failing can be listed again on its own, and
   saves the venue's list of series (category, frequency, fee type and multiplier of each).
2. ``draw`` keeps the binary markets on one-cent grids that traded and settled yes or no, less
   the 15-minute series that section 6 replayed, and gives each its anchored close hour (the
   latest close of its event, or of its game for Sports), the cluster that the reading
   resamples. A series that 30 volume-proportional draws are expected to spread over at least
   20 anchored hours is its own stratum; the others are pooled by category, and a pool that
   fails the same test is context only. Each stratum gets 30 systematic draws of anchored hours
   by volume (10 for context) and one market of each drawn hour by volume; a market drawn
   ``n`` times stands for ``n * V / (K * v)`` markets. ``sample.json`` records the draw and the
   order in which ``fetch`` reads the markets.
3. ``fetch`` saves every print of each drawn market, block trades left out and counted, only
   when the prints add up to the listed volume, reading the venue's archive of old prints
   (``/historical/trades``) when the live endpoint's fall short (ADR-036's amendment of
   2026-12-13); the two copies of a print both hold must agree, and each attempt that read the
   live endpoint to its end records what its prints added up to. A tape over 2,000 pages, both
   endpoints' counted, is recorded and left.
   The venue's history of series fee changes is saved when a run starts and ends, and the first
   60 drawn events are read for fee overrides. A run resumes where the last one stopped.
4. ``books`` is one session of book reads: up to 5 open two-sided markets of each drawn series
   closing within a week, read 10 times a minute apart. ``places`` turns the rows of at least
   two sessions on different UTC days into each series' place in the queue (section 6's rule)
   and writes ``places.json``, whose SHA-256 is committed before any tape is replayed.
5. ``null-check`` runs the reading on synthetic results with no edge laid on the drawn sample.
   ``statuses`` gives each drawn market's status in the four readings of item 6, replaying
   nothing. After the reports, ``leads`` gives the period's leads; the preceding week is drawn
   for them with ``draw --only``, fetched, and reported in both deciding readings at the
   period's frozen places; ``decide`` confirms them (``confirm`` reads one reading's two weeks).
6. ``report`` replays every saved market at its maker fee and reads each stratum's confirmatory
   cell (the one-cent exit at its series' place, entries between 10 and 90 cents, result at
   settlement, fees rounded up to $0.0001 a fill) on 4,000 joint draws of anchored hours: the
   gate, intervals, leads under Benjamini-Hochberg, and the count of gains against its null.
   Every other cell, the pooled rows and the categories are exploratory or description. Once
   fetching has stopped, two readings decide together: complete tapes, ``--still-failing-lost``,
   and the frozen rule's, ``--live-only --still-failing-lost`` (what ``/markets/trades`` alone
   would have given). A stratum is a lead only when both give it; the confirmation week is
   drawn for exactly those leads; and a lead is confirmed only when it is confirmed in both
   readings, each with those leads as its Holm family (ADR-036's amendment of 2026-12-13).
   The other two readings are context. ``settings.reading`` names a report's reading.

The maker fee of a market is ``rate * multiplier * p * (1 - p)`` a contract, rounded up a fill,
with the rate of its fee type (``round_trips.MAKER_RATES``) and the type and multiplier that the
series' fee history gives for the market's life (the series' listing when the history has none).
Keyless GETs only; nothing here places an order. Standard library only, like the other studies.

    python3 studies/lbtrading/all_markets.py scan data/exp6/universe --first 1796323973 --last 1796928772
    python3 studies/lbtrading/all_markets.py draw data/exp6/universe data/exp6/sample
    python3 studies/lbtrading/all_markets.py fetch data/exp6/sample          # again until nothing is left to try
    python3 studies/lbtrading/all_markets.py books data/exp6/sample          # twice, on different UTC days
    python3 studies/lbtrading/all_markets.py places data/exp6/sample
    python3 studies/lbtrading/all_markets.py null-check data/exp6/sample
    # Once fetching has stopped: the statuses, then the two deciding readings and their leads.
    python3 studies/lbtrading/all_markets.py statuses data/exp6/sample > data/exp6/statuses.json
    python3 studies/lbtrading/all_markets.py report data/exp6/sample --still-failing-lost --workers 4 > data/exp6/report.json
    python3 studies/lbtrading/all_markets.py report data/exp6/sample --live-only --still-failing-lost --workers 4 > data/exp6/report_live_only.json
    python3 studies/lbtrading/all_markets.py leads data/exp6/report.json data/exp6/report_live_only.json > data/exp6/leads.json
    # With leads only (none: nothing to confirm): the preceding week, drawn for them, fetched until nothing is
    # left to try, and reported in both deciding readings at the period's frozen places.
    python3 studies/lbtrading/all_markets.py scan data/exp6/confirm_universe --first 1795719173 --last 1796323972
    python3 studies/lbtrading/all_markets.py draw data/exp6/confirm_universe data/exp6/confirm --only <leads.json's only>
    cp data/exp6/sample/places.json data/exp6/confirm/places.json
    python3 studies/lbtrading/all_markets.py fetch data/exp6/confirm         # again until nothing is left to try
    python3 studies/lbtrading/all_markets.py report data/exp6/confirm --still-failing-lost --workers 4 > data/exp6/confirm_report.json
    python3 studies/lbtrading/all_markets.py report data/exp6/confirm --live-only --still-failing-lost --workers 4 > data/exp6/confirm_report_live_only.json
    python3 studies/lbtrading/all_markets.py decide data/exp6/report.json data/exp6/confirm_report.json \
        data/exp6/report_live_only.json data/exp6/confirm_report_live_only.json
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from math import fsum, isfinite
from operator import mul
from pathlib import Path
import random
from statistics import median
import sys
import time
from typing import Iterable, Sequence
from urllib.parse import quote

from taker_flow import FlowError, PublicReader, read_prints
import round_trips
from round_trips import (HOLD, MAKER_RATES, MARK_LAST, MARK_SIDES, MIDDLE, THROUGH, TOUCH, TripError, Window, maker_account,
                         queue_rule, replay)


CHUNK = 10_800                      # seconds of close times listed per chunk
HOUR = 3_600                        # seconds in the anchored close hour, the resampling unit
QUEUES = (10.0, 30.0, 100.0, 300.0, 1000.0)       # contracts ahead of the exit, as in section 6's other series
GRIDS = ("linear_cent", "tapered_deci_cent")      # price grids with one-cent steps from 10 to 90 cents
SKIP_FREQUENCIES = ("fifteen_min",)               # series that section 6 replayed
RULE_FILE = "all_markets_rule.json"               # the frozen rule (ADR-036), beside this module
REPOSITORY = Path(__file__).resolve().parents[2]  # a sample drawn from the repository root names its universe from there
MIN_HOURS = 20                                    # expected distinct anchored hours a stratum needs to be read
HITS = 30                                         # draws in a stratum that is read
CONTEXT_HITS = 10                                 # draws in a context pool
SEED = 0
MAX_PAGES = 2_000                                 # pages of 1,000 prints; a longer tape is recorded once and not saved
BOOK_MARKETS = 5                                  # open markets chosen per drawn series in a book session
BOOK_READS = 10                                   # reads of the chosen markets in a session
BOOK_GAP = 60.0                                   # seconds at least between the starts of two reads
BOOK_WINDOW = 7 * 24 * 3_600                      # a session chooses among markets closing within this many seconds
BOOK_BATCH = 50                                   # tickers per GET /markets?tickers=
LEAST_BOOK_ROWS, LEAST_BOOK_MARKETS, LEAST_SESSIONS = 10, 3, 2      # books needed to place a series; otherwise last
SESSION_GAP = 3 * 3_600                           # seconds at least between two counted sessions, on different UTC days
THRESHOLDS = (0.01, 0.02, 0.05)                   # exit distances replayed; the first is the confirmatory one
CONFIRM_THRESHOLD = 0.01
LOT, DELAY = 100.0, 0.25                          # contracts an entry takes at most; seconds before the exit rests
AUDIT_EVENTS = 60                                 # drawn events read for fee overrides
CONFIRM_ALPHA = 0.025                             # Holm's level over the leads in the confirmation week
NULL_RUNS = 200                                   # synthetic runs of each shape in the null check
RETRYABLE = "request kept failing"                # the reader's reason when the venue gave no answer: asking again may work
# Where a market's prints are read: the live endpoint, then, when its prints fall short of the listed volume, the
# venue's archive of prints older than its cutoff (GET /historical/cutoff, trades_created_ts). Amendment of 2026-12-13.
TRADE_SOURCES = ("/markets/trades", "/historical/trades")
SHORT = "the prints add up to"                    # how a volume mismatch's reason starts
ARCHIVED = "its prints from /markets/trades, the one endpoint the rule names, fall short of the listed volume"   # lost read live only
DIFFERING = "of the prints both endpoints hold differ between them"   # how a failure on a print the two endpoints disagree on reads
READINGS = {(False, True): "complete tapes", (True, True): "the frozen rule", (False, False): "context", (True, False): "context"}
DECIDING = ("complete tapes", "the frozen rule")   # the two readings that decide leads and confirmation together
STILL_FAILING = "requests kept failing when fetching stopped"   # why a market whose last attempt kept failing is lost, at the stop
FEE_QUANTUM, STRESS_QUANTUM = 0.0001, 0.01        # dollars a fill's maker fee is rounded up to; the cent is a stress
READ_DRAWS = 4_000                                # joint draws of anchored hours
LOW_Q, HIGH_Q = 0.0125, 0.9875                    # quantiles of the drawn ratios
BH_Q = 0.10                                       # Benjamini-Hochberg rate over the read strata
LEAST_READ_HOURS, LEAST_KISH, MOST_HOUR_SHARE, LEAST_LOSING_HOURS, MOST_LOST = 20, 10.0, 0.25, 3, 0.10    # the reading gate
BLOCKS = {"6-hour blocks": 6, "UTC days": 24}     # cluster sensitivities, in anchored hours
KEEP_FIELDS = ("ticker", "event_ticker", "market_type", "open_time", "close_time", "settlement_ts", "result",
               "settlement_value_dollars", "volume_fp", "open_interest_fp", "price_level_structure", "strike_type", "status")
TRADE_FIELDS = ("slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price", "trade_id")
DEPTH_FIELDS = ("observed_ts", "ticker", "series", "seconds_left", "yes_bid", "bid_size", "yes_ask", "ask_size", "bid_size_2c", "ask_size_2c")
SESSION_FIELDS = DEPTH_FIELDS + ("session",)
# Columns of a replay cell (round_trips.replay with three horizons): entries, contracts, no-edge contracts, then
# (filled, result) at 1 s, 5 s, 30 s and settlement, then the result with no exit at those four times.
CONTRACTS, NO_EDGE, FILLED_CLOSE, RESULT_CLOSE, HELD_CLOSE = 1, 2, 9, 10, 14
POINTS = {"1s": 4, "5s": 6, "30s": 8, "close": 10}
# Columns of a maker account row: contracts, paired, margin, open, open result, fees.
ACCOUNT = ("contracts", "paired", "margin", "open", "open_result", "fees")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TripError(message)


def _reason(exc: Exception) -> str:
    """Our own message, or only the kind of error when the text may come from the venue."""
    return str(exc) if isinstance(exc, (FlowError, TripError)) else f"failed: {type(exc).__name__}"


def _write(path: Path, text: str) -> None:
    """Write under a temporary name, then rename, so a file that exists is whole."""
    part = path.with_name(path.name + ".part")
    part.write_text(text, encoding="utf-8")
    part.replace(path)


def _mend(path: Path) -> None:
    """End a file on a newline when a stopped run cut its last line, so that the next appended line stands alone."""
    if path.exists() and path.stat().st_size:
        with open(path, "rb") as handle:
            handle.seek(-1, 2)
            cut = handle.read(1) != b"\n"
        if cut:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("\n")


def _stamp(text) -> float:
    """Epoch seconds of a venue time; a time without a zone is refused."""
    _require(isinstance(text, str) and bool(text), "a time is missing")
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TripError("a time cannot be read") from exc
    _require(moment.tzinfo is not None, "a time names no zone")
    return moment.timestamp()


# ---------------------------------------------------------------- scan

def chunk_bounds(first: int, last: int, size: int = CHUNK) -> list[tuple[int, int]]:
    """Inclusive chunks of close times that cover ``first`` to ``last``."""
    _require(first <= last and size >= 1, "the period must not end before it starts, and a chunk must be at least one second")
    bounds, start = [], first
    while start <= last:
        bounds.append((start, min(start + size - 1, last)))
        start += size
    return bounds


def scan(reader, directory: Path, first: int, last: int, size: int = CHUNK, progress=None) -> dict:
    """List every settled market closing from ``first`` to ``last`` except combos, chunk by chunk.

    A chunk is written to ``chunks/<first>-<last>.jsonl`` once all its pages are read, and a
    chunk already written is not read again; one that keeps failing is listed in the run's
    line of ``scan_log.jsonl`` and in ``scan_meta.json``, and the next run tries it again.
    The venue's list of series is saved once, to ``series.json``, with the time it was read
    (``read_at``).
    """
    directory = Path(directory)
    chunks = directory / "chunks"
    chunks.mkdir(parents=True, exist_ok=True)
    started, requests, failed = time.time(), 0, {}
    if not (directory / "series.json").exists():
        payload = reader.get("/series", {})
        requests += 1
        _require(isinstance(payload.get("series"), list) and len(payload["series"]) > 0, "the venue listed no series")
        _write(directory / "series.json", json.dumps({**payload, "read_at": time.time()}))
    bounds = chunk_bounds(first, last, size)
    for low, high in bounds:
        path = chunks / f"{low}-{high}.jsonl"
        if path.exists():
            continue
        rows, cursor, pages = [], None, 0
        try:
            while True:
                page = reader.get("/markets", {"status": "settled", "min_close_ts": low, "max_close_ts": high, "limit": 1000,
                                               "mve_filter": "exclude", "cursor": cursor})
                pages += 1
                requests += 1
                listed = page.get("markets", [])
                rows.extend(json.dumps({key: market.get(key) for key in KEEP_FIELDS}) for market in listed)
                cursor = page.get("cursor")
                if not cursor or not listed:
                    break
        except (FlowError, AttributeError, TypeError) as exc:
            failed[f"{low}-{high}"] = {"pages_read": pages, "reason": _reason(exc)}
            continue
        _write(path, "".join(row + "\n" for row in rows))
        if progress:
            progress(f"chunk {low}-{high}: {len(rows)} markets in {pages} pages")
    done = sum((chunks / f"{low}-{high}.jsonl").exists() for low, high in bounds)
    meta = {"first_ts": first, "last_ts": last, "chunk_seconds": size, "chunks": len(bounds), "chunks_done": done, "failed": failed}
    _write(directory / "scan_meta.json", json.dumps(meta, indent=1))
    with open(directory / "scan_log.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps({"started": round(started), "finished": round(time.time()), "requests": requests, **meta}) + "\n")
    return meta


# ---------------------------------------------------------------- draw

def series_of(event: str, series: Iterable[str] | None = None) -> str | None:
    """The series ticker of an event ticker.

    Event tickers are the series ticker, a hyphen and the event's own part. Without a list
    of series this is the part before the first hyphen; with one, the longest listed series
    that the event ticker starts with followed by a hyphen (a few old series tickers hold a
    hyphen themselves), or None when no listed series fits.
    """
    if series is None:
        return event.split("-", 1)[0]
    parts = event.split("-")
    for count in range(len(parts) - 1, 0, -1):
        name = "-".join(parts[:count])
        if name in series:
            return name
    return None


def why_left_out(market: dict, series: Iterable[str], first: float, last: float, grids: Sequence[str] = GRIDS) -> str | None:
    """Why a listed market is not replayed, or None for a market that is."""
    if market.get("market_type") != "binary":
        return "not binary"
    if market.get("result") not in ("yes", "no"):
        return f"result {market.get('result')!r}"
    try:
        value = float(str(market.get("settlement_value_dollars")))
        volume = float(str(market.get("volume_fp")))
        close = _stamp(market.get("close_time"))
    except (TypeError, ValueError, TripError):
        return "unreadable settlement, volume or close time"
    if value != (1.0 if market["result"] == "yes" else 0.0):
        return "settlement value does not match the result"
    if not volume > 0 or not isfinite(volume):
        return "no volume"
    if not first <= close <= last:
        return "closed outside the period"
    if not isinstance(market.get("ticker"), str) or not market["ticker"] or not isinstance(market.get("event_ticker"), str):
        return "no ticker"
    if market.get("price_level_structure") not in grids:
        return "price grid without one-cent steps from 10 to 90 cents"
    if series_of(market["event_ticker"], series) is None:
        return "unknown series"
    return None


def read_universe(directory: Path) -> tuple[list[dict], dict[str, dict], dict]:
    """The scan's markets (each once), the series by ticker, and the scan's meta; an incomplete scan is refused."""
    directory = Path(directory)
    meta = json.loads((directory / "scan_meta.json").read_text(encoding="utf-8"))
    bounds = chunk_bounds(meta["first_ts"], meta["last_ts"], meta["chunk_seconds"])
    missing = [f"{low}-{high}" for low, high in bounds if not (directory / "chunks" / f"{low}-{high}.jsonl").exists()]
    _require(not missing, f"the scan is incomplete: {len(missing)} chunks were not listed; run scan again")
    markets, seen = [], set()
    for low, high in bounds:
        with open(directory / "chunks" / f"{low}-{high}.jsonl", encoding="utf-8") as handle:
            for line in handle:
                market = json.loads(line)
                if market.get("ticker") not in seen:
                    seen.add(market.get("ticker"))
                    markets.append(market)
    listed = json.loads((directory / "series.json").read_text(encoding="utf-8"))["series"]
    series = {item["ticker"]: item for item in listed if isinstance(item, dict) and isinstance(item.get("ticker"), str)}
    return markets, series, meta


def anchor_hours(markets: Sequence[dict], series: dict[str, dict]) -> dict[str, int]:
    """Each listed market's anchored close hour, the cluster that ``report`` resamples.

    The UTC hour (``floor(t / 3600)``) of the latest close among the listed markets of the
    market's group: for a series of the Sports category its game, named by the event ticker
    after the series prefix and shared across series (a game's winner, spread and totals);
    otherwise its event. Markets of one event or game close at different times, early once
    the event is decided, so their own close hours would split one outcome across clusters.
    """
    group_of: dict[str, tuple] = {}
    latest: dict[tuple, float] = {}
    for market in markets:
        ticker, event = market.get("ticker"), market.get("event_ticker")
        if not isinstance(ticker, str) or not isinstance(event, str):
            continue
        name = series_of(event, series)
        own = event[len(name) + 1:] if name else ""
        key = ("game", own) if own and series[name].get("category") == "Sports" else ("event", event)
        group_of[ticker] = key
        when = _when(market.get("close_time"))
        if isfinite(when) and when > latest.get(key, float("-inf")):
            latest[key] = when
    return {ticker: int(latest[key] // HOUR) for ticker, key in group_of.items() if key in latest}


def _systematic(sizes: Sequence[float], hits: int, rng: random.Random) -> tuple[list[int], float, float]:
    """Indexes of ``hits`` systematic draws with chances proportional to ``sizes``, the random start and the step."""
    total = fsum(sizes)
    _require(hits >= 1 and total > 0 and all(isfinite(size) and size > 0 for size in sizes), "a systematic draw needs positive sizes")
    step = total / hits
    start = rng.random() * step
    point, running, chosen = start, 0.0, []
    for index, size in enumerate(sizes):
        running += size
        while len(chosen) < hits and point < running:
            chosen.append(index)
            point += step
    while len(chosen) < hits:               # a last point lost to rounding belongs to the last unit
        chosen.append(len(sizes) - 1)
    return chosen, start, step


def expected_hours(sizes: Sequence[float], hits: int) -> float:
    """Expected number of distinct units among ``hits`` systematic draws with chances proportional to ``sizes``.

    A unit of size ``s`` out of ``S`` is drawn at least once with chance ``min(1, hits * s / S)``.
    """
    total = fsum(sizes)
    return fsum(min(1.0, hits * size / total) for size in sizes) if total > 0 else 0.0


def _digest(paths: Iterable[Path]) -> str:
    """SHA-256 of the files' bytes, in order."""
    digest = hashlib.sha256()
    for path in paths:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    return digest.hexdigest()


def draw(universe: Path, directory: Path, min_hours: int = MIN_HOURS, hits: int = HITS, context_hits: int = CONTEXT_HITS,
         seed: int = SEED, only: Sequence[str] = (), skip_frequencies: Sequence[str] = SKIP_FREQUENCIES,
         grids: Sequence[str] = GRIDS) -> dict:
    """Draw the sample from a complete scan and write ``sample.json`` (the frozen rule, ADR-036).

    Kept markets (``why_left_out``, less the 15-minute series that section 6 replayed) are
    grouped into strata. A series is its own stratum when ``hits`` draws would be expected to
    reach at least ``min_hours`` distinct anchored close hours (``anchor_hours``,
    ``expected_hours`` of its hours' volumes); the other series are pooled by category, a pool
    that passes the same test being read like a series and any other pool being context
    only. Each stratum gets ``hits`` draws (``context_hits`` for context)
    by systematic sampling with chances proportional to volume: its anchored hours in time
    order, each sized by the kept volume closing in it, a random start from a generator seeded
    by the seed and the stratum, then one market of each drawn hour with chance proportional
    to its volume, from the same generator. A market drawn ``n`` times of a stratum's ``K``,
    with volume ``v`` in a stratum of volume ``V``, stands for ``n * V / (K * v)`` markets,
    so the weighted volume of a stratum's draws is its volume exactly. Markets are listed in
    the order ``fetch`` reads them: the series strata by volume, then the read pools, then
    the context pools, each stratum's markets shuffled with a generator seeded by the seed and
    the stratum. ``only`` limits the draw to the named strata (series tickers, or ``pool:``
    and a category).
    """
    _require(min_hours >= 1 and hits >= 1 and context_hits >= 1, "min_hours, hits and context_hits must be positive")
    markets, series, meta = read_universe(universe)
    anchors = anchor_hours(markets, series)
    reasons: Counter = Counter()
    by_series: dict[str, list[dict]] = defaultdict(list)
    for market in markets:
        reason = why_left_out(market, series, meta["first_ts"], meta["last_ts"], grids)
        name = series_of(market["event_ticker"], series) if reason is None else None
        if reason is None and series[name].get("frequency") in skip_frequencies:
            reason = f"{series[name]['frequency']} series, replayed in section 6"
        if reason:
            reasons[reason] += 1
        else:
            by_series[name].append(market)
    def reach(rows: Iterable[dict]) -> float:
        volumes: dict[int, float] = defaultdict(float)
        for market in rows:
            volumes[anchors[market["ticker"]]] += float(market["volume_fp"])
        return expected_hours([volumes[hour] for hour in sorted(volumes)], hits)

    members: dict[str, list[str]] = defaultdict(list)
    kinds: dict[str, str] = {}
    for name in sorted(by_series):
        if reach(by_series[name]) >= min_hours:
            members[name].append(name)
            kinds[name] = "series"
        else:
            members["pool:" + str(series[name].get("category") or "none")].append(name)
    for pool in sorted(set(members) - set(kinds)):
        kinds[pool] = "pooled" if reach(market for name in members[pool] for market in by_series[name]) >= min_hours else "context"
    if only:
        for stratum in sorted(set(members) - set(only)):
            reasons["stratum not asked for"] += sum(len(by_series[name]) for name in members[stratum])
            del members[stratum], kinds[stratum]
    strata, chosen = {}, []
    for stratum in sorted(members):
        kept = sorted((market for name in members[stratum] for market in by_series[name]), key=lambda market: market["ticker"])
        by_hour: dict[int, list[dict]] = defaultdict(list)
        for market in kept:
            by_hour[anchors[market["ticker"]]].append(market)
        hours = sorted(by_hour)
        sizes = [fsum(float(market["volume_fp"]) for market in by_hour[hour]) for hour in hours]
        count = context_hits if kinds[stratum] == "context" else hits
        rng = random.Random(f"{seed}:{stratum}")
        positions, start, step = _systematic(sizes, count, rng)
        drawn = []
        for position in positions:
            group = by_hour[hours[position]]
            drawn.append(rng.choices(group, weights=[float(market["volume_fp"]) for market in group])[0])
        volume = fsum(sizes)
        times = Counter(market["ticker"] for market in drawn)
        order = sorted(times)
        random.Random(f"{seed}:order:{stratum}").shuffle(order)
        first_of = {market["ticker"]: market for market in drawn}
        categories = sorted({str(series[name].get("category")) for name in members[stratum]})
        strata[stratum] = {"kind": kinds[stratum], "category": categories[0] if len(categories) == 1 else None,
                           "series": members[stratum], "markets": len(kept), "volume": volume, "anchored_hours": len(hours),
                           "expected_hours": expected_hours(sizes, hits), "hits": count, "start": start, "step": step, "distinct_markets": len(order),
                           "drawn_anchored_hours": len({anchors[ticker] for ticker in order}),
                           "hit_tickers": [market["ticker"] for market in drawn]}
        for ticker in order:
            market = first_of[ticker]
            name = series_of(market["event_ticker"], series)
            volume_m = float(market["volume_fp"])
            chosen.append({"ticker": ticker, "event": market["event_ticker"], "series": name, "category": series[name].get("category"),
                           "stratum": stratum, "kind": kinds[stratum], "anchor_hour": anchors[ticker], "hits": times[ticker],
                           "stratum_hits": count, "stratum_volume": volume, "volume": volume_m, "volume_fp": str(market["volume_fp"]),
                           "weight": times[ticker] * volume / (count * volume_m), "open_time": market.get("open_time"),
                           "close_ts": _stamp(market["close_time"]), "close_time": market["close_time"], "result": market["result"],
                           "settlement": 1.0 if market["result"] == "yes" else 0.0,
                           "price_level_structure": market.get("price_level_structure")})
    _require(bool(chosen), "no market of the scan can be drawn")
    rank = {stratum: number for number, stratum in enumerate(sorted(
        strata, key=lambda name: (("series", "pooled", "context").index(strata[name]["kind"]), -strata[name]["volume"], name)))}
    chosen.sort(key=lambda market: rank[market["stratum"]])            # stable: keeps each stratum's shuffled order
    for number, market in enumerate(chosen):
        market["fetch_rank"] = number
    info = {name: {"category": series[name].get("category"), "frequency": series[name].get("frequency"),
                   "fee_type": series[name].get("fee_type"), "fee_multiplier": series[name].get("fee_multiplier"),
                   "stratum": stratum, "kind": kinds[stratum], "markets": len(by_series[name]),
                   "volume": fsum(float(market["volume_fp"]) for market in by_series[name]),
                   "anchored_hours": len({anchors[market["ticker"]] for market in by_series[name]})}
            for stratum in members for name in members[stratum]}
    bounds = chunk_bounds(meta["first_ts"], meta["last_ts"], meta["chunk_seconds"])
    rule = Path(__file__).with_name(RULE_FILE)
    sample = {"rule": {"file": RULE_FILE, "sha256": _digest([rule]) if rule.exists() else None},
              "universe": str(universe), "first_ts": meta["first_ts"], "last_ts": meta["last_ts"],
              "listing_sha256": _digest([Path(universe) / "chunks" / f"{low}-{high}.jsonl" for low, high in bounds]),
              "draw": {"min_hours": min_hours, "hits": hits, "context_hits": context_hits, "seed": seed, "only": list(only),
                       "skip_frequencies": list(skip_frequencies), "grids": list(grids)},
              "listed": len(markets), "kept": sum(len(group) for group in by_series.values()), "left_out": dict(sorted(reasons.items())),
              "strata": strata, "series": info, "markets": chosen}
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    _write(directory / "sample.json", json.dumps(sample, indent=1))
    kinds_count = Counter(item["kind"] for item in strata.values())
    return {key: value for key, value in sample.items() if key not in ("strata", "series", "markets")} | {
        "strata": dict(sorted(kinds_count.items())), "markets_drawn": len(chosen),
        "sample_sha256": _digest([directory / "sample.json"])}


# ---------------------------------------------------------------- fetch

def tape_path(directory: Path, ticker: str) -> Path:
    """Where a market's tape is saved; tickers hold only letters, digits, hyphens and dots."""
    _require(bool(ticker) and all(char.isalnum() or char in "-._" for char in ticker) and ticker not in (".", ".."),
             "a ticker holds a character a file name cannot")
    return Path(directory) / "tapes" / f"{ticker}.csv"


def _settled_failures(directory: Path, max_pages: int) -> dict[str, str]:
    """Drawn markets not to read again, and why: a tape over a page cap of at least ``max_pages``, or one that failed for a fixed reason in two runs.

    A run tries a market at most once, so two failed lines are two runs. A tape whose prints did not
    add up to the listed volume, one with a print ``report`` could not read, one whose copies of a
    print both endpoints hold disagree, or one the venue refused (a status below 500 other than 429)
    is tried twice, then left. Requests that kept failing (no answer
    after the reader's tries) are retried in every run, as the rule asks. A line cut off by a stopped
    run is skipped. Every volume mismatch logged by a run before the amendment of 2026-12-13 (its
    line has no ``historical_pages``; those runs read only ``/markets/trades``) does not count, short
    or beyond the listing: the amended fetch reads such a market again, from the archive too when the
    live prints fall short. ``_frozen_rule`` counts them, reading the log as that one endpoint would.
    """
    over, failures, mismatches = {}, Counter(), Counter()
    for entry in _log_entries(directory):
        ticker = entry.get("ticker")
        if entry.get("status") == "over the page cap" and entry.get("max_pages", 0) >= max_pages:
            over[ticker] = "over the page cap"
        elif entry.get("status") == "failed" and entry.get("reason") != RETRYABLE:
            mismatch = str(entry.get("reason", "")).startswith(SHORT)
            if mismatch and "historical_pages" not in entry:
                continue
            failures[ticker] += 1
            mismatches[ticker] += mismatch
    return over | {ticker: "volume did not match twice" if mismatches[ticker] == count else "failed twice"
                   for ticker, count in failures.items() if count >= 2 and ticker not in over}


def fetch(reader, directory: Path, max_pages: int = MAX_PAGES, audit_events: int = AUDIT_EVENTS, progress=None) -> dict:
    """Save every print of each drawn market, the series fee history, and a few drawn events.

    Markets are read in the order of ``sample.json``. A market's tape goes to
    ``tapes/<ticker>.csv``, oldest print first, only once its last page has been read and its
    prints, block trades included, add up exactly to the volume the scan listed; a saved tape
    is not read again. Prints are read from ``GET /markets/trades`` and, when those fall short
    of the listed volume, from ``GET /historical/trades``, the venue's archive of prints older
    than its cutoff (amendment of 2026-12-13). A print both endpoints hold (the same
    ``trade_id``) counts once, and its two copies must agree or the market fails: a print on
    time, side, size, price and ticker, and a block trade, which no tape keeps, on its size and
    on being a block trade. Each live copy is compared once. An archive copy that could not be
    saved (another ticker, a time without a zone) fails the market with its own reason, and a
    tape that reaches the page cap without adding up to the listed volume is over the cap,
    whatever its copies. A disagreement is a fixed failure. Each attempt's line records the
    archive's pages (``historical_pages``) and, once ``/markets/trades`` has been read to its
    end, the contracts its prints add up to, block trades included (``live_contracts``); a
    saved tape's line also records the prints, block trades included, that only the archive
    held (``historical_prints``) and the prints both endpoints held (``prints_in_both``). The
    saved line is written before the tape is renamed into place, so a run stopped in between
    leaves a line without a tape, and the next run reads the market again. Block trades,
    agreed off the book, neither come from resting orders nor fill them: they are left out of
    the tape and counted. A tape longer than
    ``max_pages`` pages of 1,000 prints, both endpoints' pages counted (unless its prints
    already add up to the listed volume), is recorded as over the cap and not read again
    unless ``max_pages`` grows. A market that fails in a run (prints short of or beyond the
    listed volume, a print ``report`` could not read, a request the venue refused, requests
    that kept failing) is not saved; the next run tries it again, and one that failed for a
    fixed reason in two runs is left (``_settled_failures``). The venue's history of series
    fee changes is appended to ``fee_changes.jsonl`` when a run starts and when it ends. Until
    ``audit_events`` events have been read, each drawn event not yet read, or whose read
    failed, is read to record whether it names a fee override (``events.json``). Every
    attempt is a line of ``fetch_log.jsonl``.
    """
    _require(max_pages >= 1 and audit_events >= 0, "max_pages must be positive and audit_events not negative")
    directory = Path(directory)
    sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
    for market in sample["markets"]:                # every drawn ticker must name a file before any request is made
        tape_path(directory, market["ticker"])
    (directory / "tapes").mkdir(exist_ok=True)
    events_path = directory / "events.json"
    events = json.loads(events_path.read_text(encoding="utf-8")) if events_path.exists() else {}
    started, requests, saved, failed = time.time(), 0, 0, 0
    settled = _settled_failures(directory, max_pages)
    log_path = directory / "fetch_log.jsonl"
    _mend(log_path)
    with open(log_path, "a", encoding="utf-8") as log:
        def note(entry: dict) -> None:
            log.write(json.dumps({**entry, "at": round(time.time(), 3)}) + "\n")
            log.flush()

        requests += _save_fee_history(reader, directory, note)
        for market in sample["markets"]:
            ticker, event = market["ticker"], market["event"]
            if (event not in events or "error" in events[event]) and sum("error" not in value for value in events.values()) < audit_events:
                requests += 1
                try:
                    payload = reader.get("/events/" + quote(event, safe=""), {})["event"]
                    _require(payload.get("event_ticker") == event, "the event read is not the one asked for")
                    events[event] = {"series_ticker": payload.get("series_ticker"), "fee_keys": sorted(key for key in payload if "fee" in key),
                                     "fee_type_override": payload.get("fee_type_override"),
                                     "fee_multiplier_override": payload.get("fee_multiplier_override")}
                except (FlowError, TripError, KeyError, TypeError, AttributeError) as exc:
                    events[event] = {"error": _reason(exc)}
                note({"event": event, "status": "failed" if "error" in events[event] else "read", **events[event]})
                _write(events_path, json.dumps(events, indent=1))
            path = tape_path(directory, ticker)
            if path.exists() or ticker in settled:
                continue
            rows, seen, pages, blocks, archive_pages, archive_prints = [], set(), 0, 0, 0, 0
            total, blocked, capped, live = Decimal(0), Decimal(0), False, {}
            live_rows, live_blocks, in_both, differing = {}, {}, 0, 0
            try:
                listed = Decimal(market["volume_fp"])
                close = int(market["close_ts"])
                for source in TRADE_SOURCES:
                    archive = source != TRADE_SOURCES[0]
                    if archive:
                        if total >= listed or pages >= max_pages:
                            capped = total < listed         # still short, with no page left under the cap
                            break
                        live_rows = {row[6]: row for row in rows}     # the live copies of prints the archive may hold too
                    cursor = None
                    while True:
                        requests += 1
                        payload = reader.get(source, {"ticker": ticker, "limit": 1000, "cursor": cursor})
                        page = payload.get("trades", [])
                        pages += 1
                        archive_pages += archive
                        for trade in page:
                            identifier = trade["trade_id"]
                            block = trade.get("is_block_trade") not in (False, None, "false")
                            if identifier in seen:      # repeated across pages, or held by both endpoints: counted once
                                if archive and identifier in live_blocks:       # each live copy is compared once, then dropped
                                    in_both += 1
                                    live_size = live_blocks.pop(identifier)
                                    differing += not block or Decimal(str(trade["count_fp"])) != live_size
                                elif archive and identifier in live_rows:
                                    in_both += 1
                                    live_row = live_rows.pop(identifier)
                                    differing += block or _print_key(round_trips._saved_print(close, ticker, trade)) != _print_key(live_row)
                                continue
                            seen.add(identifier)
                            archive_prints += archive
                            size = Decimal(str(trade["count_fp"]))
                            total += size
                            if block:
                                blocks += 1
                                blocked += size
                                if not archive:
                                    live_blocks[identifier] = size
                                continue
                            rows.append(round_trips._saved_print(close, ticker, trade))
                        cursor = payload.get("cursor")
                        if not cursor or not page:
                            break
                        if pages >= max_pages:
                            capped = True
                            break
                    if capped:
                        break
                    if not archive:
                        live = {"live_contracts": str(total)}     # /markets/trades read to its end: the rule's one endpoint's sum
                if capped and total != listed:
                    failed += 1
                    note({"ticker": ticker, "status": "over the page cap", "max_pages": max_pages, "pages": pages,
                          "historical_pages": archive_pages, **live, "volume_fp": market["volume_fp"]})
                    continue
                _require(not differing, f"{differing} {DIFFERING}")
                _require(total == listed, f"{SHORT} {total} contracts and the listing to {listed}")
            except (FlowError, TripError, KeyError, TypeError, AttributeError, ValueError, InvalidOperation) as exc:
                failed += 1
                note({"ticker": ticker, "status": "failed", "reason": _reason(exc), "pages": pages, "historical_pages": archive_pages, **live})
                continue
            oldest_first = reversed(rows)           # the venue lists newest first, the live endpoint's prints before the archive's
            if archive_prints:
                oldest_first = sorted(oldest_first, key=lambda row: datetime.fromisoformat(str(row[1]).replace("Z", "+00:00")))
            buffer: list[str] = []
            writer = csv.writer(_Lines(buffer))
            writer.writerow(TRADE_FIELDS)
            writer.writerows(oldest_first)
            note({"ticker": ticker, "status": "saved", "prints": len(rows), "block_trades_left_out": blocks,
                  "block_contracts_left_out": str(blocked), "pages": pages, "historical_pages": archive_pages, **live,
                  "historical_prints": archive_prints, "prints_in_both": in_both})
            _write(path, "".join(buffer))           # after its line: a stop in between leaves a line without a tape, read again
            saved += 1
            if progress:
                progress(f"{ticker}: {len(rows)} prints in {pages} pages" + (f", {archive_pages} of them archived" if archive_pages else ""))
        requests += _save_fee_history(reader, directory, note)
    have = sum(tape_path(directory, market["ticker"]).exists() for market in sample["markets"])
    left = _settled_failures(directory, max_pages)
    last_failure = {entry["ticker"]: entry.get("reason") for entry in _log_entries(directory) if entry.get("status") == "failed" and "ticker" in entry}
    meta = {"started": round(started), "finished": round(time.time()), "requests": requests, "saved_this_run": saved,
            "failed_this_run": failed, "markets": len(sample["markets"]), "tapes_saved": have,
            "markets_left": len([market for market in sample["markets"] if market["ticker"] in left
                                 and not tape_path(directory, market["ticker"]).exists()]),
            "markets_still_to_try": len([market for market in sample["markets"] if market["ticker"] not in left
                                         and not tape_path(directory, market["ticker"]).exists()]),
            "markets_whose_requests_kept_failing": len([market for market in sample["markets"] if market["ticker"] not in left
                                                        and not tape_path(directory, market["ticker"]).exists()
                                                        and last_failure.get(market["ticker"]) == RETRYABLE]),
            "tapes_with_archived_prints": len(_archived(directory) & {market["ticker"] for market in sample["markets"]
                                                                    if tape_path(directory, market["ticker"]).exists()}),
            "events_read": sum("error" not in value for value in events.values()),
            "event_errors": sum("error" in value for value in events.values())}
    _write(directory / "fetch_meta.json", json.dumps(meta, indent=1))
    return meta


def _last_saved(directory: Path) -> dict[str, dict]:
    """Each ticker's last saved line: the one whose tape is on disk, when there is one.

    The saved line is written before its tape, so a run stopped in between leaves a line without a
    tape, and the market's next save adds a second line.
    """
    return {entry["ticker"]: entry for entry in _log_entries(directory) if entry.get("status") == "saved" and "ticker" in entry}


def _archived(directory: Path) -> set[str]:
    """Tickers whose last saved line counts prints, block trades included, that only ``/historical/trades`` served.

    For each, ``/markets/trades`` alone fell short of the listed volume. A block trade is left out of
    the tape, so such a tape may hold no archived print at all.
    """
    return {ticker for ticker, entry in _last_saved(directory).items() if entry.get("historical_prints", 0) > 0}


def _live_total(entry: dict) -> Decimal | None:
    """The contracts ``/markets/trades`` alone added up to in an attempt that read it to its end, when the line says.

    An amended line records them as ``live_contracts``. A volume mismatch logged before the amendment
    of 2026-12-13, when only that endpoint was read, names them first in its reason.
    """
    if "live_contracts" in entry:
        return Decimal(str(entry["live_contracts"]))
    reason = str(entry.get("reason", ""))
    if "historical_pages" in entry or entry.get("status") != "failed" or not reason.startswith(SHORT + " "):
        return None
    parts = reason[len(SHORT) + 1:].split(" contracts and the listing to ")
    try:
        return Decimal(parts[0]) if len(parts) == 2 else None
    except InvalidOperation:
        return None


def _live_read(entry: dict, listed: Decimal) -> str | None:
    """How an attempt's read of ``/markets/trades`` to its end compared with the listed volume: exact, short or beyond.

    None when the line does not show that endpoint read to its end. A saved line without
    ``live_contracts`` added up from that endpoint alone unless it counts prints only the archive
    held. A line of the amended fetch without ``live_contracts`` (none of the sample's log; tests
    write them) that read the archive shows a short read of unknown size: the archive is read only then.
    """
    total = _live_total(entry)
    if total is not None:
        return "exact" if total == listed else ("short" if total < listed else "beyond")
    if entry.get("status") == "saved":
        return "short" if entry.get("historical_prints", 0) > 0 else "exact"
    return "short" if entry.get("historical_pages", 0) > 0 else None


def _frozen_rule(directory: Path, listed: dict[str, Decimal], max_pages: int = MAX_PAGES) -> dict[str, tuple[str, str | None]]:
    """Each attempted drawn market as the rule's one endpoint, ``/markets/trades``, would have left it (amendment of 2026-12-13).

    A market's lines are read in order, as the rule's own runs would have gone. An attempt that read
    that endpoint to its end saves the market when its prints added up to ``listed`` and is a volume
    mismatch when they did not, whatever the archive did after. Any other attempt keeps its own
    outcome: requests that kept failing, a fixed failure, or a tape over a page cap of at least
    ``max_pages`` while that endpoint was read. An attempt that read more than ``max_pages`` of that
    endpoint's pages (a run at a raised cap) is over the cap, as the rule's run would have been. A save
    ends the market's reading; two fixed failures, or the cap, leave it ("left", with the rule's reason). A market neither saved nor left whose last
    read of that endpoint to its end fell short is "short": the endpoint would fail it again, as it
    only loses old prints to the archive while the venue's cutoff moves forward (an assumption).
    Otherwise it is "open". Values: ``("saved", None)``, ``("left", reason)``, ``("short", ARCHIVED)``
    or ``("open", None)``.
    """
    lines: dict[str, list[dict]] = defaultdict(list)
    for entry in _log_entries(directory):
        if entry.get("ticker") in listed and entry.get("status") in ("saved", "failed", "over the page cap"):
            lines[entry["ticker"]].append(entry)
    out = {}
    for ticker, entries in lines.items():
        failures = mismatches = 0
        outcome, last = None, None
        for entry in entries:
            if entry.get("pages", 0) - entry.get("historical_pages", 0) > max_pages:
                outcome = ("left", "over the page cap")         # past the rule's cap on that endpoint alone
                break
            read = _live_read(entry, listed[ticker])
            last = read or last
            if read == "exact" and entry["status"] == "saved":
                outcome = ("saved", None)
                break
            if read in ("short", "beyond"):
                failures += 1
                mismatches += 1
            elif entry["status"] == "over the page cap":
                if entry.get("max_pages", 0) >= max_pages:
                    outcome = ("left", "over the page cap")
                    break
                continue
            elif entry["status"] == "failed" and entry.get("reason") != RETRYABLE:
                failures += 1
            else:
                continue
            if failures >= 2:
                outcome = ("left", "volume did not match twice" if mismatches == failures else "failed twice")
                break
        out[ticker] = outcome or (("short", ARCHIVED) if last == "short" else ("open", None))
    return out


def _market_statuses(directory: Path, markets: list[dict], live_only: bool, still_failing_lost: bool) -> dict[str, tuple[str, str | None]]:
    """Each drawn market's status in one of the four readings, from the log and the tapes on disk, replaying nothing.

    ``("tape", None)``: the reading replays its tape on disk, unless its maker fee is refused;
    ``("lost", reason)``; ``("not finished", None)``: ``fetch`` would try it again; ``("not attempted", None)``.
    The complete-tapes side (``live_only`` false): a tape on disk is replayed, unless the market is over
    the rule's page cap, both endpoints' pages counted (an over-cap line at the rule's cap, or a saved
    line past it from a run at a raised cap); a market without a tape is lost when it is over the cap or
    failed for a fixed reason in two runs (``_settled_failures``). Under
    ``live_only``: as ``_frozen_rule`` reads the log, replaying a market the rule's endpoint saved when
    its tape on disk came from that endpoint alone (its last saved line counts no archived print), and
    losing one it left or that is short. With ``still_failing_lost`` (once fetching has stopped), a market
    otherwise unfinished whose last attempt failed because its requests kept failing is lost.
    """
    directory = Path(directory)
    attempted = {entry["ticker"] for entry in _log_entries(directory) if "ticker" in entry}
    last = {entry["ticker"]: entry.get("reason") if entry.get("status") == "failed" else None
            for entry in _log_entries(directory) if "ticker" in entry}
    still = {ticker for ticker, reason in last.items() if reason == RETRYABLE} if still_failing_lost else set()
    saved = _last_saved(directory)
    if live_only:
        rule = _frozen_rule(directory, {market["ticker"]: Decimal(market["volume_fp"]) for market in markets})
    else:
        left = _settled_failures(directory, MAX_PAGES)
    out: dict[str, tuple[str, str | None]] = {}
    for market in markets:
        ticker = market["ticker"]
        taped = tape_path(directory, ticker).exists()
        if live_only:
            state, reason = rule.get(ticker, ("saved" if taped else "open", None))   # a tape without a line: saved before the amendment
            if state == "saved" and taped:
                out[ticker] = ("tape", None) if saved.get(ticker, {}).get("historical_prints", 0) == 0 else ("lost", ARCHIVED)
                continue
            if state in ("left", "short"):
                out[ticker] = ("lost", reason)
                continue
        elif taped:
            over = left.get(ticker) == "over the page cap" or saved.get(ticker, {}).get("pages", 0) > MAX_PAGES
            out[ticker] = ("lost", "over the page cap") if over else ("tape", None)
            continue
        elif ticker in left:
            out[ticker] = ("lost", left[ticker])
            continue
        if ticker in still:
            out[ticker] = ("lost", STILL_FAILING)
        else:
            out[ticker] = ("not finished", None) if ticker in attempted else ("not attempted", None)
    return out


def _print_key(row: tuple) -> tuple:
    """A saved row as values: ticker, taker side, time, size and price, however the venue spells its time and numbers."""
    return row[2], row[3], _stamp(str(row[1])), Decimal(str(row[4])), Decimal(str(row[5]))


def _save_fee_history(reader, directory: Path, note) -> int:
    """Append the venue's history of series fee changes to ``fee_changes.jsonl``; a failure is noted, not raised."""
    try:
        changes = reader.get("/series/fee_changes", {"show_historical": "true"})["series_fee_change_arr"]
        _require(isinstance(changes, list) and all(isinstance(change, dict) for change in changes), "the fee history is not a list of changes")
    except (FlowError, TripError, KeyError, TypeError, AttributeError) as exc:
        note({"fee_history": "failed", "reason": _reason(exc)})
        return 1
    _mend(Path(directory) / "fee_changes.jsonl")
    with open(Path(directory) / "fee_changes.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": round(time.time(), 3), "changes": changes}) + "\n")
    note({"fee_history": "saved", "changes": len(changes)})
    return 1


class _Lines:
    """A file-like sink for ``csv.writer`` that collects text."""

    def __init__(self, buffer: list[str]):
        self.buffer = buffer

    def write(self, text: str) -> None:
        self.buffer.append(text)


# ---------------------------------------------------------------- books

def _size(market: dict, name: str) -> float:
    try:
        value = float(market.get(name))
    except (TypeError, ValueError):
        return 0.0
    return value if isfinite(value) else 0.0


def _top(market: dict) -> tuple[float, float, float, float] | None:
    """A listed market's best YES bid, its size, best ask and its size, or None when unreadable."""
    try:
        values = tuple(float(market[name]) for name in ("yes_bid_dollars", "yes_bid_size_fp", "yes_ask_dollars", "yes_ask_size_fp"))
    except (KeyError, TypeError, ValueError):
        return None
    return values if all(isfinite(value) for value in values) else None


def books(reader, directory: Path, reads: int = BOOK_READS, gap: float = BOOK_GAP, per_series: int = BOOK_MARKETS,
          sleep=time.sleep, clock=time.time, progress=None) -> dict:
    """One session of book reads for every drawn series (the frozen rule): rows appended to ``depth.csv``.

    The session starts with one listing per drawn series of its markets closing within seven
    days (``status=open`` returned no markets when the rule was frozen) and chooses up to
    ``per_series`` whose best YES bid is at least 10 cents, best ask at most 90, bid below ask
    and both sizes above zero, by 24-hour volume, then volume, then ticker. It then reads all
    chosen markets ``reads`` times through ``GET /markets?tickers=`` in batches, each read
    starting at least ``gap`` seconds after the one before. A row (the fields of
    ``round_trips.read_depth`` and the session's start) is kept for every two-sided book; the
    size within a cent behind the best price is not listed and is written as ``nan``. The
    session, its choices, counts and failures are added to ``books_meta.json``.
    """
    _require(reads >= 1 and gap >= 0 and per_series >= 1, "reads and per_series must be positive and the gap not negative")
    directory = Path(directory)
    sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
    names = sorted({market["series"] for market in sample["markets"]})
    session, counts, failures, chosen, statuses = round(clock(), 3), Counter(), [], {}, {}
    for name in names:
        now = clock()
        try:
            listed = reader.get("/markets", {"series_ticker": name, "min_close_ts": int(now), "max_close_ts": int(now + BOOK_WINDOW),
                                             "limit": 1000})["markets"]
            _require(isinstance(listed, list), "the listing is not a list of markets")
        except (FlowError, TripError, KeyError, TypeError, AttributeError) as exc:
            failures.append({"series": name, "step": "listing", "reason": _reason(exc)})
            continue
        fit = []
        for market in listed:
            top = _top(market) if isinstance(market, dict) else None
            if top is None or not isinstance(market.get("ticker"), str):
                counts["listed markets unreadable"] += 1
            elif 0.1 - 1e-9 <= top[0] < top[2] <= 0.9 + 1e-9 and top[1] > 0 and top[3] > 0:
                fit.append(market)
        fit.sort(key=lambda market: (-_size(market, "volume_24h_fp"), -_size(market, "volume_fp"), market["ticker"]))
        chosen[name] = [market["ticker"] for market in fit[:per_series]]
        for market in fit[:per_series]:
            counts[f"chosen markets with status {market.get('status')}"] += 1
            statuses[market["ticker"]] = market.get("status")
        counts["series listed"] += 1
        counts["series with a book chosen"] += bool(chosen[name])
    asked = [(ticker, name) for name in sorted(chosen) for ticker in chosen[name]]
    series_of_ticker = dict(asked)
    path = directory / "depth.csv"
    fresh = not path.exists()
    _mend(path)                                     # a stopped session may have cut its last row
    rows = 0
    with open(path, "a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if fresh:
            writer.writerow(SESSION_FIELDS)
        for number in range(reads if asked else 0):
            started = clock()
            for low in range(0, len(asked), BOOK_BATCH):
                batch = [ticker for ticker, _ in asked[low:low + BOOK_BATCH]]
                try:
                    page = reader.get("/markets", {"tickers": ",".join(batch)})["markets"]
                    _require(isinstance(page, list), "the batch is not a list of markets")
                except (FlowError, TripError, KeyError, TypeError, AttributeError) as exc:
                    failures.append({"read": number, "step": "batch", "first": batch[0], "reason": _reason(exc)})
                    continue
                now = clock()
                for market in page:
                    ticker = market.get("ticker") if isinstance(market, dict) else None
                    if ticker not in batch:
                        counts["markets not asked for"] += 1
                        continue
                    top = _top(market)
                    left = _when(market.get("close_time")) - now
                    if top is None or not isfinite(left):
                        counts["read markets unreadable"] += 1
                    elif 0 < top[0] < top[2] < 1 and top[1] > 0 and top[3] > 0:
                        writer.writerow((round(now, 3), ticker, series_of_ticker[ticker], round(left, 3), top[0], top[1], top[2], top[3],
                                         "nan", "nan", session))
                        rows += 1
                    else:
                        counts["a side empty or crossed"] += 1
            handle.flush()
            if progress:
                progress(f"read {number}: {rows} rows so far")
            if number + 1 < reads:
                sleep(max(0.0, started + gap - clock()))
    record = {"session": session, "utc_day": datetime.fromtimestamp(session, timezone.utc).date().isoformat(),
              "finished": round(clock(), 3), "series_drawn": len(names), "reads": reads, "rows": rows, "counts": dict(counts),
              "failures": failures, "chosen": chosen, "statuses": statuses}
    meta_path = directory / "books_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {"sessions": []}
    meta["sessions"].append(record)
    _write(meta_path, json.dumps(meta, indent=1))
    return {key: value for key, value in record.items() if key not in ("chosen", "statuses")}


def _valid_sessions(sessions: Sequence[float]) -> list[float]:
    """The sessions that count: the first, then each later one on a later UTC day and at least ``SESSION_GAP`` seconds after the last counted."""
    kept: list[float] = []
    for session in sorted(sessions):
        day = datetime.fromtimestamp(session, timezone.utc).date()
        if not kept or (session - kept[-1] >= SESSION_GAP and day > datetime.fromtimestamp(kept[-1], timezone.utc).date()):
            kept.append(session)
    return kept


def places(directory: Path, queues: Sequence[float] = QUEUES) -> dict:
    """Each drawn series' place in the queue from all its book rows (the frozen rule); write ``places.json``.

    Every row of a session that ``books_meta.json`` records as finished with ``BOOK_READS``
    reads enters. The rows of any other session (a stopped one appended rows but left no
    record) are left out and counted, as is a row that cannot be read. Of the finished sessions, those that
    ``_valid_sessions`` keeps count. A series with at least ``LEAST_BOOK_ROWS`` rows between
    10 and 90 cents, from at least ``LEAST_BOOK_MARKETS`` distinct markets, with such rows in
    at least ``LEAST_SESSIONS`` counted sessions, is placed by ``place_in_queue`` over all its
    rows; any other is placed through (last).
    """
    directory = Path(directory)
    sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
    names = sorted({market["series"] for market in sample["markets"]})
    path = directory / "depth.csv"
    rows: dict[str, list[tuple]] = defaultdict(list)
    sessions_of: dict[str, set] = defaultdict(set)
    meta_path = directory / "books_meta.json"
    recorded = json.loads(meta_path.read_text(encoding="utf-8"))["sessions"] if meta_path.exists() else []
    finished = {float(item["session"]) for item in recorded if item.get("reads") == BOOK_READS}
    valid = set(_valid_sessions(finished))
    all_sessions, unreadable, unfinished = set(), 0, 0
    if path.exists():
        with open(path, newline="", encoding="utf-8") as handle:
            raw = list(csv.DictReader(handle))
        for row in raw:
            try:
                session = float(row["session"])
                item = (float(row["observed_ts"]), row["ticker"], row["series"], float(row["seconds_left"]),
                        *(float(row[name]) for name in DEPTH_FIELDS[4:]))
            except (TypeError, ValueError, KeyError):
                unreadable += 1
                continue
            all_sessions.add(session)
            if session not in finished:
                unfinished += 1
                continue
            rows[row["series"]].append(item)
            if session in valid and item[4] >= 0.1 - 1e-9 and item[6] <= 0.9 + 1e-9:
                sessions_of[row["series"]].add(session)
    placed = {}
    for name in names:
        middle = [row for row in rows[name] if row[4] >= 0.1 - 1e-9 and row[6] <= 0.9 + 1e-9]
        markets = len({row[1] for row in middle})
        enough = len(middle) >= LEAST_BOOK_ROWS and markets >= LEAST_BOOK_MARKETS and len(sessions_of[name]) >= LEAST_SESSIONS
        rule, detail = place_in_queue(rows[name], queues) if enough else (THROUGH, {"books": len(middle)})
        placed[name] = {"place": rule, "back": one_step_back(rule, queues), "enough_books": enough, "middle_rows": len(middle),
                        "markets": markets, "sessions": len(sessions_of[name]), "detail": detail}
    result = {"sample_sha256": _digest([directory / "sample.json"]), "sessions_read": sorted(all_sessions),
              "sessions_finished": sorted(finished), "sessions_counted": sorted(valid), "rows_unreadable": unreadable,
              "rows_of_unfinished_sessions": unfinished, "queues": list(queues),
              "series": placed, "places": dict(sorted(Counter(item["place"] for item in placed.values()).items()))}
    _write(directory / "places.json", json.dumps(result, indent=1))
    return {key: value for key, value in result.items() if key != "series"} | {"series_drawn": len(names),
            "series_with_enough_books": sum(item["enough_books"] for item in placed.values()),
            "places_sha256": _digest([directory / "places.json"])}


def one_step_back(rule: str, queues: Sequence[float] = QUEUES) -> str:
    """The place one step further back: touch, then each queue from the smallest, then through."""
    steps = [TOUCH] + [queue_rule(ahead) for ahead in sorted(queues)] + [THROUGH]
    _require(rule in steps, f"unknown place {rule!r}")
    return steps[min(steps.index(rule) + 1, len(steps) - 1)]


def place_in_queue(rows: Sequence[tuple], queues: Sequence[float] = QUEUES) -> tuple[str, dict]:
    """Where a new one-cent exit would stand in a series, from its books between 10 and 90 cents (section 6's rule).

    Books mostly wider than one cent: a one-cent exit after a fill at the bid or offer lies
    inside the spread and starts a new queue, first. Otherwise it joins the size resting at
    the other best price: the largest of ``queues`` that does not exceed the median size at
    the best prices of the one-cent books, or first in its queue when none does. With no book
    between 10 and 90 cents, last (only trades through its price fill it).
    """
    middle = [row for row in rows if row[4] >= 0.1 - 1e-9 and row[6] <= 0.9 + 1e-9]
    if not middle:
        return THROUGH, {"books": 0}
    wide = [row for row in middle if row[6] - row[4] > 0.01 + 1e-9]
    detail = {"books": len(middle), "wider_than_one_cent": len(wide)}
    if 2 * len(wide) > len(middle):
        return TOUCH, detail
    sizes = [size for row in middle if row[6] - row[4] <= 0.01 + 1e-9 for size in (row[5], row[7])]
    detail["median_at_best_one_cent_books"] = median(sizes)
    fitting = [ahead for ahead in sorted(queues) if ahead <= detail["median_at_best_one_cent_books"]]
    return (queue_rule(fitting[-1]) if fitting else TOUCH), detail


# ---------------------------------------------------------------- report

def fee_changes(directory: Path) -> list[dict]:
    """Every series fee change in the histories ``fetch`` saved, each once; a line cut off by a stopped run is skipped."""
    return _fee_history(directory)[0]


def _fee_history(directory: Path) -> tuple[list[dict], int]:
    """The fee changes of every whole saved history, each once, and how many histories were whole."""
    path = Path(directory) / "fee_changes.jsonl"
    changes: dict[str, dict] = {}
    whole = 0
    if path.exists():
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    saved = json.loads(line)["changes"]
                except (ValueError, KeyError, TypeError):
                    continue
                whole += 1
                for change in saved:
                    changes[str(change.get("id") or json.dumps(change, sort_keys=True))] = change
    return list(changes.values()), whole


def maker_rate(market: dict, series: dict[str, dict], changes: Sequence[dict], events: dict[str, dict],
               listed_at: float | None = None) -> tuple[float, str]:
    """The maker fee rate of a drawn market (rate of its fee type times the multiplier) and where it came from.

    An event read that names both a fee type and a multiplier sets them. Otherwise the series'
    recorded fee changes count up to ``listed_at``, when the series listing was read (a change
    scheduled later touched neither the market nor the listing), and a change that sets the
    fee already in force is no change. The type and multiplier are those of the last change at
    or before the market opened, which must agree with the listing when no change came at or
    after the close; with no change before the market opened, the listing's. Empty event values
    are absent. A market is refused when its event names only one of a fee type and a
    multiplier, when its series' fee changed while it was open (strictly after the open and
    before the close), when a change came at or after its close but none before its open (its
    fee before that change is not known), or when a change of its series has no readable time.
    """
    event = {key: value for key, value in (events.get(market["event"]) or {}).items() if value not in ("", None)}
    if "error" in event:
        event = {}
    if event.get("series_ticker") is not None and event["series_ticker"] != market["series"]:
        raise TripError("the market's event names another series")
    info = series[market["series"]]
    if event.get("fee_type_override") is not None or event.get("fee_multiplier_override") is not None:
        _require(event.get("fee_type_override") is not None and event.get("fee_multiplier_override") is not None,
                 "the event names only one of a fee type and a multiplier")
        kind, multiplier, source = event["fee_type_override"], event["fee_multiplier_override"], "event"
    else:
        opened, closed = _stamp(market["open_time"]), float(market["close_ts"])
        recorded = []
        for change in changes:
            if change.get("series_ticker") == market["series"]:
                moment = _when(change.get("scheduled_ts"))
                _require(moment != float("-inf"), "a fee change of the series has no readable time")
                if listed_at is None or moment <= listed_at:
                    recorded.append((moment, change))
        recorded.sort(key=lambda pair: pair[0])
        own, previous = [], None
        for moment, change in recorded:
            fee = (change.get("fee_type"), _number(change.get("fee_multiplier")))
            if fee != previous:
                own.append((moment, change))
            previous = fee
        _require(not any(opened < moment < closed for moment, _ in own), "the series' fee changed while the market was open")
        before = [change for moment, change in own if moment <= opened]
        if before:
            kind, multiplier, source = before[-1].get("fee_type"), before[-1].get("fee_multiplier"), "fee history"
            if not any(moment >= closed for moment, _ in own):
                _require(kind == info.get("fee_type") and _number(multiplier) == _number(info.get("fee_multiplier")),
                         "the series' fee history and its listing disagree")
        else:
            _require(not own, "the series' fee before its first recorded change is not known")
            kind, multiplier, source = info.get("fee_type"), info.get("fee_multiplier"), "series"
    _require(kind in MAKER_RATES, f"fee type {kind!r} has no known maker rate")
    value = _number(multiplier)
    _require(isfinite(value) and value >= 0, "a fee multiplier must be a number that is not negative")
    return MAKER_RATES[kind] * value, source


def _when(text) -> float:
    """Epoch seconds of a venue time, or minus infinity when it cannot be read."""
    try:
        return _stamp(text)
    except TripError:
        return float("-inf")


def _number(value) -> float:
    try:
        return float(str(value))
    except ValueError as exc:
        raise TripError("unreadable fee multiplier") from exc


def _market_sums(job: tuple) -> dict:
    """Replay one saved market (run in a worker): cells folded over maker side and time left, under each fee rounding, and its account."""
    path, series, close, settlement, fee_rate, quanta, thresholds, lot, delay, queues, marks = job
    tape = sorted(read_prints(Path(path)), key=lambda item: item.seconds)
    if not tape:
        return {"prints": 0, "cells": {quantum: {} for quantum in quanta}, "account": None, "after_close": 0}
    window = Window(series, close, settlement)
    cells = {}
    for quantum in quanta:
        raw = replay(tape, window, thresholds, lot=lot, delay=delay, queues=queues, marks=marks, fee_rate=fee_rate, fee_quantum=quantum)
        folded: dict[tuple, list[float]] = {}
        for (threshold, rule, _side, band, _left), cell in raw.items():
            total = folded.setdefault((threshold, rule, band), [0.0] * len(cell))
            for index, value in enumerate(cell):
                total[index] += value
        cells[quantum] = folded
    account = maker_account(tape, settlement, fee_rate=fee_rate, fee_quantum=quanta[0])
    return {"prints": len(tape), "cells": cells, "after_close": sum(item.seconds > close for item in tape),
            "account": [account[name] for name in ACCOUNT]}


_dot = getattr(math, "sumprod", None) or (lambda left, right: fsum(map(mul, left, right)))


def _quantile(ordered: Sequence[float], level: float) -> float:
    return ordered[round(level * (len(ordered) - 1))]


class _Joint:
    """Draws of whole clusters with replacement, one set shared by every row of a reading (the frozen rule).

    Each draw takes as many clusters as there are, with replacement, and is kept as how often
    each cluster was drawn; a row's draw is the ratio of its sums over its own clusters.
    """

    def __init__(self, clusters: Iterable, resamples: int, seed: str):
        _require(resamples >= 0, "resamples must not be negative")
        self.order = sorted(set(clusters))
        self.where = {cluster: index for index, cluster in enumerate(self.order)}
        rng = random.Random(seed)
        size = len(self.order)
        self.counts = []
        for _ in range(resamples if size else 0):
            times = [0] * size
            for index in rng.choices(range(size), k=size):
                times[index] += 1
            self.counts.append(times)

    def ratios(self, sums: dict) -> list[float | None]:
        """Per draw, 100 times the drawn tops over the drawn bottoms of ``sums`` ({cluster: (top, bottom)}), None with no bottom."""
        keys = sorted(sums)
        where = [self.where[key] for key in keys]
        tops, bottoms = [sums[key][0] for key in keys], [sums[key][1] for key in keys]
        out: list[float | None] = []
        for times in self.counts:
            chosen = [times[index] for index in where]
            bottom = _dot(chosen, bottoms)
            out.append(100 * _dot(chosen, tops) / bottom if bottom > 0 else None)
        return out


def _interval(sums: dict, joint: _Joint) -> tuple[dict, list | None]:
    """Value, 1.25% and 98.75% quantiles and one-sided p-value of a ratio of sums over clusters, and its draws."""
    top, bottom = fsum(value[0] for value in sums.values()), fsum(value[1] for value in sums.values())
    result = {"value": 100 * top / bottom if bottom > 0 else None, "low": None, "high": None, "p": None, "draws_without_entries": None}
    if not bottom > 0 or not joint.counts:
        return result, None
    draws = joint.ratios(sums)
    valid = sorted(value for value in draws if value is not None)
    result["draws_without_entries"] = len(draws) - len(valid)
    if valid:
        result.update(low=_quantile(valid, LOW_Q), high=_quantile(valid, HIGH_Q), p=(1 + sum(value <= 0 for value in valid)) / (len(valid) + 1))
    return result, draws


def _gate(sums: dict, lost_share: float, complete: bool) -> tuple[bool, dict]:
    """Whether a stratum's confirmatory sums can be read (the frozen gate), and the figures it looked at."""
    bottoms = [value[1] for value in sums.values() if value[1] > 0]
    total = fsum(bottoms)
    checks = {"hours_with_entries": len(bottoms), "kish_hours": total * total / fsum(value * value for value in bottoms) if bottoms else 0.0,
              "largest_hour_share": max(bottoms) / total if bottoms else None, "losing_hours": sum(value[0] < 0 for value in sums.values()),
              "lost_share": lost_share, "fetch_complete": complete}
    passed = (complete and checks["hours_with_entries"] >= LEAST_READ_HOURS and checks["kish_hours"] >= LEAST_KISH
              and checks["largest_hour_share"] <= MOST_HOUR_SHARE + 1e-12 and checks["losing_hours"] >= LEAST_LOSING_HOURS
              and lost_share <= MOST_LOST + 1e-12)
    return passed, checks


def _robust(sums: dict, joint: _Joint) -> dict:
    """The lower quantile without the best cluster (largest top) and with the worst (smallest top) counted twice."""
    best = max(sums, key=lambda key: (sums[key][0], -key))
    worst = min(sums, key=lambda key: (sums[key][0], key))
    without = {key: value for key, value in sums.items() if key != best}
    twice = {key: ((2 * value[0], 2 * value[1]) if key == worst else value) for key, value in sums.items()}
    return {"best_hour": best, "worst_hour": worst, "low_without_best": _interval(without, joint)[0]["low"],
            "low_with_worst_twice": _interval(twice, joint)[0]["low"]}


def benjamini_hochberg(pvalues: dict[str, float], q: float = BH_Q) -> set[str]:
    """The names Benjamini-Hochberg rejects at ``q``: every name up to the largest rank k whose p-value is at most k * q / n."""
    ranked = sorted(pvalues.items(), key=lambda item: (item[1], item[0]))
    cutoff = 0
    for rank, (_, value) in enumerate(ranked, start=1):
        if value <= rank * q / len(ranked):
            cutoff = rank
    return {name for name, _ in ranked[:cutoff]}


def holm(pvalues: dict[str, float], alpha: float) -> set[str]:
    """The names Holm's step-down rejects at familywise ``alpha``."""
    ranked = sorted(pvalues.items(), key=lambda item: (item[1], item[0]))
    rejected = set()
    for rank, (name, value) in enumerate(ranked):
        if value > alpha / (len(ranked) - rank):
            break
        rejected.add(name)
    return rejected


def _count_null(read: dict[str, tuple[float, list, float]]) -> dict:
    """The count of read strata with a lower quantile above zero, against its null from the same draws.

    On each draw, a stratum counts when its draw less its value (centred) lies above minus the
    lower quantile of its centred draws: what the lower quantile would have shown above zero
    had the stratum's value been zero. Strata share the draws, so the null keeps their dependence.
    """
    observed = sum(low > 0 for _, _, low in read.values())
    if not read:
        return {"observed": 0, "strata": 0}
    edges, centred = {}, {}
    for name, (value, draws, _) in read.items():
        centred[name] = [None if draw is None else draw - value for draw in draws]
        edges[name] = -_quantile(sorted(item for item in centred[name] if item is not None), LOW_Q)
    count = len(next(iter(centred.values())))
    null = sorted(sum(1 for name in read if centred[name][index] is not None and centred[name][index] > edges[name]) for index in range(count))
    return {"observed": observed, "strata": len(read), "null_mean": fsum(null) / len(null), "null_95th": _quantile(null, 0.95),
            "share_of_null_at_or_above_observed": sum(value >= observed for value in null) / len(null)}


def read_strata(sums: dict[str, dict[int, tuple[float, float]]], kinds: dict[str, str], lost: dict[str, float], complete: dict[str, bool],
                joint: _Joint) -> dict:
    """The frozen reading of every stratum's confirmatory sums ({stratum: {anchored hour: (weighted result, weighted contracts)}}).

    Gives each stratum its gate and point value, and each read stratum its interval (an unread
    one, context included, gets its point value only), the robustness bounds and
    Benjamini-Hochberg over the read strata, the leads and clear losses, and the count of gains
    against its null.
    """
    readings, read = {}, {}
    for name in sorted(sums):
        interval, draws = _interval(sums[name], joint)
        passed, checks = _gate(sums[name], lost.get(name, 0.0), complete.get(name, False))
        passed = passed and kinds[name] != "context" and interval["low"] is not None
        line = {"kind": kinds[name], "read": passed, "gate": checks, **interval}
        if not passed:                              # context and unread strata: point values only, not readable (the rule)
            line.update(low=None, high=None, p=None, draws_without_entries=None)
        if passed:
            line.update(_robust(sums[name], joint))
            read[name] = (interval["value"], draws, interval["low"])
        readings[name] = line
    rejected = benjamini_hochberg({name: readings[name]["p"] for name in read})
    for name, line in readings.items():
        line["bh_rejected"] = name in rejected
        line["lead"] = bool(line["read"] and line["low"] > 0 and line["low_without_best"] is not None and line["low_without_best"] > 0
                            and line["low_with_worst_twice"] is not None and line["low_with_worst_twice"] > 0 and name in rejected)
        line["clear_loss"] = bool(line["read"] and line["high"] < 0)
    return {"strata": readings, "count": _count_null(read), "read": len(read), "leads": sorted(name for name, line in readings.items() if line["lead"]),
            "clear_losses": sorted(name for name, line in readings.items() if line["clear_loss"])}


def _as_exploratory(reading: dict) -> dict:
    """A sensitivity read like the confirmatory cell: its would-be leads and losses are never leads or losses (exploratory)."""
    out = {key: value for key, value in reading.items() if key not in ("leads", "clear_losses")}
    out.update(exploratory=True, would_pass_lead_tests=reading["leads"], would_be_clear_losses=reading["clear_losses"])
    for line in out["strata"].values():
        line["would_lead"], line["would_be_clear_loss"] = line.pop("lead"), line.pop("clear_loss")
    return out


def _reblocked(confirmatory: dict, sums: dict[str, dict[int, tuple[float, float]]], joint: _Joint) -> dict:
    """The strata the confirmatory cell's reading read, with intervals over wider clusters (a sensitivity): no gate is applied again."""
    names = sorted(name for name, line in confirmatory["strata"].items() if line["read"])
    strata = {name: _interval(sums[name], joint)[0] for name in names}
    rejected = benjamini_hochberg({name: strata[name]["p"] for name in names if strata[name]["p"] is not None})
    for name, line in strata.items():
        line["low_above_zero"] = line["low"] is not None and line["low"] > 0
        line["bh_rejected"] = name in rejected
    return {"exploratory": True, "strata_read_in_the_confirmatory_reading": len(names), "strata": strata,
            "low_above_zero_and_bh_rejected": [name for name in names if strata[name]["low_above_zero"] and strata[name]["bh_rejected"]]}


def _equal_weight(sums: dict[str, dict[int, tuple[float, float]]], joint: _Joint) -> dict | None:
    """The plain mean of the strata's ratios, each read stratum counted once, and the quantiles of its per-draw means."""
    if not sums:
        return None
    names = sorted(sums)
    values = [100 * fsum(top for top, _ in sums[name].values()) / fsum(bottom for _, bottom in sums[name].values()) for name in names]
    means = sorted(fsum(draw) / len(draw) for draw in zip(*(joint.ratios(sums[name]) for name in names)) if None not in draw)
    return {"value": fsum(values) / len(values), "strata": len(names), "low": _quantile(means, LOW_Q) if means else None,
            "high": _quantile(means, HIGH_Q) if means else None}


def _log_entries(directory: Path) -> list[dict]:
    """The lines of ``fetch_log.jsonl``; a line cut off by a stopped run is skipped."""
    entries = []
    log = Path(directory) / "fetch_log.jsonl"
    if log.exists():
        with open(log, encoding="utf-8") as handle:
            for line in handle:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    continue
    return entries


def _universe_of(sample: dict) -> Path:
    """The universe a sample was drawn from: its path as written, or, when relative and not found here, under the repository root."""
    universe = Path(sample["universe"])
    if not universe.is_absolute() and not universe.exists():
        universe = REPOSITORY / universe
    return universe


def _listed_at(universe: Path) -> float | None:
    """When the series listing was read: the ``read_at`` that ``scan`` saved with it, else the start of the scan's first logged run.

    ``series.json`` is read by the first run that finds none, and a run stopped before its log
    line leaves no start. A listing saved before ``read_at`` was recorded has none: experiment
    6's listing was read by a probe at 18:52:35 UTC and copied in before any scan run, and the
    first logged run started at 19:35:09 UTC.
    """
    listing = Path(universe) / "series.json"
    if listing.exists():
        try:
            read_at = json.loads(listing.read_text(encoding="utf-8")).get("read_at")
        except (ValueError, AttributeError):
            read_at = None
        if isinstance(read_at, (int, float)) and not isinstance(read_at, bool) and math.isfinite(read_at):
            return float(read_at)
    log = Path(universe) / "scan_log.jsonl"
    if not log.exists():
        return None
    starts = []
    with open(log, encoding="utf-8") as handle:
        for line in handle:
            try:
                starts.append(float(json.loads(line)["started"]))
            except (ValueError, KeyError, TypeError):
                continue
    return min(starts) if starts else None


def _kish(values: Iterable[float]) -> float:
    values = [value for value in values if value > 0]
    return fsum(values) ** 2 / fsum(value * value for value in values) if values else 0.0


def _fee_inputs(directory: Path, sample: dict) -> tuple:
    """What ``maker_rate`` reads: the listed series, the venue's fee changes, how many histories were saved, the audited events, and when the series were listed."""
    universe = _universe_of(sample)
    listed = json.loads((universe / "series.json").read_text(encoding="utf-8"))["series"]
    series = {item["ticker"]: item for item in listed if isinstance(item, dict) and isinstance(item.get("ticker"), str)}
    events_path = directory / "events.json"
    events = json.loads(events_path.read_text(encoding="utf-8")) if events_path.exists() else {}
    changes, histories = _fee_history(directory)
    _require(histories > 0, "the fee history was never saved: run fetch")
    return series, changes, histories, events, _listed_at(universe)


def report(directory: Path, resamples: int = READ_DRAWS, seed: int = SEED, workers: int = 1, thresholds: Sequence[float] = THRESHOLDS,
           lot: float = LOT, delay: float = DELAY, queues: Sequence[float] = QUEUES, marks: str = MARK_LAST, still_failing_lost: bool = False,
           live_only: bool = False, progress=None) -> dict:
    """Replay every saved market at its maker fee and read the sample by the frozen rule (ADR-036).

    The places must have been frozen (``places.json``). Each market's weight is recomputed
    from its stratum's draws whose markets were replayed: ``n * V / (m * v)``. A drawn market
    whose tape is over the rule's page cap, that failed for a fixed reason in two runs, or whose
    maker fee is refused, is lost; one that ``fetch`` would still try leaves its stratum
    incomplete (``_market_statuses``). Once fetching has stopped, ``still_failing_lost`` counts a
    market whose last attempt failed because its requests kept failing as lost, as the rule's
    "could not be saved" does. ``live_only`` reads the sample as the rule's one endpoint,
    ``GET /markets/trades``, would have (amendment of 2026-12-13): each market's attempts are read
    in order as the rule's runs (``_frozen_rule``), a market the rule would have left is lost, and
    so is one whose last read of that endpoint to its end fell short, whatever the archive gave.
    ``settings.reading`` names which of the four readings a report is: complete tapes is
    ``still_failing_lost`` alone and the frozen rule's is both options; they decide together. The
    other two are context (ADR-036's amendment of 2026-12-13). A report is a deciding reading only
    when it is one of those two, ``settings.the_frozen_settings`` holds, and fetching had stopped:
    no market is left unfinished or unattempted. The confirmatory cell of each market is the
    one-cent exit at its series' frozen place, entries between 10 and 90 cents, result at settlement, fees
    rounded up to $0.0001 a fill; ``read_strata`` reads the strata on joint draws of anchored
    hours. Sensitivities (exploratory): the place one step back, fees rounded to the cent,
    and clusters of 6 hours and of UTC days (description only when there are fewer clusters
    than the gate's 20 hours). Pooled rows add every stratum (context too)
    and are calibrated to volume; category and fee rows are description only. Unread strata
    and categories get point values marked not readable.
    """
    directory = Path(directory)
    _require(workers >= 1, "workers must be positive")
    _require(CONFIRM_THRESHOLD in thresholds, "the confirmatory threshold must be replayed")
    sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
    places_path = directory / "places.json"
    _require(places_path.exists(), "the places are not frozen: run places after the book sessions")
    frozen = json.loads(places_path.read_text(encoding="utf-8"))
    placed = frozen["series"]
    sample_sha256 = _digest([directory / "sample.json"])
    own_places = frozen.get("sample_sha256", sample_sha256) == sample_sha256       # another sample's places: the confirmation week
    replayed_rules = {TOUCH, THROUGH} | {queue_rule(ahead) for ahead in queues}
    _require(all(item[key] in replayed_rules for item in placed.values() for key in ("place", "back")),
             "a frozen place is not among the replayed queues")
    series, changes, histories, events, listed_at = _fee_inputs(directory, sample)
    archived = _archived(directory)
    statuses = _market_statuses(directory, sample["markets"], live_only, still_failing_lost)
    jobs, used, lost_markets, lost_list, status, defaulted = [], [], Counter(), [], {}, Counter()
    quanta = (FEE_QUANTUM, STRESS_QUANTUM)
    for market in sample["markets"]:
        ticker, path = market["ticker"], tape_path(directory, market["ticker"])
        state, reason = statuses[ticker]
        if state == "tape":
            try:
                rate, source = maker_rate(market, series, changes, events, listed_at)
            except TripError as exc:
                state, reason = "lost", str(exc)
        if state != "tape":
            status[ticker] = state
            if state == "lost":
                lost_markets[reason] += 1
                lost_list.append({"ticker": ticker, "stratum": market["stratum"], "reason": reason})
            continue
        if market["series"] not in placed:
            _require(not own_places, f"series {market['series']} has no frozen place")
            defaulted[market["series"]] += 1
        status[ticker] = "replayed"
        used.append({**market, "fee_rate": rate, "fee_source": source})
        jobs.append((str(path), market["series"], market["close_ts"], market["settlement"], rate, quanta, tuple(thresholds), lot, delay,
                     tuple(queues), marks))
    _require(bool(jobs), "no saved market to replay")
    if workers == 1:
        results = [_market_sums(job) for job in jobs]
    else:
        order = sorted(range(len(jobs)), key=lambda index: -used[index]["volume"])   # long tapes first
        with ProcessPoolExecutor(max_workers=workers) as pool:
            done = dict(zip(order, pool.map(_market_sums, [jobs[index] for index in order])))
        results = [done[index] for index in range(len(jobs))]
    strata = sample["strata"]
    hits_replayed: Counter = Counter()
    for market in used:
        hits_replayed[market["stratum"]] += market["hits"]
    lost_hits, open_hits = Counter(), Counter()
    for market in sample["markets"]:
        if status[market["ticker"]] == "lost":
            lost_hits[market["stratum"]] += market["hits"]
        elif status[market["ticker"]] in ("not attempted", "not finished"):
            open_hits[market["stratum"]] += market["hits"]
    lost = {name: lost_hits[name] / info["hits"] for name, info in strata.items()}
    complete = {name: open_hits[name] == 0 for name in strata}
    confirm: dict[str, dict] = {name: defaultdict(lambda: [0.0, 0.0]) for name in strata}
    back, cents = ({name: defaultdict(lambda: [0.0, 0.0]) for name in strata} for _ in range(2))
    rows: dict[tuple, dict[int, list[float]]] = defaultdict(dict)
    accounts: dict[str, dict[int, list[float]]] = defaultdict(dict)
    market_entries, prints, after_close = [], 0, 0
    for market, result in zip(used, results):
        prints += result["prints"]
        after_close += result["after_close"]
        name, hour = market["stratum"], market["anchor_hour"]
        weight = market["weight_used"] = market["hits"] * strata[name]["volume"] / (hits_replayed[name] * market["volume"])
        place = placed.get(market["series"]) or {"place": THROUGH, "back": THROUGH}        # a series the period did not draw
        for sink, quantum, rule in ((confirm, FEE_QUANTUM, place["place"]), (back, FEE_QUANTUM, place["back"]), (cents, STRESS_QUANTUM, place["place"])):
            cell = result["cells"][quantum].get((CONFIRM_THRESHOLD, rule, MIDDLE))
            if cell:
                sink[name][hour][0] += weight * cell[RESULT_CLOSE]
                sink[name][hour][1] += weight * cell[CONTRACTS]
        cell = result["cells"][FEE_QUANTUM].get((CONFIRM_THRESHOLD, place["place"], MIDDLE))
        market_entries.append((name, weight * cell[CONTRACTS] if cell else 0.0))
        for key, cell in result["cells"][FEE_QUANTUM].items():
            for group in (("stratum", name), ("all",), ("category", market["category"] or "none"),
                          ("fee", "maker fee" if market["fee_rate"] > 0 else "no maker fee")):
                total = rows[(group, key)].setdefault(hour, [0.0] * len(cell))
                for index, value in enumerate(cell):
                    total[index] += weight * value
        if result["account"] is not None:
            total = accounts[name].setdefault(hour, [0.0] * len(ACCOUNT))
            for index, value in enumerate(result["account"]):
                total[index] += weight * value
    kinds = {name: info["kind"] for name, info in strata.items()}
    as_sums = lambda table: {name: {hour: tuple(value) for hour, value in table[name].items()} for name in table}  # noqa: E731
    hours = {market["anchor_hour"] for market in used}
    joint = _Joint(hours, resamples, f"{seed}:joint")
    confirmatory = read_strata(as_sums(confirm), kinds, lost, complete, joint)
    sensitivities = {"one_step_back": _as_exploratory(read_strata(as_sums(back), kinds, lost, complete, joint)),
                     "cent_fees": _as_exploratory(read_strata(as_sums(cents), kinds, lost, complete, joint))}
    for label, size in BLOCKS.items():
        blocked = {name: defaultdict(lambda: [0.0, 0.0]) for name in strata}
        for name, table in confirm.items():
            for hour, (top, bottom) in table.items():
                blocked[name][hour // size][0] += top
                blocked[name][hour // size][1] += bottom
        clusters = {hour // size for hour in hours}
        sensitivities[label] = _reblocked(confirmatory, as_sums(blocked), _Joint(clusters, resamples, f"{seed}:{label}"))
        # Fewer clusters than the gate's least hours are too few for a percentile bootstrap: description only.
        sensitivities[label].update(clusters=len(clusters), descriptive_only=len(clusters) < LEAST_READ_HOURS)
    all_sums: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for table in confirm.values():
        for hour, (top, bottom) in table.items():
            all_sums[hour][0] += top
            all_sums[hour][1] += bottom
    pooled, pooled_draws = _interval({hour: tuple(value) for hour, value in all_sums.items()}, joint)
    by_stratum = Counter()
    for name, value in market_entries:
        by_stratum[name] += value
    total_entries = fsum(by_stratum.values())
    confirm_sums = as_sums(confirm)
    equal = _equal_weight({name: confirm_sums[name] for name, line in confirmatory["strata"].items() if line["read"]}, joint)
    pooled_row = {"name": "all non-15-minute series", **pooled,
                  "kish_markets": _kish(value for _, value in market_entries), "kish_hours": _kish(value[1] for value in all_sums.values()),
                  "largest_stratum": max(by_stratum, key=by_stratum.get) if total_entries else None,
                  "largest_stratum_share": max(by_stratum.values()) / total_entries if total_entries else None,
                  "equal_weight_over_read_strata": equal}
    order = {rule: number for number, rule in enumerate([HOLD, THROUGH] + [queue_rule(ahead) for ahead in sorted(queues, reverse=True)] + [TOUCH])}
    explore = []
    for (group, key) in sorted(rows, key=lambda item: (len(item[0]), item[0], item[1][0] or 0.0, order[item[1][1]], item[1][2])):
        threshold, rule, band = key
        per_hour = rows[(group, key)]
        weighted = fsum(row[CONTRACTS] for row in per_hour.values())
        if not weighted:
            continue
        line = {"group": group[0], "name": group[-1], "threshold": threshold, "rule": rule, "band": band, "hours": len(per_hour),
                "weighted_contracts": weighted,
                "result_cents_per_contract": {point: 100 * fsum(row[index] for row in per_hour.values()) / weighted for point, index in POINTS.items()}}
        if band == MIDDLE:
            line["result_at_settlement"] = _interval({hour: (row[RESULT_CLOSE], row[CONTRACTS]) for hour, row in per_hour.items()}, joint)[0]
            if group[0] in ("category", "fee"):
                line["description_only"] = True
            if group[0] != "all" and not (group[0] == "stratum" and confirmatory["strata"][group[1]]["read"]):
                line["result_at_settlement"].update(low=None, high=None, p=None, draws_without_entries=None)
                line["not_readable"] = True                 # unread strata and categories: point values only (the claims)
        if rule != HOLD:
            line["completed_share_at_settlement"] = fsum(row[FILLED_CLOSE] for row in per_hour.values()) / weighted
            line["no_edge_completed_share"] = fsum(row[NO_EDGE] for row in per_hour.values()) / weighted
            line["change_from_hold_at_settlement_cents"] = 100 * fsum(row[RESULT_CLOSE] - row[HELD_CLOSE] for row in per_hour.values()) / weighted
        explore.append(line)
    account_rows = []
    for name in sorted(accounts):
        per_hour = accounts[name].values()
        contracts = fsum(row[0] for row in per_hour)
        if contracts:
            account_rows.append({"stratum": name, "weighted_contracts": contracts,
                                 "total_cents_per_contract": 100 * fsum(row[2] + row[4] - row[5] for row in per_hour) / contracts,
                                 "fees_cents_per_contract": 100 * fsum(row[5] for row in per_hour) / contracts,
                                 "paired_share_of_contracts": 2 * fsum(row[1] for row in per_hour) / contracts})
    for name, line in confirmatory["strata"].items():
        info = strata[name]
        drawn = [market for market in sample["markets"] if market["stratum"] == name]
        line.update({"category": info["category"], "series": info["series"] if info["kind"] == "series" else len(info["series"]),
                     "volume": info["volume"], "hits": info["hits"], "hits_replayed": hits_replayed[name], "hits_lost": lost_hits[name],
                     "hits_open": open_hits[name], "markets_drawn": len(drawn),
                     "places": dict(sorted(Counter((placed.get(market["series"]) or {"place": THROUGH})["place"] for market in drawn).items())),
                     "fee_rates": sorted({market["fee_rate"] for market in used if market["stratum"] == name}),
                     "weighted_entry_contracts": by_stratum.get(name, 0.0)})
    fees = Counter((market["fee_source"], market["fee_rate"]) for market in used)
    audited = [value for value in events.values() if "error" not in value]
    first_ts = sample["first_ts"]
    return {
        "sample": {key: sample[key] for key in ("universe", "first_ts", "last_ts", "draw", "listed", "kept", "left_out", "rule", "listing_sha256")},
        "sample_sha256": sample_sha256, "places_sha256": _digest([places_path]), "places_made_for_this_sample": own_places,
        "series_listed_at": listed_at,
        "markets": {"drawn": len(sample["markets"]), **dict(sorted(Counter(status.values()).items())), "lost_by_reason": dict(sorted(lost_markets.items())),
                    "lost_markets": lost_list, "placed_through_without_a_frozen_place": dict(sorted(defaulted.items())),
                    "replayed_with_archived_prints": sum(status[ticker] == "replayed" for ticker in archived if ticker in status)},
        "prints": prints, "prints_after_close": after_close,
        "fee_rates": [{"source": source, "rate": rate, "markets": number} for (source, rate), number in sorted(fees.items())],
        "fee_evidence": {"changes_recorded": len(changes),
                         "changes_from_period_start_on": sum(_when(change.get("scheduled_ts")) >= first_ts for change in changes),
                         "changes_without_a_readable_time": sum(_when(change.get("scheduled_ts")) == float("-inf") for change in changes),
                         "events_read": len(audited), "events_with_fee_keys": sum(bool(value.get("fee_keys")) for value in audited),
                         "fee_keys_seen": sorted({key for value in audited for key in value.get("fee_keys", [])})},
        "settings": {"thresholds": list(thresholds), "lot": lot, "delay_seconds": delay, "queues": list(queues), "marks": marks,
                     "resamples": resamples, "seed": seed, "fee_quantum": FEE_QUANTUM, "stress_quantum": STRESS_QUANTUM,
                     "hours_drawn_from": len(joint.order), "fee_histories_saved": histories, "still_failing_lost": still_failing_lost,
                     "live_only": live_only, "reading": READINGS[(live_only, still_failing_lost)],
                     # the replay's settings only: which markets count lost is the reading's
                     "the_frozen_settings": (tuple(thresholds) == THRESHOLDS and lot == LOT and delay == DELAY and tuple(queues) == QUEUES
                                             and marks == MARK_LAST and resamples == READ_DRAWS and seed == SEED)},
        "reading": confirmatory, "pooled": pooled_row, "sensitivities": sensitivities, "rows": explore, "maker_account": account_rows,
    }


def null_check(directory: Path, runs: int = NULL_RUNS, resamples: int = READ_DRAWS, seed: int = SEED, progress=None) -> dict:
    """The frozen reading on synthetic results with no edge, laid on the drawn sample (run before any replay).

    Every drawn market gets entry contracts in proportion to its volume (times a lognormal
    factor) and a result per contract of an hour shock plus its own noise, both of mean zero,
    so each stratum's true result is zero. Two shapes: normal shocks, and shocks that gain
    half a cent 95% of the time and lose 9.5 cents otherwise. Writes ``null_check.json``
    with the share of runs that showed a lead, the mean number of leads, the share of read
    strata whose lower quantile was above zero and of those whose upper quantile was below
    zero (clear losses), how often the count of gains exceeded its null's 95th percentile and
    how often its null share was at most 5%, and each run's number of leads, null 95th
    percentile and smallest p-value among the read strata.
    """
    directory = Path(directory)
    sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
    strata = sample["strata"]
    kinds = {name: info["kind"] for name, info in strata.items()}
    hours = {market["anchor_hour"] for market in sample["markets"]}
    joint = _Joint(hours, resamples, f"{seed}:null-joint")
    shapes = {"normal": lambda rng: rng.gauss(0.0, 0.01), "rare loss": lambda rng: 0.005 if rng.random() < 0.95 else -0.095}
    summary = {}
    for shape, shock in shapes.items():
        with_lead, leads, read, gains, per_run, smallest, above, reached, nineties = 0, 0, 0, 0, [], [], 0, 0, []
        with_loss, losses, small_share, null_by_run = 0, 0, 0, []
        for run in range(runs):
            rng = random.Random(f"{seed}:null:{shape}:{run}")
            hour_shock = {hour: shock(rng) for hour in sorted(hours)}
            sums: dict[str, dict[int, list[float]]] = {name: defaultdict(lambda: [0.0, 0.0]) for name in strata}
            for market in sample["markets"]:
                contracts = market["volume"] * rng.lognormvariate(0.0, 1.0) * 0.3
                result = contracts * (hour_shock[market["anchor_hour"]] + rng.gauss(0.0, 0.02))
                sums[market["stratum"]][market["anchor_hour"]][0] += market["weight"] * result
                sums[market["stratum"]][market["anchor_hour"]][1] += market["weight"] * contracts
            reading = read_strata({name: {hour: tuple(value) for hour, value in table.items()} for name, table in sums.items()}, kinds,
                                  {}, {name: True for name in strata}, joint)
            count = reading["count"]
            with_lead += bool(reading["leads"])
            leads += len(reading["leads"])
            read += reading["read"]
            gains += count["observed"]
            per_run.append(len(reading["leads"]))
            with_loss += bool(reading["clear_losses"])
            losses += len(reading["clear_losses"])
            read_p = [line["p"] for line in reading["strata"].values() if line["read"]]
            smallest.append(min(read_p) if read_p else None)
            null_by_run.append(count.get("null_95th"))
            if count["strata"]:
                above += count["observed"] > count["null_95th"]
                reached += count["observed"] >= count["null_95th"] and count["observed"] > 0
                small_share += count["share_of_null_at_or_above_observed"] <= 0.05
                nineties.append(count["null_95th"])
            if progress and (run + 1) % 20 == 0:
                progress(f"{shape}: {run + 1} runs")
        summary[shape] = {"runs": runs, "share_of_runs_with_a_lead": with_lead / runs, "mean_leads": leads / runs,
                          "mean_strata_read": read / runs, "mean_strata_with_lower_quantile_above_zero": gains / runs,
                          "share_of_read_strata_with_lower_quantile_above_zero": gains / read if read else None,
                          "share_of_runs_with_count_above_null_95th": above / runs,
                          "share_of_runs_with_count_at_or_above_null_95th_and_above_zero": reached / runs,
                          "mean_null_95th": fsum(nineties) / len(nineties) if nineties else None,
                          "share_of_runs_with_null_share_at_or_below_5_percent": small_share / runs,
                          "share_of_runs_with_a_clear_loss": with_loss / runs, "mean_clear_losses": losses / runs,
                          "share_of_read_strata_with_upper_quantile_below_zero": losses / read if read else None,
                          "leads_by_run": per_run, "null_95th_by_run": null_by_run, "smallest_read_p_by_run": smallest}
    result = {"sample_sha256": _digest([directory / "sample.json"]), "resamples": resamples, "shapes": summary}
    _write(directory / "null_check.json", json.dumps(result, indent=1))
    return result


def _deciding_reading(report_: dict, which: str) -> str:
    """The deciding reading a ``report`` output holds, or a refusal (ADR-036's amendment of 2026-12-13).

    Its settings must say, as true or false, whether it was read live only and with markets still
    failing lost, and that its replay used the frozen settings; its reading must be complete tapes or
    the frozen rule; and it must have been made once fetching had stopped, with no drawn market left
    unfinished or unattempted.
    """
    settings = report_.get("settings") if isinstance(report_, dict) else None
    _require(isinstance(settings, dict) and all(isinstance(settings.get(key), bool) for key in ("live_only", "still_failing_lost", "the_frozen_settings")),
             f"the {which} report does not record live_only, still_failing_lost and the_frozen_settings as true or false")
    reading = READINGS[(settings["live_only"], settings["still_failing_lost"])]
    _require(reading in DECIDING, f"the {which} report is a context reading: only complete tapes and the frozen rule decide")
    _require(settings["the_frozen_settings"], f"the {which} report was not replayed at the frozen settings")
    markets = report_.get("markets")
    _require(isinstance(markets, dict) and not markets.get("not finished") and not markets.get("not attempted"),
             f"the {which} report was made before fetching stopped: a drawn market was not finished or not attempted")
    return reading


def confirm(period_report: Path, confirmation_report: Path, alpha: float = CONFIRM_ALPHA, leads: Sequence[str] | None = None) -> dict:
    """The period's leads read in the preceding week (the frozen rule), from the two weeks' ``report`` outputs.

    A lead is confirmed when its stratum, drawn there as the same kind of stratum, passes the
    gate there, its lower quantile there is above zero, and Holm's step-down at ``alpha`` over
    the p-values there of all the leads rejects it. A lead not drawn there as its own stratum, or
    not read there, stays in Holm's family with p = 1 and is unconfirmed. The leads are the period
    report's own, or ``leads``, each of which must be one of them: ``decide`` passes the leads of
    both deciding readings. Both reports must hold the same deciding reading (``_deciding_reading``)
    and have been replayed at the same frozen places, and the confirmation week must end just
    before the period starts and be as long.
    """
    period = json.loads(Path(period_report).read_text(encoding="utf-8"))
    there = json.loads(Path(confirmation_report).read_text(encoding="utf-8"))
    reading = _deciding_reading(period, "period")
    _require(_deciding_reading(there, "confirmation week") == reading, "the two weeks were not read the same way: live_only or still_failing_lost differs")
    _require(there["places_sha256"] == period["places_sha256"], "the confirmation week was not replayed at the period's frozen places")
    first, last, before_first, before_last = (period["sample"]["first_ts"], period["sample"]["last_ts"], there["sample"]["first_ts"],
                                              there["sample"]["last_ts"])
    _require(before_last + 1 == first and before_last - before_first == last - first, "the confirmation week is not the one before the period")
    own = period["reading"]["leads"]
    leads = own if leads is None else list(dict.fromkeys(leads))
    for name in leads:
        _require(name in own, f"{name} is not a lead of the period report")
    lines = {}
    for name in leads:
        line = there["reading"]["strata"].get(name)
        kind = period["reading"]["strata"][name]["kind"]
        drawn = line is not None and line["kind"] == kind
        read = bool(drawn and line["read"])
        lines[name] = {"kind": kind, "drawn_there_as_its_own_stratum": drawn, "read_there": read, "value_there": line["value"] if drawn else None,
                       "low_there": line["low"] if read else None, "p_there": line["p"] if read else 1.0}
    rejected = holm({name: item["p_there"] for name, item in lines.items()}, alpha)
    for name, item in lines.items():
        item["holm_rejected"] = name in rejected
        item["confirmed"] = bool(item["read_there"] and item["low_there"] > 0 and name in rejected)
    settings = period["settings"]
    return {"alpha": alpha, "period": [period["sample"]["first_ts"], period["sample"]["last_ts"]],
            "confirmation_period": [there["sample"]["first_ts"], there["sample"]["last_ts"]],
            "samples_sha256": [period["sample_sha256"], there["sample_sha256"]], "places_sha256": period["places_sha256"],
            "live_only": settings["live_only"], "still_failing_lost": settings["still_failing_lost"], "reading": reading,
            "leads": leads, "leads_of_the_period_report": own, "strata": lines,
            "confirmed": sorted(name for name, item in lines.items() if item["confirmed"])}


def deciding_leads(complete_tapes_report: Path, frozen_rule_report: Path) -> dict:
    """The period's leads: the strata both deciding readings give as leads (ADR-036's amendment of 2026-12-13).

    The confirmation week is drawn for exactly these (``draw --only``, the comma-separated ``only``),
    and each ``confirm`` of ``decide`` reads them as its Holm family. The leads of one reading only are
    listed; they are not drawn in the confirmation week and decide nothing. With no leads there is
    nothing to confirm and no confirmation week to draw.
    """
    one = json.loads(Path(complete_tapes_report).read_text(encoding="utf-8"))
    two = json.loads(Path(frozen_rule_report).read_text(encoding="utf-8"))
    _require(_deciding_reading(one, "first") == "complete tapes", "the first report is not the complete-tapes reading (report --still-failing-lost)")
    _require(_deciding_reading(two, "second") == "the frozen rule",
             "the second report is not the frozen rule's reading (report --live-only --still-failing-lost)")
    _require(one["sample_sha256"] == two["sample_sha256"] and one["places_sha256"] == two["places_sha256"],
             "the two reports are not of one sample replayed at one set of places")
    first, second = set(one["reading"]["leads"]), set(two["reading"]["leads"])
    both = sorted(first & second)
    return {"leads": both, "only": ",".join(both),
            "leads_of_one_reading_only": {"complete tapes": sorted(first - second), "the frozen rule": sorted(second - first)}}


def decide(complete_tapes_period: Path, complete_tapes_there: Path, frozen_rule_period: Path, frozen_rule_there: Path,
           alpha: float = CONFIRM_ALPHA) -> dict:
    """ADR-036's decision: a lead is a stratum both deciding readings give as a lead, confirmed only when both confirm it.

    Each reading's two weeks go to ``confirm`` with the leads of both (``deciding_leads``) as its
    Holm family; the two confirmation reports must be of one sample (amendment of 2026-12-13).
    """
    leads = deciding_leads(complete_tapes_period, frozen_rule_period)
    one = confirm(complete_tapes_period, complete_tapes_there, alpha, leads["leads"])
    two = confirm(frozen_rule_period, frozen_rule_there, alpha, leads["leads"])
    _require(one["samples_sha256"][1] == two["samples_sha256"][1], "the confirmation week's two reports are not of one sample")
    return {"alpha": alpha, **leads, "complete tapes": one, "the frozen rule": two,
            "confirmed": sorted(set(one["confirmed"]) & set(two["confirmed"]))}


def statuses(directory: Path) -> dict:
    """Each drawn market's status in the four readings, replaying nothing (ADR-036's amendment of 2026-12-13).

    From the log, the tapes on disk and the fee history: each reading's markets by status and its
    lost markets by reason; the markets the two deciding readings treat differently, and their
    strata's lost and open draws in each; and checks on the log: saved lines without a tape, markets
    with more than one saved line, and markets whose total from ``/markets/trades`` grew between
    attempts, which the frozen rule's reading assumes never happens.
    """
    directory = Path(directory)
    sample = json.loads((directory / "sample.json").read_text(encoding="utf-8"))
    markets, strata = sample["markets"], sample["strata"]
    series, changes, _, events, listed_at = _fee_inputs(directory, sample)
    refused = {}
    for market in markets:
        if tape_path(directory, market["ticker"]).exists():
            try:
                maker_rate(market, series, changes, events, listed_at)
            except TripError as exc:
                refused[market["ticker"]] = str(exc)
    tables, readings = {}, []
    for live_only, still in ((False, True), (True, True), (False, False), (True, False)):
        table = {}
        for ticker, (state, reason) in _market_statuses(directory, markets, live_only, still).items():
            table[ticker] = ("lost", refused[ticker]) if state == "tape" and ticker in refused else ("replayed" if state == "tape" else state, reason)
        tables[(live_only, still)] = table
        readings.append({"live_only": live_only, "still_failing_lost": still, "reading": READINGS[(live_only, still)],
                         "markets": dict(sorted(Counter(state for state, _ in table.values()).items())),
                         "lost_by_reason": dict(sorted(Counter(reason for state, reason in table.values() if state == "lost").items()))})
    one, two = tables[(False, True)], tables[(True, True)]
    differ = [market for market in markets if one[market["ticker"]] != two[market["ticker"]]]
    figures = {}
    for name in sorted({market["stratum"] for market in differ}):
        figures[name] = {"kind": strata[name]["kind"], "hits": strata[name]["hits"]}
        for label, table in (("complete tapes", one), ("the frozen rule", two)):
            lost = sum(market["hits"] for market in markets if market["stratum"] == name and table[market["ticker"]][0] == "lost")
            open_ = sum(market["hits"] for market in markets if market["stratum"] == name and table[market["ticker"]][0] in ("not finished", "not attempted"))
            figures[name][label] = {"hits_lost": lost, "hits_open": open_, "lost_share": lost / strata[name]["hits"]}
    drawn = {market["ticker"] for market in markets}
    saved, totals = Counter(), defaultdict(list)
    for entry in _log_entries(directory):
        if entry.get("ticker") in drawn:
            saved[entry["ticker"]] += entry.get("status") == "saved"
            total = _live_total(entry)
            if total is not None:
                totals[entry["ticker"]].append(total)
    grew = {ticker: [str(total) for total in values] for ticker, values in sorted(totals.items())
            if any(later > earlier for index, earlier in enumerate(values) for later in values[index + 1:])}
    return {"readings": readings,
            "differ": [{"ticker": market["ticker"], "stratum": market["stratum"], "kind": strata[market["stratum"]]["kind"],
                        "complete tapes": list(one[market["ticker"]]), "the frozen rule": list(two[market["ticker"]])} for market in differ],
            "strata_that_differ": figures,
            "checks": {"saved_lines_without_a_tape": sorted(ticker for ticker in saved if saved[ticker] and not tape_path(directory, ticker).exists()),
                       "markets_with_more_than_one_saved_line": sorted(ticker for ticker, count in saved.items() if count > 1),
                       "live_totals_that_grew": grew}}


# ---------------------------------------------------------------- command line

def _numbers(text: str) -> tuple[float, ...]:
    return tuple(float(part) for part in text.split(",") if part)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Section 6's micro round trip on a sample of every Kalshi series (keyless GETs, no orders).")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("scan", help="list every settled non-combo market of a period, in chunks of close times")
    listing.add_argument("directory", type=Path)
    listing.add_argument("--first", type=int, required=True, help="earliest close time, epoch seconds")
    listing.add_argument("--last", type=int, required=True, help="latest close time, epoch seconds")
    listing.add_argument("--chunk", type=int, default=CHUNK)
    names = lambda text: tuple(part for part in text.split(",") if part)  # noqa: E731
    drawing = commands.add_parser("draw", help="draw markets from each stratum of a complete scan (the frozen rule)")
    drawing.add_argument("universe", type=Path)
    drawing.add_argument("directory", type=Path)
    drawing.add_argument("--min-hours", type=int, default=MIN_HOURS, help="expected distinct anchored hours a stratum needs to be read")
    drawing.add_argument("--hits", type=int, default=HITS, help="draws in a stratum that is read")
    drawing.add_argument("--context-hits", type=int, default=CONTEXT_HITS, help="draws in a context pool")
    drawing.add_argument("--seed", type=int, default=SEED)
    drawing.add_argument("--only", type=names, default=None,
                         help="strata to draw: series tickers or pool:<category> (the leads command's only); every stratum when left out")
    drawing.add_argument("--skip-frequencies", type=names, default=SKIP_FREQUENCIES)
    getting = commands.add_parser("fetch", help="save every print of each drawn market, the fee history and a few drawn events")
    getting.add_argument("directory", type=Path)
    getting.add_argument("--max-pages", type=int, default=MAX_PAGES)
    getting.add_argument("--audit-events", type=int, default=AUDIT_EVENTS)
    reading = commands.add_parser("books", help="one session of book reads for the drawn series (the frozen rule)")
    reading.add_argument("directory", type=Path)
    reading.add_argument("--reads", type=int, default=BOOK_READS)
    reading.add_argument("--gap", type=float, default=BOOK_GAP)
    placing = commands.add_parser("places", help="freeze each drawn series' place in the queue from its books")
    placing.add_argument("directory", type=Path)
    show = commands.add_parser("report", help="replay the saved markets at their maker fees and read them by the frozen rule")
    show.add_argument("directory", type=Path)
    show.add_argument("--thresholds", type=_numbers, default=THRESHOLDS)
    show.add_argument("--lot", type=float, default=LOT)
    show.add_argument("--delay", type=float, default=DELAY)
    show.add_argument("--queues", type=_numbers, default=QUEUES)
    show.add_argument("--resamples", type=int, default=READ_DRAWS)
    show.add_argument("--marks", choices=(MARK_LAST, MARK_SIDES), default=MARK_LAST)
    show.add_argument("--workers", type=int, default=1)
    show.add_argument("--still-failing-lost", action="store_true",
                      help="fetching has stopped: count markets whose last attempt's requests kept failing as lost "
                           "(alone: the complete-tapes reading; with --live-only: the frozen rule's)")
    show.add_argument("--live-only", action="store_true",
                      help="read as the rule's one endpoint, /markets/trades, would have: a market it would have left, or whose last "
                           "read of it to its end fell short, is lost (with --still-failing-lost: the frozen rule's reading)")
    confirming = commands.add_parser("confirm", help="confirm the period's leads from one deciding reading's two weekly report outputs (Holm)")
    confirming.add_argument("period_report", type=Path)
    confirming.add_argument("confirmation_report", type=Path)
    confirming.add_argument("--alpha", type=float, default=CONFIRM_ALPHA)
    confirming.add_argument("--leads", type=names, default=None,
                            help="the Holm family, each a lead of the period report: the leads command's only (default: the period report's own)")
    pairing = commands.add_parser("leads", help="the period's leads: the strata both deciding readings' reports give as leads")
    pairing.add_argument("complete_tapes_report", type=Path, help="report --still-failing-lost, once fetching has stopped")
    pairing.add_argument("frozen_rule_report", type=Path, help="report --live-only --still-failing-lost, once fetching has stopped")
    deciding = commands.add_parser("decide", help="confirm the leads in both deciding readings; a lead is confirmed only when both confirm it")
    deciding.add_argument("complete_tapes_period", type=Path)
    deciding.add_argument("complete_tapes_there", type=Path, help="the confirmation week's report --still-failing-lost")
    deciding.add_argument("frozen_rule_period", type=Path)
    deciding.add_argument("frozen_rule_there", type=Path, help="the confirmation week's report --live-only --still-failing-lost")
    deciding.add_argument("--alpha", type=float, default=CONFIRM_ALPHA)
    counting = commands.add_parser("statuses", help="each drawn market's status in the four readings, from the log and tapes; replays nothing")
    counting.add_argument("directory", type=Path)
    check = commands.add_parser("null-check", help="run the frozen reading on synthetic results with no edge, on the drawn sample")
    check.add_argument("directory", type=Path)
    check.add_argument("--runs", type=int, default=NULL_RUNS)
    check.add_argument("--resamples", type=int, default=READ_DRAWS)
    args = parser.parse_args(argv)
    say = lambda line: print(line, file=sys.stderr, flush=True)  # noqa: E731
    try:
        if args.command == "scan":
            result = scan(PublicReader(tries=60), args.directory, args.first, args.last, size=args.chunk, progress=say)
        elif args.command == "draw":
            _require(args.only is None or bool(args.only), "--only names no stratum: with no leads there is no confirmation week to draw")
            result = draw(args.universe, args.directory, min_hours=args.min_hours, hits=args.hits, context_hits=args.context_hits,
                          seed=args.seed, only=args.only or (), skip_frequencies=args.skip_frequencies)
        elif args.command == "fetch":
            result = fetch(PublicReader(tries=60), args.directory, max_pages=args.max_pages, audit_events=args.audit_events, progress=say)
        elif args.command == "books":
            result = books(PublicReader(tries=60), args.directory, reads=args.reads, gap=args.gap, progress=say)
        elif args.command == "places":
            result = places(args.directory)
        elif args.command == "confirm":
            result = confirm(args.period_report, args.confirmation_report, alpha=args.alpha, leads=args.leads)
        elif args.command == "leads":
            result = deciding_leads(args.complete_tapes_report, args.frozen_rule_report)
        elif args.command == "decide":
            result = decide(args.complete_tapes_period, args.complete_tapes_there, args.frozen_rule_period, args.frozen_rule_there,
                            alpha=args.alpha)
        elif args.command == "statuses":
            result = statuses(args.directory)
        elif args.command == "null-check":
            result = null_check(args.directory, runs=args.runs, resamples=args.resamples, progress=say)
        else:
            result = report(args.directory, thresholds=args.thresholds, lot=args.lot, delay=args.delay, queues=args.queues,
                            resamples=args.resamples, marks=args.marks, workers=args.workers, still_failing_lost=args.still_failing_lost,
                            live_only=args.live_only, progress=say)
    except (TripError, FlowError, OSError, ValueError, KeyError) as exc:
        print(f"error: {_reason(exc) if not isinstance(exc, (OSError, KeyError)) else exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
