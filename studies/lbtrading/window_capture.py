"""Experiment 5: record the books and trades of Kalshi's 15-minute crypto markets.

Each 15-minute window has one open market per series. ``record`` finds the open market
of each series, records them together with the package's ``collect_markets`` (the code
behind ``collect-live``) and moves on when the window closes. Every file it writes is an
ordinary capture under ``<directory>/production`` that ``backtest-maker`` reads; the
capture format is the package's and is not changed here.

The public API reports a request budget in its headers (a 600-unit bucket; a book costs
10, a trade page 50; market and listing reads served from Kalshi's cache cost nothing).
Its reset header gives the seconds until the bucket is full: in both answers read on
2026-12-11 it was (600 - remaining) / 200, so the bucket refills about 200 units a
second. Other clients behind the same address may draw on it too. ``PacedClient`` waits
before a request when its estimate of the budget is short and asks again after a refusal
(HTTP 429), after half a second, then one, two and so on, up to half a second past the
reset time. A rate header that is not a finite number is ignored. A snapshot is retried
whole, so its timestamps keep their meaning: the book is requested at
``book_requested_at`` and has been read by ``observed_at``, with no pause between. A
trade page is retried alone, because its window is fixed by its bounds.

Rounds are scheduled ``--period`` seconds apart from the window's first round; a round
that starts late is followed at once by the next until the schedule is met. The last
round starts no later than ``--stop-before`` seconds ahead of the close. The default of
20 seconds loses nothing the maker can use: its planner stops quoting a minute before
the close and a quote lives 30 seconds. When rounds run slower than the schedule and the
stop time comes first, the injected ``wait`` raises ``KeyboardInterrupt``, which
``collect_markets`` records as an interrupted capture, and the journal marks that stop
as planned. The next window's period stretches to 1.1 times the average time a round
took, when that is longer, up to 24 seconds: 0.8 of the backtester's 30-second limit,
past which ``backtest_maker`` counts the time between two frames as a data gap.
``--period`` is held to 1 to 24 seconds for the same reason.

    PYTHONPATH=src python studies/lbtrading/window_capture.py record data/exp5/rec --windows 7
    PYTHONPATH=src python studies/lbtrading/window_capture.py outcomes data/exp5/rec

``record`` appends one line per window to ``windows.jsonl``. ``--windows`` counts every
window it attempts, recorded or skipped, so the end of a run is fixed by its start. A
window in which no series has a market to record still gets a line, with its close,
``"captures": []``, ``"skipped": true`` and the reasons in ``series_missing``, and so
does a window that went by while the previous window's lookups or rounds ran (its
requests are zero); lines written by earlier versions have no ``skipped`` key, which
reads as false. The ``requests`` of a line count that window's lookups as well as its
rounds, and its ``lowest_remaining`` is the lowest remaining budget seen during them. A
capture's ``path`` is stored as written, starting with the directory as typed on the
command line, so a reader should find the file by its name in
``<directory>/production``. Ctrl-C or SIGTERM ends a run with exit status 130; inside a
window, the captures' footers and the window's line are written first. ``outcomes``
reads each recorded market once, after it has settled, and writes ``outcomes.json``.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
import math
from pathlib import Path
import signal
import ssl
import sys
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from kalshiquant.capture import PRODUCTION_URL, CaptureError, collect_markets, read_capture
from kalshiquant.maker_backtest import SimulationPolicy
from kalshiquant.market_data import MarketDataClient, MarketDataError
from kalshiquant.models import ModelError, timestamp


SERIES = ("KXBTC15M", "KXETH15M", "KXSOL15M")
# Costs read from the response headers on 2026-12-11. They only plan the waits; the
# headers of each answer correct the estimate.
COSTS = {"trades": 50.0, "orderbook": 10.0, "market": 10.0, "listing": 50.0}
STATS = ("requests", "refused", "transient", "retries", "failures", "cost", "waited_seconds")
# backtest_maker counts the time between two frames past its gap limit as a data gap; 0.8 of
# the limit leaves room for a round that starts late. It bounds --period and the stretch.
MAX_PERIOD = 0.8 * SimulationPolicy().max_observation_gap_seconds
# A lookup comes at least three seconds after a close and may retry for 15 more: a market
# then has under 882 seconds left, so --min-left must stay below that, with room for a slow listing.
MAX_MIN_LEFT = 870.0
WINDOW = timedelta(minutes=15)
PASSED = "went by while the previous window's lookups or rounds ran"


class WindowCaptureError(ValueError):
    pass


class _Retry(MarketDataError):
    """A refusal or transient failure inside a snapshot; the snapshot is asked again whole."""

    def __init__(self, pause: float | None):
        super().__init__("Market-data request was refused or failed")
        self.pause = pause


def _header(headers, name: str, default):
    try:
        value = headers.get(name) if headers is not None else None
        number = float(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    # float() accepts "nan" and "inf"; min and max would pass a NaN on to sleep(), which raises.
    return number if number is None or math.isfinite(number) else default


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PacedClient(MarketDataClient):
    """Keyless GETs that stay inside the budget the venue reports in its headers."""

    def __init__(self, base_url: str = PRODUCTION_URL, timeout: float = 10, *, opener: Callable = urlopen,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 rate: float = 200.0, margin: float = 20.0, tries: int = 10):
        super().__init__(base_url, timeout)
        if not rate > 0 or margin < 0 or type(tries) is not int or tries < 1:
            raise WindowCaptureError("rate must be positive, margin nonnegative and tries at least 1")
        self.opener, self.sleep, self.clock = opener, sleep, clock
        self.rate, self.margin, self.tries = rate, margin, tries
        self.limit = 600.0
        self.remaining: float | None = None
        self.seen_at = 0.0
        self.atomic, self.snapshot_attempt = False, 0
        self.stats = dict.fromkeys(STATS, 0)
        self.stats["lowest_remaining"] = None

    @staticmethod
    def kind(path: str) -> str:
        if path == "/markets/trades":
            return "trades"
        if path == "/markets":
            return "listing"
        return "orderbook" if path.endswith("/orderbook") else "market"

    def budget(self) -> float | None:
        """The units the bucket should hold now, from the last header and the refill rate."""
        if self.remaining is None:
            return None
        return min(self.limit, self.remaining + self.rate * max(0.0, self.clock() - self.seen_at))

    def _pause(self, seconds: float) -> None:
        seconds = min(max(seconds, 0.0), 30.0)
        if seconds:
            self.stats["waited_seconds"] += seconds
            self.sleep(seconds)

    @staticmethod
    def backoff(headers, attempt: int) -> float:
        """Half a second, doubling with each refusal, up to half a second past the reset time."""
        return min(_header(headers, "x-ratelimit-reset", 3.0) + 0.5, 0.5 * 2 ** attempt)

    def _wait_for(self, need: float) -> None:
        budget = self.budget()
        if budget is not None and budget < need:
            self._pause((need - budget) / self.rate)

    def _note(self, headers, kind: str) -> None:
        limit = _header(headers, "x-ratelimit-limit", None)
        if limit and limit > 0:
            self.limit = limit
        cost = _header(headers, "x-ratelimit-cost", None)
        remaining = _header(headers, "x-ratelimit-remaining", None)
        if cost:
            self.stats["cost"] += cost
        if remaining is None and cost and self.remaining is not None:
            remaining = max(0.0, self.budget() - cost)     # charge the estimate when no balance is reported
        if remaining is not None:
            self.remaining, self.seen_at = remaining, self.clock()
            low = self.stats["lowest_remaining"]
            self.stats["lowest_remaining"] = remaining if low is None else min(low, remaining)

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.base_url}{path}" + ("?" + urlencode(params) if params else "")
        request = Request(url, headers={"Accept": "application/json", "User-Agent": "kalshiquant-research/0.1"},
                          method="GET")
        kind = self.kind(path)
        attempts = 1 if self.atomic else self.tries
        for attempt in range(attempts):
            if not self.atomic:
                self._wait_for(COSTS[kind] + self.margin)
            step = self.snapshot_attempt if self.atomic else attempt      # how many times this was asked before
            self.stats["requests"] += 1
            pause = None
            try:
                with self.opener(request, timeout=self.timeout) as response:
                    raw = response.read(10_000_001)
                    self._note(response.headers, kind)
            except HTTPError as exc:
                status, headers = exc.code, exc.headers
                exc.close()
                self._note(headers, kind)
                if status == 429:
                    self.stats["refused"] += 1
                    pause = self.backoff(headers, step)
                elif status >= 500:
                    self.stats["transient"] += 1
                    pause = 2.0 + step
                else:
                    raise MarketDataError(f"Market-data request returned HTTP {status}") from None
            except URLError as exc:
                if isinstance(exc.reason, ssl.SSLCertVerificationError):
                    raise MarketDataError("TLS certificate verification failed; configure SSL_CERT_FILE "
                                          "with a trusted CA bundle") from None
                self.stats["transient"] += 1
                pause = 2.0 + step
            except (TimeoutError, OSError, HTTPException):
                self.stats["transient"] += 1
                pause = 2.0 + step
            if pause is None:
                return self._decode(raw)
            if self.atomic:
                raise _Retry(pause)
            if attempt + 1 < attempts:
                self.stats["retries"] += 1
                self._pause(pause)
        self.stats["failures"] += 1
        raise MarketDataError("Market-data request kept failing")

    @staticmethod
    def _decode(raw: bytes) -> dict:
        if len(raw) > 10_000_000:
            raise MarketDataError("Market-data response exceeded the 10 MB limit")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise MarketDataError("Market-data response was not valid JSON") from None
        if not isinstance(payload, dict):
            raise MarketDataError("Expected a JSON object from the market-data endpoint")
        return payload

    def snapshot(self, ticker: str) -> dict:
        for attempt in range(self.tries):
            self._wait_for(COSTS["market"] + COSTS["orderbook"] + self.margin)
            self.atomic, self.snapshot_attempt = True, attempt
            try:
                return super().snapshot(ticker)
            except _Retry as exc:
                pause = exc.pause
            finally:
                self.atomic = False
            if attempt + 1 < self.tries:
                self.stats["retries"] += 1
                self._pause(pause)
        self.stats["failures"] += 1
        raise MarketDataError("Market-data snapshot kept failing")

    def market(self, ticker: str) -> dict:
        market = self._get("/markets/" + quote(ticker, safe="")).get("market")
        if not isinstance(market, dict) or market.get("ticker") != ticker:
            raise MarketDataError("Market metadata does not match the requested ticker")
        return market


def open_market(client: MarketDataClient, series: str, now: datetime, min_left: float):
    """The open market of a series with at least ``min_left`` seconds to its close, or None."""
    best = None
    for market in client.list_markets(series=series, limit=10)["markets"]:
        ticker = market.get("ticker")
        try:
            close = timestamp(market.get("close_time"))
        except ModelError:
            continue
        if (not isinstance(ticker, str) or not ticker.startswith(series + "-")
                or market.get("status") not in {"active", "open"}
                or (close - now).total_seconds() < min_left):
            continue
        if best is None or close < best[1]:
            best = (ticker, close)
    return best


def record_window(client: MarketDataClient, markets: list, directory: Path, *, period: float, stop_before: float,
                  now: Callable[[], datetime] = _utcnow, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Record the markets round robin; the last round starts no later than ``stop_before`` seconds before the close.

    Rounds are scheduled ``period`` seconds apart from the first; a late round is followed at
    once by the next until the schedule is met.
    """
    if not markets or not 1 <= period <= 60 or not 0 <= stop_before < 900:
        raise WindowCaptureError("a window needs markets, a period of 1 to 60 seconds and a margin of 0 to 900 seconds")
    close = min(close for _, close in markets)
    deadline = close - timedelta(seconds=stop_before)
    begun = now()
    left = (deadline - begun).total_seconds()
    if left <= 0:
        raise WindowCaptureError("the window has already reached its stop time")
    rounds = min(10000, int(left // period) + 1)
    clock = {"round": 0, "started": begun, "busy": 0.0, "planned_stop": False, "idle": False}

    def wait(_interval):
        current = now()
        clock["busy"] += (current - clock["started"]).total_seconds()
        clock["round"] += 1
        target = begun + timedelta(seconds=clock["round"] * period)
        if current >= deadline or target > deadline:
            clock["planned_stop"] = True
            raise KeyboardInterrupt
        pause = (target - current).total_seconds()
        if pause > 0:
            clock["idle"] = True        # a Ctrl-C in this sleep falls between rounds
            sleep(pause)
        clock["started"], clock["idle"] = now(), False

    result = collect_markets([ticker for ticker, _ in markets], directory, samples=rounds, interval=period,
                             client=client, wait=wait)
    ended = now()
    # After a planned stop or a Ctrl-C in the schedule sleep, wait() has already counted the last
    # round. A Ctrl-C inside a request cuts a round short, which is neither counted nor busy time.
    counted = clock["planned_stop"] or clock["idle"]
    cut_short = bool(result["interrupted"]) and not counted
    if not counted and not cut_short:
        clock["busy"] += (ended - clock["started"]).total_seconds()
    done = clock["round"] + (0 if counted or cut_short else 1)
    return {"close_time": close.isoformat(), "stop_time": deadline.isoformat(), "began": begun.isoformat(),
            "ended": ended.isoformat(), "period_seconds": period, "rounds_requested": rounds,
            "rounds_done": done, "busy_seconds_per_round": clock["busy"] / done if done else None,
            "planned_stop": clock["planned_stop"],
            "user_interrupt": bool(result["interrupted"] and not clock["planned_stop"]),
            "captures": [{name: capture[name] for name in ("ticker", "path", "succeeded", "failed", "accepted_trades",
                                                           "late_trades_excluded", "reason", "complete")}
                         for capture in result["captures"]]}


def _next_boundary(moment: datetime, minutes: int = 15) -> datetime:
    floor = moment.replace(minute=moment.minute - moment.minute % minutes, second=0, microsecond=0)
    return floor + timedelta(minutes=minutes)


def find_markets(client: MarketDataClient, series: tuple, min_left: float, *, now: Callable[[], datetime] = _utcnow,
                 sleep: Callable[[float], None] = time.sleep, tries: int = 4, pause: float = 5.0):
    """The open market of each series; a series not yet listed is looked up again ``pause`` seconds later.

    Listings are served from a cache for some seconds, so just after a close the new
    window's market can be missing from them for a moment.
    """
    found, missing = {}, {}
    for attempt in range(tries):
        if attempt:
            sleep(pause)
        current = now()
        for name in series:
            if name in found:
                continue
            try:
                market = open_market(client, name, current, min_left)
            except MarketDataError as exc:
                missing[name] = str(exc)
                continue
            if market:
                found[name] = market
                missing.pop(name, None)
            else:
                missing[name] = "no open market with time left"
        if len(found) == len(series):
            break
    return ([found[name] for name in series if name in found],
            [{"series": name, "reason": reason} for name, reason in missing.items()])


def _same_window(markets: list, close: datetime, current: datetime, margin: float) -> tuple[list, list]:
    """The markets at the most common close no later than ``close`` (the earliest on a tie), if it is more than
    ``margin`` seconds away.

    ``close`` ends the window looked for. find_markets keeps what its first attempts found, so
    after slow lookups a market can be near its stop time or in another window than the
    others, and lookups that run past the close find the next window's markets. Those are
    left out, so the window looked for gets a skipped line, and so does any window that goes
    by before the next lookup. Returns the markets kept and, for each one left out, its
    series and the reason.
    """
    count = Counter(moment for _, moment in markets if moment <= close)
    chosen = min(count, key=lambda moment: (-count[moment], moment)) if count else None
    soon = chosen is None or (chosen - current).total_seconds() <= margin
    kept, dropped = [], []
    for ticker, moment in markets:
        if moment > close:
            reason = "closes after the window looked for"
        elif moment != chosen:
            reason = "closes at another time than the others"
        elif soon:
            reason = "too little time left to record"
        else:
            kept.append((ticker, moment))
            continue
        dropped.append({"series": ticker.split("-")[0], "reason": reason})
    return kept, dropped


def _check_options(windows, series, period, stop_before, min_left) -> None:
    """Refuse options that could not record a window, before any wait or lookup."""
    if type(windows) is not int or not 1 <= windows <= 200 or not series or len(series) > 4:
        raise WindowCaptureError("record 1 to 200 windows of one to four series")
    if len(set(series)) != len(series):
        raise WindowCaptureError("name each series once")
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in (period, stop_before, min_left)):
        raise WindowCaptureError("period, stop_before and min_left must be finite numbers")
    if not 1 <= period <= MAX_PERIOD:
        raise WindowCaptureError(f"the period must be 1 to {MAX_PERIOD:g} seconds, inside the backtester's gap limit")
    if stop_before < 0:
        raise WindowCaptureError("stop_before must not be negative")
    if not stop_before + period < min_left < MAX_MIN_LEFT:
        raise WindowCaptureError(f"min_left must exceed stop_before plus the period and stay under {MAX_MIN_LEFT:g} "
                                 "seconds, so that a lookup made just after a close can find the new window's markets")


def record(directory: Path, *, series: tuple = SERIES, windows: int = 7, period: float = 5.0,
           stop_before: float = 20.0, min_left: float = 60.0, client: PacedClient | None = None,
           now: Callable[[], datetime] = _utcnow, sleep: Callable[[float], None] = time.sleep,
           report: Callable[[dict], None] | None = None) -> dict:
    """Attempt ``windows`` consecutive windows of each series; append one journal line per window.

    A window with no market to record counts too and gets a skipped line, as does a window
    that went by while the previous window's lookups or rounds ran, so a run ends at a time
    fixed by its start. The request counts of a line cover the window's lookups and rounds;
    its lowest remaining budget is the window's own, since the client's is reset before each
    window.
    """
    _check_options(windows, series, period, stop_before, min_left)
    client = client or PacedClient()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    journal = directory / "windows.jsonl"
    effective, misses, lines, looked_for = period, 0, [], None

    def write(window):
        with open(journal, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(window, separators=(",", ":")) + "\n")
        lines.append(window)
        if report:
            report(window)

    while len(lines) < windows:
        current = now()
        left = (_next_boundary(current) - current).total_seconds()
        if left < min_left:
            # This window's markets have too little time left and the next ones are not listed
            # yet: looking now would spend the lookups before there is anything to find.
            sleep(left + 3)
        close = _next_boundary(now())       # the window looked for, which a skipped line names
        # A window that went by while the previous window's lookups or rounds ran is journaled and counted.
        while looked_for is not None and close - looked_for > WINDOW and len(lines) < windows:
            looked_for += WINDOW
            write({"close_time": looked_for.isoformat(), "captures": [], "planned_stop": False, "user_interrupt": False,
                   "skipped": True, "series_missing": [{"series": name, "reason": PASSED} for name in series],
                   "requests": dict.fromkeys(STATS, 0), "lowest_remaining": None})
            misses += 1
            if misses >= 8:
                raise WindowCaptureError("no market to record in any series in eight consecutive windows")
        if len(lines) >= windows:
            break
        looked_for = close
        before = {name: client.stats[name] for name in STATS}
        client.stats["lowest_remaining"] = None
        found, missing = find_markets(client, series, min_left, now=now, sleep=sleep)
        markets, dropped = _same_window(found, close, now(), stop_before + period)
        missing += dropped
        if markets:
            close = markets[0][1]
            window = record_window(client, markets, directory, period=effective, stop_before=stop_before,
                                   now=now, sleep=sleep)
        else:
            window = {"close_time": close.isoformat(), "captures": [], "planned_stop": False, "user_interrupt": False}
        window.update(skipped=not markets, series_missing=missing,
                      requests={name: client.stats[name] - before[name] for name in STATS},
                      lowest_remaining=client.stats["lowest_remaining"])
        write(window)
        if window["user_interrupt"]:
            break
        misses = 0 if markets else misses + 1
        if misses >= 8:
            raise WindowCaptureError("no market to record in any series in eight consecutive windows")
        if markets:
            busy = window["busy_seconds_per_round"]
            effective = min(MAX_PERIOD, max(period, 1.1 * busy)) if busy else period
        if len(lines) < windows:
            sleep(max(0.0, (close - now()).total_seconds() + 3))
    skipped = sum(window["skipped"] for window in lines)
    return {"recorded": len(lines) - skipped, "skipped": skipped, "journal": str(journal),
            "captures": sum(len(window["captures"]) for window in lines),
            "complete": sum(capture["complete"] for window in lines for capture in window["captures"]),
            "interrupted": any(window["user_interrupt"] for window in lines)}


def capture_tickers(directory: Path) -> dict[str, list[str]]:
    """Validated captures under ``<directory>/production``, by ticker."""
    found: dict[str, list[str]] = {}
    for path in sorted((Path(directory) / "production").glob("capture-*.jsonl")):
        ticker = None
        try:
            for event in read_capture(path):
                ticker = ticker or event.get("ticker")
        except CaptureError:
            continue        # an unfinished or damaged file is left out, not repaired
        if ticker:
            found.setdefault(ticker, []).append(path.name)
    return found


def outcomes(directory: Path, *, client: PacedClient | None = None, now: Callable[[], datetime] = _utcnow) -> dict:
    """Read each recorded market once and keep its status and result; unsettled ones stay open."""
    client = client or PacedClient()
    rows, failures = {}, {}
    for ticker, files in capture_tickers(directory).items():
        try:
            market = client.market(ticker)
        except MarketDataError as exc:
            failures[ticker] = str(exc)
            continue
        rows[ticker] = {"status": market.get("status"), "result": market.get("result") or None,
                        "close_time": market.get("close_time"), "expiration_value": market.get("expiration_value"),
                        "floor_strike": market.get("floor_strike"), "files": files}
    payload = {"read_at": now().isoformat(), "markets": rows, "failures": failures}
    path = Path(directory) / "outcomes.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return {"path": str(path), "markets": len(rows), "settled": sum(row["result"] in {"yes", "no"} for row in rows.values()),
            "failures": len(failures)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record books and trades of Kalshi's 15-minute crypto markets.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("record", help="record consecutive windows")
    run.add_argument("directory", type=Path)
    run.add_argument("--series", nargs="+", default=list(SERIES))
    run.add_argument("--windows", type=int, default=7, help="consecutive windows to attempt, recorded or skipped")
    run.add_argument("--period", type=float, default=5.0,
                     help="rounds are scheduled this many seconds apart from the window's first; a late round is "
                          f"followed at once by the next until the schedule is met (1 to {MAX_PERIOD:g})")
    run.add_argument("--stop-before", type=float, default=20.0,
                     help="the last round starts no later than this many seconds before the close")
    run.add_argument("--min-left", type=float, default=60.0,
                     help="seconds a market must have left when it is looked up, more than --stop-before plus "
                          f"--period and under {MAX_MIN_LEFT:g}; a run started later in a window waits for the next")
    settle = commands.add_parser("outcomes", help="read the result of each recorded market")
    settle.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    # SIGTERM, which `timeout` sends, takes the Ctrl-C path: open captures get their footers and the window its line.
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        if args.command == "record":
            def show(window):
                print(json.dumps({"close": window["close_time"], "skipped": window["skipped"],
                                  "rounds": window.get("rounds_done", 0), "planned_stop": window["planned_stop"],
                                  "frames": {c["ticker"]: [c["succeeded"], c["failed"]] for c in window["captures"]},
                                  "refused": window["requests"]["refused"]}), flush=True)
            summary = record(args.directory, series=tuple(args.series), windows=args.windows, period=args.period,
                             stop_before=args.stop_before, min_left=args.min_left, report=show)
        else:
            summary = outcomes(args.directory)
    except (WindowCaptureError, CaptureError, MarketDataError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(summary))
    # An interrupt inside a window ends the run through record(), not through the except above.
    if summary.get("interrupted"):
        print("interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
