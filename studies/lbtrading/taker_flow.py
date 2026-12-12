"""Challenge 03's "small backtest": which side do takers buy, and in which kind of market?

The study samples Kalshi's public trade tape at random instants with keyless GETs and
measures three things:

1. the share of taker prints and contracts that buy YES, split by whether the market has
   a complementary YES book (another market of the same mutually exclusive event);
2. what takers pay across both books of a two-market event within the same few seconds:
   the two YES prices paid by YES buyers minus one is the margin locked by a maker who
   sold YES in both books;
3. the maker's result to settlement by taker side, before fees, with event-clustered
   uncertainty.

Nothing here places orders or needs credentials. Each sampled instant contributes the same
number of prints, so busy periods are under-represented; shares are therefore also given
weighted by each instant's print rate. Failed requests are recorded, not hidden.

    python studies/lbtrading/taker_flow.py fetch data/lbtrading/tape --hours 168
    python studies/lbtrading/taker_flow.py report data/lbtrading/tape
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPException, InvalidURL
import json
from math import fsum, isfinite
from pathlib import Path
import random
from statistics import median
import sys
import time
from typing import Callable, Iterable
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


KALSHI = "https://external-api.kalshi.com/trade-api/v2"
COMBO_PREFIX = "KXMVE"          # multivariate (combo) markets: one book per parlay, no complement listed
COMBO, COMPLEMENT, NO_COMPLEMENT, UNKNOWN = "combo", "complement_books", "no_complement", "unknown"
_TRADE_FIELDS = ("slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price", "trade_id")
_MARKET_FIELDS = ("ticker", "event_ticker", "status", "result", "settlement_value_dollars")
_EVENT_FIELDS = ("event_ticker", "series_ticker", "mutually_exclusive", "market_count")
_EVENT_COLUMNS = (*_EVENT_FIELDS, "count_source")


class FlowError(ValueError):
    pass


@dataclass(frozen=True)
class Print:
    slot: int            # sampled instant this print was read under
    seconds: float       # execution time, epoch seconds
    ticker: str
    yes: bool            # True when the taker bought YES
    contracts: float
    price: float         # YES price of the print, dollars


@dataclass(frozen=True)
class Market:
    event: str
    settlement: float | None     # YES settlement value in dollars once known


@dataclass(frozen=True)
class Event:
    series: str
    exclusive: bool
    markets: int


# ---------------------------------------------------------------- reading saved files

def read_prints(path: Path) -> list[Print]:
    prints = []
    for row in _rows(path, ("slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price")):
        try:
            side, contracts, price = row["taker_side"], float(row["count"]), float(row["yes_price"])
            executed = datetime.fromisoformat(row["created_time"].replace("Z", "+00:00")).timestamp()
            slot = int(row["slot_ts"])
        except ValueError as exc:
            raise FlowError("malformed trade row") from exc
        if side not in ("yes", "no") or not (isfinite(contracts) and contracts > 0 and 0 <= price <= 1) or not row["ticker"]:
            raise FlowError("trade row has an invalid side, size, price or ticker")
        prints.append(Print(slot, executed, row["ticker"], side == "yes", contracts, price))
    return prints


def read_markets(path: Path) -> dict[str, Market]:
    markets = {}
    for row in _rows(path, _MARKET_FIELDS):
        value = row["settlement_value_dollars"].strip()
        try:
            settlement = float(value) if value else None
        except ValueError as exc:
            raise FlowError("malformed settlement value") from exc
        if settlement is not None and not 0 <= settlement <= 1:
            raise FlowError("settlement value outside [0, 1]")
        markets[row["ticker"]] = Market(row["event_ticker"], settlement)
    return markets


def read_events(path: Path) -> dict[str, Event]:
    events = {}
    for row in _rows(path, _EVENT_FIELDS):
        if row["mutually_exclusive"] not in ("True", "False") or not row["market_count"].isdigit():
            raise FlowError("malformed event row")
        events[row["event_ticker"]] = Event(row["series_ticker"], row["mutually_exclusive"] == "True", int(row["market_count"]))
    return events


# ---------------------------------------------------------------- measurements

def structure(ticker: str, markets: dict[str, Market], events: dict[str, Event]) -> str:
    """Whether a taker can express the opposite view by buying YES in another book."""
    if ticker.startswith(COMBO_PREFIX):
        return COMBO
    market = markets.get(ticker)
    event = events.get(market.event) if market else None
    if event is None:
        return UNKNOWN
    return COMPLEMENT if event.exclusive and event.markets >= 2 else NO_COMPLEMENT


def slot_rates(prints: Iterable[Print]) -> dict[int, float]:
    """Prints per second around each sampled instant (at least one second of span)."""
    spans: dict[int, list[float]] = defaultdict(lambda: [float("inf"), float("-inf"), 0])
    for item in prints:
        span = spans[item.slot]
        span[0], span[1], span[2] = min(span[0], item.seconds), max(span[1], item.seconds), span[2] + 1
    return {slot: count / max(last - first, 1.0) for slot, (first, last, count) in spans.items()}


def side_shares(prints: Iterable[Print], label: Callable[[Print], str], rates: dict[int, float] | None = None) -> dict[str, dict]:
    """YES-taker share of prints and of contracts per label, plain and print-rate weighted."""
    totals: dict[str, list[float]] = defaultdict(lambda: [0.0] * 8)
    for item in prints:
        weight = rates[item.slot] if rates else 1.0
        row = totals[label(item)]
        row[0] += 1
        row[1] += item.yes
        row[2] += item.contracts
        row[3] += item.contracts * item.yes
        row[4] += weight
        row[5] += weight * item.yes
        row[6] += weight * item.contracts
        row[7] += weight * item.contracts * item.yes
    return {name: {"prints": int(row[0]), "contracts": row[2], "yes_share_prints": row[1] / row[0],
                   "yes_share_contracts": row[3] / row[2], "weighted_yes_share_prints": row[5] / row[4],
                   "weighted_yes_share_contracts": row[7] / row[6]}
            for name, row in sorted(totals.items())}


def pair_margins(prints: Iterable[Print], markets: dict[str, Market], events: dict[str, Event]) -> dict[str, list[float]]:
    """Margins visible across the two books of two-market exclusive events, in dollars.

    For every sampled instant and event, using size-weighted average print prices:

    ``yes_pair``  YES price paid in book A + YES price paid in book B - 1. What a maker who
                  sold YES in both books has locked, whatever the outcome.
    ``no_pair``   1 - (YES price sold in A + YES price sold in B): the same for a maker who
                  bought YES in both books from takers who bought NO.
    ``yes_over_no`` YES price paid in A minus the cost of the same exposure through NO in B
                  (one minus the YES price that NO buyers in B traded at). Positive means
                  the YES route was the dearer of two equivalent trades.
    """
    cells: dict[tuple[int, str], dict[str, dict[bool, list[float]]]] = defaultdict(lambda: defaultdict(lambda: {True: [0.0, 0.0], False: [0.0, 0.0]}))
    for item in prints:
        market = markets.get(item.ticker)
        event = events.get(market.event) if market else None
        if event is None or not event.exclusive or event.markets != 2 or item.ticker.startswith(COMBO_PREFIX):
            continue
        cell = cells[(item.slot, market.event)][item.ticker][item.yes]
        cell[0] += item.contracts * item.price
        cell[1] += item.contracts
    result: dict[str, list[float]] = {"yes_pair": [], "no_pair": [], "yes_over_no": []}
    for books in cells.values():
        if len(books) != 2:
            continue
        (first, second) = books.values()
        price = lambda book, yes: book[yes][0] / book[yes][1] if book[yes][1] else None  # noqa: E731
        if price(first, True) is not None and price(second, True) is not None:
            result["yes_pair"].append(price(first, True) + price(second, True) - 1.0)
        if price(first, False) is not None and price(second, False) is not None:
            result["no_pair"].append(1.0 - price(first, False) - price(second, False))
        for bought, other in ((first, second), (second, first)):
            if price(bought, True) is not None and price(other, False) is not None:
                result["yes_over_no"].append(price(bought, True) - (1.0 - price(other, False)))
    return result


def settlement_edge(prints: Iterable[Print], markets: dict[str, Market], label: Callable[[Print], str],
                    resamples: int = 1000, seed: int = 0) -> dict[str, dict]:
    """Maker result to settlement per contract, before fees, by label and taker side.

    A YES buyer pays ``price`` for something that settles at ``settlement``, so the maker
    keeps ``price - settlement``; against a NO buyer the maker keeps ``settlement - price``.
    Outcomes inside one event are not independent, so the interval resamples whole events.
    """
    groups: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for item in prints:
        market = markets.get(item.ticker)
        if market is None or market.settlement is None:
            continue
        edge = item.price - market.settlement if item.yes else market.settlement - item.price
        cell = groups[(label(item), "yes_taker" if item.yes else "no_taker")][market.event]
        cell[0] += item.contracts * edge
        cell[1] += item.contracts
    rng = random.Random(seed)
    result: dict[str, dict] = defaultdict(dict)
    for (name, side), by_event in sorted(groups.items()):
        cells = list(by_event.values())
        contracts = fsum(cell[1] for cell in cells)
        draws = []
        for _ in range(resamples):
            picked = rng.choices(cells, k=len(cells))
            draws.append(fsum(cell[0] for cell in picked) / fsum(cell[1] for cell in picked))
        draws.sort()
        result[name][side] = {
            "events": len(cells), "contracts": contracts, "edge_per_contract": fsum(cell[0] for cell in cells) / contracts,
            "low": draws[int(0.025 * (resamples - 1))] if draws else None,
            "high": draws[int(0.975 * (resamples - 1))] if draws else None,
        }
    return dict(result)


def report(directory: Path, resamples: int = 1000) -> dict:
    directory = Path(directory)
    prints = read_prints(directory / "trades.csv")
    markets = read_markets(directory / "markets.csv")
    events = read_events(directory / "events.csv")
    rates = slot_rates(prints)
    kind = lambda item: structure(item.ticker, markets, events)  # noqa: E731
    series = lambda item: item.ticker.split("-")[0]              # noqa: E731
    margins = pair_margins(prints, markets, events)
    by_series = side_shares([item for item in prints if not item.ticker.startswith(COMBO_PREFIX)], series, rates)
    two_books = lambda item: "two_markets" if events[markets[item.ticker].event].markets == 2 else "three_or_more"  # noqa: E731
    busiest = sorted(by_series.items(), key=lambda pair: -pair[1]["prints"])[:40]
    return {
        "prints": len(prints),
        "sampled_instants": len(rates),
        "median_prints_per_second": median(rates.values()),
        "all": side_shares(prints, lambda item: "all", rates)["all"],
        "by_structure": side_shares(prints, kind, rates),
        "complement_by_event_size": side_shares([item for item in prints if kind(item) == COMPLEMENT], two_books, rates),
        "by_series": {name: {**row, "structure": _series_structure(name, markets, events)} for name, row in busiest},
        "pair_margins": {name: {"pairs": len(values), "median": median(values) if values else None,
                                "mean": fsum(values) / len(values) if values else None,
                                "share_positive": sum(value > 0 for value in values) / len(values) if values else None}
                         for name, values in margins.items()},
        "settlement_edge": settlement_edge(prints, markets, kind, resamples=resamples),
    }


def _series_structure(series: str, markets: dict[str, Market], events: dict[str, Event]) -> str:
    kinds = {structure(ticker, markets, events) for ticker in markets if ticker.split("-")[0] == series}
    return next(iter(kinds)) if len(kinds) == 1 else "mixed" if kinds else UNKNOWN


def _rows(path: Path, required: tuple[str, ...]) -> Iterable[dict]:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None or any(name not in reader.fieldnames for name in required):
            raise FlowError(f"{Path(path).name} lacks the expected columns")
        yield from reader


# ---------------------------------------------------------------- public sampling

class PublicReader:
    """Keyless GETs that stay inside the rate budget the venue reports in its headers."""

    def __init__(self, base: str = KALSHI, opener: Callable = urlopen, sleep: Callable[[float], None] = time.sleep,
                 timeout: float = 40, tries: int = 6):
        self.base, self.opener, self.sleep, self.timeout, self.tries = base, opener, sleep, timeout, tries

    def get(self, path: str, params: dict | None = None) -> dict:
        query = urlencode({name: value for name, value in (params or {}).items() if value is not None})
        request = Request(f"{self.base}{path}{'?' + query if query else ''}", headers={"Accept": "application/json", "User-Agent": "tape-study/1"})
        for attempt in range(self.tries):
            try:
                with self.opener(request, timeout=self.timeout) as response:
                    payload = json.loads(response.read())
                    self._pace(response.headers)
                    return payload
            except HTTPError as exc:
                code, reset = exc.code, _header(exc.headers, "x-ratelimit-reset", 3.0)
                exc.close()     # the error object owns the response body
                if code == 429:
                    self.sleep(min(reset + 0.5, 30.0))
                elif code >= 500:
                    self.sleep(2.0 + attempt)
                else:
                    raise FlowError(f"request refused with status {code}") from None
            except InvalidURL:
                raise       # the request itself is malformed; asking again cannot help
            except (OSError, HTTPException, ValueError):
                # No answer, an answer cut off while it was read (a reset, an incomplete body), or one that is not JSON.
                self.sleep(2.0 + attempt)
        raise FlowError("request kept failing")

    def _pace(self, headers) -> None:
        remaining, cost = _header(headers, "x-ratelimit-remaining", None), _header(headers, "x-ratelimit-cost", None)
        if remaining is not None and cost is not None and remaining < 2 * cost:
            self.sleep(min(_header(headers, "x-ratelimit-reset", 3.0) + 0.3, 30.0))
        else:
            self.sleep(0.25)


def sample_tape(reader, directory: Path, hours: int = 168, per_hour: int = 2, seed: int = 0, now: int | None = None) -> dict:
    """Read the 1,000 prints before each of ``per_hour`` random instants in each past hour."""
    if hours < 1 or per_hour < 1:
        raise FlowError("hours and per_hour must be positive")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    now = int(time.time()) if now is None else int(now)
    rng = random.Random(seed)
    slots = [now - hour * 3600 - rng.randrange(60, 3600) for hour in range(hours) for _ in range(per_hour)]
    seen: set[str] = set()
    failures = []
    with open(directory / "trades.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(_TRADE_FIELDS)
        for slot in slots:
            try:
                trades = reader.get("/markets/trades", {"limit": 1000, "max_ts": slot}).get("trades", [])
                rows = [(slot, trade["created_time"], trade["ticker"], trade.get("taker_outcome_side") or trade.get("taker_side"),
                         trade["count_fp"], trade["yes_price_dollars"], trade["trade_id"]) for trade in trades]
            except (FlowError, KeyError, TypeError, AttributeError) as exc:
                failures.append({"slot_ts": slot, "error": type(exc).__name__})
                continue
            for row in rows:
                if row[-1] not in seen:
                    seen.add(row[-1])
                    writer.writerow(row)
    meta = {"sampled_at": now, "hours": hours, "per_hour": per_hour, "seed": seed, "slots": len(slots), "rows": len(seen), "failures": failures}
    (directory / "sample_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def lookup_markets(reader, directory: Path, batch: int = 50) -> dict:
    """Event, status and settlement value for every sampled non-combo ticker."""
    directory = Path(directory)
    tickers = sorted({row["ticker"] for row in _rows(directory / "trades.csv", ("ticker",)) if not row["ticker"].startswith(COMBO_PREFIX)})
    failures = []
    with open(directory / "markets.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(_MARKET_FIELDS)
        for start in range(0, len(tickers), batch):
            chunk = tickers[start:start + batch]
            try:
                found = reader.get("/markets", {"tickers": ",".join(chunk), "limit": 1000}).get("markets", [])
                rows = [[market.get(name) if market.get(name) is not None else "" for name in _MARKET_FIELDS] for market in found]
            except (FlowError, TypeError, AttributeError) as exc:
                failures.append({"first": chunk[0], "count": len(chunk), "error": type(exc).__name__})
                continue
            writer.writerows(rows)
    return {"tickers": len(tickers), "failures": failures}


def lookup_events(reader, directory: Path, min_prints: int = 50, max_pages: int = 12, since: int | None = None,
                  nest_up_to: int = 12) -> dict:
    """Exclusivity flag and market count for the sampled events of every busy series.

    Each series is probed with three events first. If those list at most ``nest_up_to``
    markets each, every event is read with its markets and counted exactly
    (``count_source`` "event"). Otherwise a page of nested markets runs to tens of
    megabytes, so events are read without them and given the largest count seen in the
    probe (``count_source`` "series_probe"). Such counts are far above two, which is all
    the measurements ask of them.
    """
    directory = Path(directory)
    event_of = {row["ticker"]: row["event_ticker"] for row in _rows(directory / "markets.csv", _MARKET_FIELDS)}
    prints_by_series: dict[str, int] = defaultdict(int)
    wanted: dict[str, set[str]] = defaultdict(set)
    for row in _rows(directory / "trades.csv", ("ticker",)):
        event = event_of.get(row["ticker"])
        if event:
            series = row["ticker"].split("-")[0]
            prints_by_series[series] += 1
            wanted[series].add(event)
    failures, missing = [], {}
    with open(directory / "events.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(_EVENT_COLUMNS)
        for series, count in sorted(prints_by_series.items(), key=lambda pair: -pair[1]):
            if count < min_prints:
                continue
            cursor, left = None, set(wanted[series])
            try:
                query = {"series_ticker": series, "min_close_ts": since}
                probe = reader.get("/events", {**query, "with_nested_markets": "true", "limit": 3}).get("events", [])
                largest = max((len(event.get("markets") or []) for event in probe), default=0)
                nested = largest <= nest_up_to
                for _ in range(max_pages):
                    page = reader.get("/events", {**query, "with_nested_markets": "true" if nested else "false", "limit": 200, "cursor": cursor})
                    rows = [(event["event_ticker"], event.get("series_ticker", series), bool(event["mutually_exclusive"]),
                             len(event.get("markets") or []) if nested else largest, "event" if nested else "series_probe")
                            for event in page.get("events", [])]
                    for row in rows:
                        if row[0] in left:
                            left.discard(row[0])
                            writer.writerow(row)
                    cursor = page.get("cursor")
                    if not left or not cursor or not rows:
                        break
            except (FlowError, KeyError, TypeError, AttributeError) as exc:
                failures.append({"series": series, "error": type(exc).__name__})
            if left:
                missing[series] = len(left)
    return {"series": sum(count >= min_prints for count in prints_by_series.values()), "failures": failures, "events_not_found": missing}


def _header(headers, name: str, default):
    try:
        return float(headers.get(name))
    except (TypeError, ValueError, AttributeError):
        return default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sample Kalshi's public tape and measure which side takers buy.")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="sample the tape, then look up markets and events (keyless GETs)")
    fetch.add_argument("directory", type=Path)
    fetch.add_argument("--hours", type=int, default=168)
    fetch.add_argument("--per-hour", type=int, default=2)
    fetch.add_argument("--seed", type=int, default=0)
    show = commands.add_parser("report", help="summarize a saved sample")
    show.add_argument("directory", type=Path)
    show.add_argument("--resamples", type=int, default=1000)
    args = parser.parse_args(argv)
    if args.command == "fetch":
        reader = PublicReader()
        meta = sample_tape(reader, args.directory, hours=args.hours, per_hour=args.per_hour, seed=args.seed)
        lookups = {"markets": lookup_markets(reader, args.directory),
                   "events": lookup_events(reader, args.directory, since=meta["sampled_at"] - (args.hours + 24) * 3600)}
        (args.directory / "lookup_meta.json").write_text(json.dumps(lookups, indent=1), encoding="utf-8")
        print(json.dumps({"sample": {**meta, "failures": len(meta["failures"])}, **lookups}, indent=1))
    else:
        print(json.dumps(report(args.directory, resamples=args.resamples), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
