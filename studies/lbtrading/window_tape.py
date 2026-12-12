"""Challenge 01 against the public tape: are averaged contracts decided earlier?

Kalshi lists both contracts of the challenge as 15-minute series. Its crypto series
compare 60-second averages of an index before the start and before the end of the
window; its metal, energy, currency, rate and equity-index series compare two point
fixings. Under the Gaussian model the share of contracts whose fair value is still
inside ``[low, high]`` with a given time left needs no volatility
(``window_binary.share_inside``), so it can be set against prices paid on the tape with
nothing fitted.

The fixing convention is read from each series' rule text and accepted only when the
text matches a phrase that was read and recorded here. Anything else is left out and
listed. Prints are a selected sample (only markets that traded in a band appear) and the
two groups differ in assets as well as in fixing, so this is a consistency check, not a
calibration.

    python studies/lbtrading/window_tape.py fetch data/lbtrading/tape
    python studies/lbtrading/window_tape.py report data/lbtrading/tape

``fetch`` needs the ``trades.csv`` written by ``taker_flow.py fetch`` and makes one
keyless GET per 15-minute series.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import datetime
import json
from pathlib import Path
import random
import re
from statistics import median
import sys
from typing import Iterable
from zoneinfo import ZoneInfo

from taker_flow import FlowError, Print, PublicReader, read_prints
from window_binary import share_inside


AVERAGE, POINT = "average", "point"
SUFFIX = "15M"
_EASTERN = ZoneInfo("America/New_York")
_MONTHS = {name: number for number, name in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
_STAMP = re.compile(r"^(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})$")
_FIXING_FIELDS = ("series", "kind", "ticker", "rule")
_YES = r", then the market resolves to Yes\.$"
# Rule phrases as read on 2026-12-10. A series whose text matches none of them is not used.
_AVERAGE_RULE = re.compile(r"^If the simple average of the sixty seconds of .+ before .+ is at least "
                           r"the simple average of the sixty seconds of .+ before .+" + _YES)
_POINT_RULES = (
    re.compile(r"^If the close price of the 1-minute candlestick for .+ at .+ is at least .+" + _YES),
    re.compile(r"^If the close yield \(%\) of the 1-minute Pyth candlestick for .+ ending at .+ is at least .+" + _YES),
    re.compile(r"^If the value of the .+ exchange rate is at least the value of the .+ exchange rate "
               r"as published by Pyth Network at .+" + _YES),
    re.compile(r"^If the value of the S&P 500 index, as calculated by S&P Dow Jones Indices, on .+ is at least "
               r"the close price of the 1-minute candlestick for the S&P 500 at .+" + _YES),
)


class WindowTapeError(ValueError):
    pass


def fixing_kind(rule: str) -> str | None:
    """``"average"``, ``"point"`` or ``None`` when the rule text matches no recorded phrase."""
    text = " ".join(rule.split())
    if _AVERAGE_RULE.match(text):
        return AVERAGE
    if "average" not in text.lower() and any(pattern.match(text) for pattern in _POINT_RULES):
        return POINT
    return None


def window_close(ticker: str) -> float:
    """Epoch seconds at which the market's window ends; the ticker carries US/Eastern time.

    The repeated hour when clocks go back is read as its first occurrence, so prints from
    the second fall outside every band and are dropped.
    """
    parts = ticker.split("-")
    found = _STAMP.match(parts[1]) if len(parts) >= 2 else None
    if not found or found[2] not in _MONTHS:
        raise WindowTapeError(f"no window time in ticker {ticker!r}")
    try:
        local = datetime(2000 + int(found[1]), _MONTHS[found[2]], int(found[3]), int(found[4]), int(found[5]), tzinfo=_EASTERN)
    except ValueError as exc:
        raise WindowTapeError(f"impossible window time in ticker {ticker!r}") from exc
    return local.timestamp()


def late_shares(prints: Iterable[Print], kinds: dict[str, str], low: float = 0.10, high: float = 0.90,
                bands: tuple[tuple[float, float], ...] = ((120.0, 60.0), (60.0, 30.0), (30.0, 0.0)),
                window: float = 900.0, average: float = 60.0, resamples: int = 1000, seed: int = 0) -> list[dict]:
    """Share of markets still priced inside ``[low, high]`` late in the window, by fixing kind.

    Each market counts once per band ``(from, to]`` seconds left, at the median price of its
    prints there. ``model_share`` is the model's figure for the market's own fixing at the
    median time left of those prints, and ``other_model_share`` the figure for the other
    fixing at the same times. Markets of one clock window move together, so the interval
    for the difference resamples whole windows.
    """
    if not 0 < low < high < 1 or any(not 0 <= band[1] < band[0] <= window for band in bands):
        raise WindowTapeError("bounds must satisfy 0 < low < high < 1 and bands must lie inside the window")
    cells: dict[tuple[float, float], dict[tuple[float, str], list[tuple[float, float]]]] = {band: defaultdict(list) for band in bands}
    kind_of: dict[str, str] = {}
    for item in prints:
        kind = kinds.get(item.ticker.split("-")[0])
        if kind not in (AVERAGE, POINT):
            continue
        close = window_close(item.ticker)
        left = close - item.seconds
        for band in bands:
            if band[1] < left <= band[0]:
                cells[band][(close, item.ticker)].append((item.price, left))
                kind_of[item.ticker] = kind
    rng = random.Random(seed)
    result = []
    for band in bands:
        by_window: dict[float, dict[str, list[int]]] = defaultdict(lambda: {AVERAGE: [0, 0], POINT: [0, 0]})
        model = {AVERAGE: [], POINT: []}
        for (close, ticker), values in cells[band].items():
            kind = kind_of[ticker]
            price, left = median(value[0] for value in values), median(value[1] for value in values)
            tally = by_window[close][kind]
            tally[0] += low <= price <= high
            tally[1] += 1
            shares = (share_inside(low, high, window - left, window, average), share_inside(low, high, window - left, window))
            model[kind].append(shares if kind == AVERAGE else shares[::-1])
        row: dict = {"seconds_left": list(band)}
        for kind in (AVERAGE, POINT):
            inside, markets = (sum(tally[kind][index] for tally in by_window.values()) for index in (0, 1))
            row[kind] = {"markets": markets, "inside": inside, "share": inside / markets if markets else None,
                         "model_share": sum(own for own, _ in model[kind]) / markets if markets else None,
                         "other_model_share": sum(other for _, other in model[kind]) / markets if markets else None}
        row["point_minus_average"] = _difference(list(by_window.values()), resamples, rng)
        result.append(row)
    return result


def _difference(windows: list[dict[str, list[int]]], resamples: int, rng: random.Random) -> dict:
    def gap(sample: list[dict[str, list[int]]]) -> float | None:
        totals = {kind: [sum(tally[kind][index] for tally in sample) for index in (0, 1)] for kind in (AVERAGE, POINT)}
        if not totals[AVERAGE][1] or not totals[POINT][1]:
            return None
        return totals[POINT][0] / totals[POINT][1] - totals[AVERAGE][0] / totals[AVERAGE][1]

    observed, draws = gap(windows), []
    if observed is not None:
        draws = sorted(value for value in (gap(rng.choices(windows, k=len(windows))) for _ in range(resamples)) if value is not None)
    return {"difference": observed, "windows": len(windows),
            "low": draws[int(0.025 * (len(draws) - 1))] if draws else None,
            "high": draws[int(0.975 * (len(draws) - 1))] if draws else None}


def read_fixings(path: Path) -> dict[str, str]:
    """Series -> fixing kind, for the series whose rule text was recognised."""
    kinds = {}
    for row in _rows(path, _FIXING_FIELDS):
        if row["kind"] not in (AVERAGE, POINT, ""):
            raise WindowTapeError("fixings file has an unknown kind")
        if row["kind"]:
            kinds[row["series"]] = row["kind"]
    return kinds


def lookup_fixings(reader, directory: Path) -> dict:
    """Read one market's rule text for every sampled 15-minute series and record its kind."""
    directory = Path(directory)
    first: dict[str, str] = {}
    for row in _rows(directory / "trades.csv", ("ticker",)):
        series = row["ticker"].split("-")[0]
        if series.endswith(SUFFIX):
            first.setdefault(series, row["ticker"])
    failures, unrecognised = [], []
    with open(directory / "fixings.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(_FIXING_FIELDS)
        for series, ticker in sorted(first.items()):
            try:
                rule = " ".join(reader.get(f"/markets/{ticker}")["market"]["rules_primary"].split())
            except (FlowError, KeyError, TypeError, AttributeError) as exc:
                failures.append({"series": series, "error": type(exc).__name__})
                continue
            kind = fixing_kind(rule)
            if kind is None:
                unrecognised.append(series)
            writer.writerow((series, kind or "", ticker, rule))
    return {"series": len(first), "unrecognised": unrecognised, "failures": failures}


def report(directory: Path, low: float = 0.10, high: float = 0.90, resamples: int = 1000) -> dict:
    directory = Path(directory)
    kinds = read_fixings(directory / "fixings.csv")
    bands = late_shares(read_prints(directory / "trades.csv"), kinds, low=low, high=high, resamples=resamples)
    return {"bounds": [low, high],
            "series": {kind: sorted(name for name, value in kinds.items() if value == kind) for kind in (AVERAGE, POINT)},
            "bands": bands}


def _rows(path: Path, required: tuple[str, ...]) -> Iterable[dict]:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None or any(name not in reader.fieldnames for name in required):
            raise WindowTapeError(f"{Path(path).name} lacks the expected columns")
        yield from reader


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare late-window prices of averaged and point-fixed 15-minute contracts.")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="read each sampled 15-minute series' rule text (keyless GETs)")
    fetch.add_argument("directory", type=Path)
    show = commands.add_parser("report", help="summarize a saved sample")
    show.add_argument("directory", type=Path)
    show.add_argument("--low", type=float, default=0.10)
    show.add_argument("--high", type=float, default=0.90)
    show.add_argument("--resamples", type=int, default=1000)
    args = parser.parse_args(argv)
    if args.command == "fetch":
        print(json.dumps(lookup_fixings(PublicReader(), args.directory), indent=1))
    else:
        print(json.dumps(report(args.directory, low=args.low, high=args.high, resamples=args.resamples), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
