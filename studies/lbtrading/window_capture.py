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
(HTTP 429), after half a second, then one, two and so on up to the reset time. A snapshot is retried whole, so its timestamps keep
their meaning: the book is requested at ``book_requested_at`` and has been read by
``observed_at``, with no pause between. A trade page is retried alone, because its
window is fixed by its bounds.

Rounds start on a fixed schedule, and the last one starts no later than
``--stop-before`` seconds ahead of the close. The default of 20 seconds loses nothing the
maker can use: its planner stops quoting a minute before the close and a quote lives 30
seconds. When rounds run slower than the schedule and the stop time comes first, the
injected ``wait`` raises ``KeyboardInterrupt``, which ``collect_markets`` records as an
interrupted capture, and the journal marks that stop as planned. The next window's
schedule then stretches to the time the rounds took.

    PYTHONPATH=src python studies/lbtrading/window_capture.py record data/exp5 --windows 7
    PYTHONPATH=src python studies/lbtrading/window_capture.py outcomes data/exp5

``record`` appends one line per window to ``windows.jsonl``. ``outcomes`` reads each
recorded market once, after it has settled, and writes ``outcomes.json``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
from pathlib import Path
import ssl
import sys
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from kalshiquant.capture import PRODUCTION_URL, CaptureError, collect_markets, read_capture
from kalshiquant.market_data import MarketDataClient, MarketDataError
from kalshiquant.models import ModelError, timestamp


SERIES = ("KXBTC15M", "KXETH15M", "KXSOL15M")
# Costs read from the response headers on 2026-12-11. They only plan the waits; the
# headers of each answer correct the estimate.
COSTS = {"trades": 50.0, "orderbook": 10.0, "market": 10.0, "listing": 50.0}
STATS = ("requests", "refused", "transient", "retries", "failures", "cost", "waited_seconds")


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
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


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
        """Half a second, doubling with each refusal, never beyond the time to a full bucket."""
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
    """Record the given markets round robin; the last round starts ``stop_before`` seconds ahead of the close."""
    if not markets or not 1 <= period <= 60 or stop_before < 0:
        raise WindowCaptureError("a window needs markets, a period of 1 to 60 seconds and a nonnegative margin")
    close = min(close for _, close in markets)
    deadline = close - timedelta(seconds=stop_before)
    begun = now()
    left = (deadline - begun).total_seconds()
    if left <= 0:
        raise WindowCaptureError("the window has already reached its stop time")
    rounds = min(10000, int(left // period) + 1)
    clock = {"round": 0, "started": begun, "busy": 0.0, "planned_stop": False}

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
            sleep(pause)
        clock["started"] = now()

    result = collect_markets([ticker for ticker, _ in markets], directory, samples=rounds, interval=period,
                             client=client, wait=wait)
    ended = now()
    if not clock["planned_stop"]:
        clock["busy"] += (ended - clock["started"]).total_seconds()
    done = clock["round"] + (0 if clock["planned_stop"] else 1)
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


def record(directory: Path, *, series: tuple = SERIES, windows: int = 7, period: float = 5.0,
           stop_before: float = 20.0, min_left: float = 60.0, client: PacedClient | None = None,
           now: Callable[[], datetime] = _utcnow, sleep: Callable[[float], None] = time.sleep,
           report: Callable[[dict], None] | None = None) -> dict:
    """Record ``windows`` consecutive windows of each series; append one journal line per window."""
    if type(windows) is not int or not 1 <= windows <= 200 or not series or len(series) > 4:
        raise WindowCaptureError("record 1 to 200 windows of one to four series")
    client = client or PacedClient()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    journal = directory / "windows.jsonl"
    effective, recorded, misses, lines = period, 0, 0, []
    while recorded < windows:
        current = now()
        left = (_next_boundary(current) - current).total_seconds()
        if left < min_left:
            # This window's markets have too little time left and the next ones are not listed
            # yet: looking now would spend the lookups before there is anything to find.
            sleep(left + 3)
        markets, missing = find_markets(client, series, min_left, now=now, sleep=sleep)
        if not markets:
            misses += 1
            if misses > 8:
                raise WindowCaptureError("no open market in any series in eight consecutive windows")
            current = now()
            sleep(max(1.0, (_next_boundary(current) - current).total_seconds() + 3))
            continue
        misses = 0
        before = {name: client.stats[name] for name in STATS}
        window = record_window(client, markets, directory, period=effective, stop_before=stop_before,
                               now=now, sleep=sleep)
        window.update(series_missing=missing,
                      requests={name: client.stats[name] - before[name] for name in STATS},
                      lowest_remaining=client.stats["lowest_remaining"])
        with open(journal, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(window, separators=(",", ":")) + "\n")
        lines.append(window)
        recorded += 1
        if report:
            report(window)
        if window["user_interrupt"]:
            break
        busy = window["busy_seconds_per_round"]
        effective = min(60.0, max(period, 1.1 * busy)) if busy else period
        if recorded < windows:
            close = timestamp(window["close_time"])
            sleep(max(0.0, (close - now()).total_seconds() + 3))
    return {"windows": len(lines), "journal": str(journal),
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
    run.add_argument("--windows", type=int, default=7)
    run.add_argument("--period", type=float, default=5.0, help="seconds between the starts of two rounds")
    run.add_argument("--stop-before", type=float, default=20.0,
                     help="the last round starts this many seconds ahead of the close")
    run.add_argument("--min-left", type=float, default=60.0, help="skip a window with less time left")
    settle = commands.add_parser("outcomes", help="read the result of each recorded market")
    settle.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "record":
            def show(window):
                print(json.dumps({"close": window["close_time"], "rounds": window["rounds_done"],
                                  "planned_stop": window["planned_stop"],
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
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
