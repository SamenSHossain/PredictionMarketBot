"""Micro round trips: a resting exit a fixed distance away from every maker fill.

Reported to us second-hand, with no published source found: the firm trades each market
in small round trips. A resting buy fills at some price; a sell limit for the same size is
rested a set distance (the threshold) above it; when that fills the pair has earned the
threshold. The mirror image starts with a sale. On Kalshi a YES sale at ``a`` is the same
order as a NO bid at ``1 - a``, so both legs are resting bids and a completed trip holds a
YES and a NO contract that pay one dollar together.

The arithmetic answers what the threshold has to clear:

* ``pair_net``: what a completed pair keeps after both maker fees;
* ``no_edge_completion``: the completion rate at which trips that are left to settle earn
  nothing, ``b / (b + threshold)``: 98% at even odds for a one-cent threshold. A fair
  price is a martingale that ends at 0 or 1, and it reaches the exit exactly that often
  when it moves continuously. A price that jumps past the exit reaches it less often,
  ``b / (b + threshold + mean overshoot)``;
* ``trip_value``: with an entry ``e`` below fair and takers who pay ``h`` above fair, the
  expected result is ``e + h * P(exit reached)``. The exit order adds the second edge. It
  does not hedge the wait, and a wider threshold only lowers the chance of collecting it;
* ``break_even_completion`` and ``required_completion``: the completion rate needed when
  failed trips lose a set amount, to break even or to earn a set amount per contract;
* ``exit_order``: the exit as a rule. The threshold is a floor under a fair-value quote,
  and the floor is given up once fair value has moved far enough against the position.

The measurements run on complete public tapes of settled 15-minute markets (``fetch``
reads every print of each sampled market, keyless GETs only; with ``--listed`` it draws
only windows in which the series had a market, for series that trade on weekdays):

1. ``maker_account`` treats all maker fills of a market as one account and offsets each
   fill against the most recent open contracts of the other direction, the way a round-trip
   trader pairs. That splits the making side's result into the margin of its round trips
   and the settlement of what was never paired. It needs no assumption about queue
   position: it is what resting orders as a group received.
2. ``replay`` takes every maker fill as an entry and values it at the last traded price
   1, 5 and 30 seconds later and at settlement, first with no exit (rule ``hold``) and
   then with an exit resting at each threshold; the difference between the two on the
   same contracts is what the exit added or took. The exit fills under a family of queue
   assumptions: ``touch`` (first in its queue: every contract traded at its price or
   better fills it), ``queue_N`` (N contracts ahead: it fills from what trades at its
   price beyond N, plus everything that trades through its price) and ``through`` (last
   in an endless queue: only trades through its price fill it). Contracts ahead that are
   cancelled get no credit. One hypothetical order at a time: exits do not compete.
3. ``crossings`` looks at the first print that reaches each exit price: how often it had
   already moved beyond the price, and by how much. A resting exit sells at its own price
   what the market was by then paying more for, so the overshoot is what the order gives
   away, and it is the jump size the no-edge completion rate has to be corrected for.
4. ``depth`` reads the public order book of the open market of each series a few times, to
   say how many contracts a new order at the best price would stand behind; ``report``
   summarises the saved books by price band.

Open contracts are valued at the last print. ``--marks sides`` values them at the midpoint
of the last print in which takers bought and the last in which they sold, as a check on
how much of a result is the half spread between the two.

None of this says what a new, small maker would earn. The entries are fills that went to
whoever was first in each queue, and the fill rules bound the exit only.

    python studies/lbtrading/round_trips.py terms
    python studies/lbtrading/round_trips.py fetch data/lbtrading/trips --plan KXBTC15M=2,KXETH15M=24,KXSOL15M=24
    python studies/lbtrading/round_trips.py fetch data/lbtrading/trips_other --plan KXGOLD15M=12,KXEURUSD15M=20 --listed
    python studies/lbtrading/round_trips.py report data/lbtrading/trips
    python studies/lbtrading/round_trips.py depth data/lbtrading/trips --series KXBTC15M,KXETH15M,KXSOL15M
"""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
import csv
from dataclasses import dataclass
from datetime import datetime
import json
from math import ceil, floor, fsum, isfinite
from pathlib import Path
import random
from statistics import median, quantiles
import sys
import time
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from taker_flow import FlowError, Print, PublicReader, read_prints


PRICE_UNITS = 10_000        # prices are published to four decimals of a dollar
SIZE_UNITS = 100            # sizes are published to two decimals of a contract
WINDOW = 900                # seconds between the clock times these markets close at
THROUGH, TOUCH, HOLD = "through", "touch", "hold"     # exit fill rules, and no exit at all
MARK_LAST, MARK_SIDES = "last", "sides"     # open contracts valued at the last print, or between the last buy and sale
BOUGHT, SOLD = "bought", "sold"
MIDDLE, TAIL = "middle", "tail"             # entry between 10 and 90 cents (one-cent grid), or outside
EARLY, LATE, LAST = "over_300", "60_to_300", "under_60"     # seconds left when the entry filled
HORIZONS = (1.0, 5.0, 30.0)                 # seconds after the exit was placed
QUEUES = (10.0, 100.0, 1000.0)              # contracts assumed ahead of the exit at its price
LEAST_WINDOWS = 10                          # fewer clock windows than this get no interval
MAKER_RATES = {"quadratic": 0.0, "quadratic_with_maker_fees": 0.0175, "quadratic_with_combo_maker_fees": 0.035}
_EASTERN = ZoneInfo("America/New_York")
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_TRADE_FIELDS = ("slot_ts", "created_time", "ticker", "taker_side", "count", "yes_price", "trade_id")
_WINDOW_FIELDS = ("ticker", "series", "close_ts", "open_time", "close_time", "result", "settlement_value_dollars", "prints", "pages")
_DEPTH_FIELDS = ("observed_ts", "ticker", "series", "seconds_left", "yes_bid", "bid_size", "yes_ask", "ask_size", "bid_size_2c", "ask_size_2c")


class TripError(ValueError):
    pass


# ---------------------------------------------------------------- arithmetic

def maker_fee(price: float, rate: float) -> float:
    """Kalshi's maker fee per contract in dollars before rounding: ``rate * p * (1 - p)``."""
    _require(isfinite(price) and 0 <= price <= 1 and isfinite(rate) and rate >= 0, "price must lie in [0, 1] and the rate must not be negative")
    return rate * price * (1 - price)


def charged_fee(raw: float, quantum: float = 0.0) -> float:
    """A fill's fee rounded up to a whole number of ``quantum`` dollars (0 leaves it unrounded).

    The package bills each fill's maker fee rounded up to $0.0001 (ADR-025); a cent quantum
    is the conservative stress. A tolerance of a billionth of a quantum keeps a fee that is
    a whole number of quanta from being raised one quantum by binary rounding.
    """
    _require(isfinite(raw) and raw >= 0 and isfinite(quantum) and quantum >= 0, "a fee and its quantum must not be negative")
    return ceil(raw / quantum - 1e-9) * quantum if quantum and raw else raw


def pair_net(buy: float, sell: float, rate: float = 0.0) -> float:
    """What one completed round trip keeps per contract: the price gap minus both maker fees."""
    return sell - buy - maker_fee(buy, rate) - maker_fee(sell, rate)


def smallest_threshold(buy: float, rate: float, tick: float = 0.01, keep: float = 0.0) -> float | None:
    """Fewest whole ticks above ``buy`` at which a completed pair keeps more than ``keep`` after fees."""
    _require(isfinite(tick) and tick > 0 and isfinite(keep) and keep >= 0, "tick must be positive and keep must not be negative")
    steps = 1
    while buy + steps * tick < 1 - 1e-12:
        if pair_net(buy, buy + steps * tick, rate) > keep + 1e-12:
            return steps * tick
        steps += 1
    return None


def no_edge_completion(entry: float, threshold: float, bought: bool = True, overshoot: float = 0.0) -> float:
    """Chance that a fairly priced contract reaches the exit before it settles.

    A fair price is a martingale that ends at 0 or 1. Stopped when it first reaches the
    exit, it is worth what it was at the start, so from ``entry`` it reaches
    ``entry + threshold`` with probability ``entry / (entry + threshold + overshoot)``,
    where ``overshoot`` is how far beyond the exit it stands on average when it gets
    there: nothing for a price that moves continuously. After a sale the price has to
    fall, and ``entry`` is replaced by ``1 - entry``.

    Without an overshoot this is also the break-even rate of any rule that earns the
    threshold on completed trips and lets the rest settle, so a high completion rate is
    not evidence of an edge by itself.
    """
    _require(isfinite(entry) and 0 < entry < 1 and isfinite(threshold) and threshold > 0 and isfinite(overshoot) and overshoot >= 0,
             "entry must lie inside (0, 1), the threshold must be positive and the overshoot not negative")
    room = entry if bought else 1 - entry
    _require(room + threshold < 1 - 1e-12, "the exit price must stay inside (0, 1)")
    return room / (room + threshold + overshoot)


def trip_value(fair: float, entry_edge: float, exit_edge: float, threshold: float) -> tuple[float, float]:
    """(chance the exit fills, expected result per contract) for a buy at ``fair - entry_edge``.

    The exit rests at ``fair - entry_edge + threshold`` and fills once fair value has risen
    to within ``exit_edge`` of it (takers pay that much above fair). Otherwise the contract
    is held and settles. With a fair value that is a continuous martingale ending at 0 or 1

        P = fair / (fair + threshold - entry_edge - exit_edge)   (1 when that is not above fair)
        expected result = entry_edge + exit_edge * P             (the threshold when P = 1)

    Fills in this model carry no news about the next move; real fills do, which lowers both.
    """
    _require(all(isfinite(v) for v in (fair, entry_edge, exit_edge, threshold)) and 0 < fair < 1 and entry_edge >= 0
             and exit_edge >= 0 and threshold > 0 and entry_edge < fair, "fair must lie inside (0, 1), edges must not be negative")
    level = fair + threshold - entry_edge - exit_edge       # fair value at which the exit fills
    _require(level < 1, "the exit must be reachable below 1")
    if level <= fair:
        return 1.0, threshold
    completion = fair / level
    return completion, entry_edge + exit_edge * completion


def break_even_completion(threshold: float, loss: float, cost: float = 0.0) -> float:
    """Completion rate at which trips that earn ``threshold`` or lose ``loss`` pay for ``cost`` each."""
    _require(all(isfinite(v) for v in (threshold, loss, cost)) and threshold > 0 and loss >= 0 and cost >= 0,
             "threshold must be positive; loss and cost must not be negative")
    return min(1.0, (loss + cost) / (threshold + loss))


def required_completion(threshold: float, loss: float, per_contract: float = 0.0, settles: bool = False) -> float | None:
    """Completion rate at which trips earn ``per_contract`` on every contract traded, or None when none does.

    A completed trip earns ``threshold`` on two fills. A failed one loses ``loss``: on two
    fills when it is traded out, on one when the contract is left to settle (``settles``),
    because settlement is not a trade. With ``per_contract`` zero both cases give
    ``loss / (threshold + loss)``.
    """
    _require(all(isfinite(v) for v in (threshold, loss, per_contract)) and threshold > 0 and loss >= 0 and per_contract >= 0,
             "threshold must be positive; loss and the target must not be negative")
    if settles:
        if threshold + loss - per_contract <= 0:
            return None
        completion = (loss + per_contract) / (threshold + loss - per_contract)
    else:
        completion = (loss + 2 * per_contract) / (threshold + loss)
    return completion if completion <= 1 + 1e-12 else None


def exit_order(entry: float, bought: bool, threshold: float, fair: float | None = None, edge: float = 0.0, tick: float = 0.01,
               release: float | None = None) -> dict | None:
    """The resting exit for a fill at ``entry``, as a rule and as the order Kalshi takes.

    After a buy the exit is a YES sale at ``entry + threshold``, and never below
    ``fair + edge`` when a fair value is known: the threshold is a floor under the price a
    fresh quote would ask, not a target. With ``release``, a fair value more than that far
    below the entry gives the floor up: the exit follows ``fair + edge`` and books a loss.
    After a sale everything is mirrored. Prices round away from the entry side to ``tick``.

    Returns the YES price, the order that expresses it (a YES sale at ``x`` is a NO bid at
    ``1 - x``), and which part of the rule set the price; None when no price inside (0, 1)
    is left, in which case the contract is held to settlement.
    """
    _require(all(isfinite(v) for v in (entry, threshold, edge, tick)) and 0 < entry < 1 and threshold > 0 and edge >= 0 and 0 < tick < 1,
             "entry must lie inside (0, 1); threshold and tick must be positive and the edge not negative")
    _require(fair is None or (isfinite(fair) and 0 <= fair <= 1), "fair value must lie in [0, 1]")
    _require(release is None or (fair is not None and isfinite(release) and release >= 0), "release needs a fair value and must not be negative")
    sign = 1 if bought else -1
    floor_price = entry + sign * threshold
    quote = None if fair is None else fair + sign * edge
    released = release is not None and sign * (entry - fair) > release + 1e-12
    if released or (quote is not None and sign * (quote - floor_price) > 1e-12):
        price, basis = quote, "released" if released else "fair"
    else:
        price, basis = floor_price, "threshold"
    steps = ceil(price / tick - 1e-9) if bought else floor(price / tick + 1e-9)
    yes_price = round(steps * tick, 10)
    if not tick - 1e-12 <= yes_price <= 1 - tick + 1e-12:
        return None
    side, limit = ("no", round(1 - yes_price, 10)) if bought else ("yes", yes_price)
    return {"yes_price": yes_price, "bid_side": side, "bid_price": limit, "basis": basis, "locks": round(sign * (yes_price - entry), 10)}


def terms() -> dict:
    """The arithmetic as a table: fees against thresholds, and no-edge completion rates."""
    prices = (0.1, 0.3, 0.5, 0.7, 0.9)
    return {
        "pair_net_cents": {kind: {f"{threshold:.2f}": {f"{price:.2f}": round(100 * pair_net(price, price + threshold, rate), 4)
                                                       for price in prices if price + threshold < 1}
                                  for threshold in (0.01, 0.02)}
                           for kind, rate in MAKER_RATES.items()},
        "no_edge_completion": {f"{threshold:.2f}": {f"{price:.2f}": round(no_edge_completion(price, threshold), 4) for price in prices}
                               for threshold in (0.01, 0.02, 0.05)},
        "break_even_completion": {f"lose_{loss:.2f}": round(break_even_completion(0.01, loss), 4) for loss in (0.02, 0.05, 0.10, 0.50)},
        # One-cent trips that must earn the firm's published 0.31 cents per contract traded.
        "completion_for_0.31_cents": {"traded_out": {f"lose_{loss:.2f}": round(required_completion(0.01, loss, 0.0031), 4)
                                                     for loss in (0.02, 0.05, 0.10)},
                                      "settles_from_0.50": round(required_completion(0.01, 0.50, 0.0031, settles=True), 4)},
    }


# ---------------------------------------------------------------- saved files

@dataclass(frozen=True)
class Window:
    series: str
    close: float            # epoch seconds at which the market closed
    settlement: float       # YES settlement value in dollars


def read_windows(path: Path) -> dict[str, Window]:
    """Ticker -> market, for the markets whose whole tape was saved."""
    windows = {}
    for row in _rows(path, _WINDOW_FIELDS):
        try:
            close, settlement = float(row["close_ts"]), float(row["settlement_value_dollars"])
        except ValueError as exc:
            raise TripError("malformed window row") from exc
        _require(bool(row["ticker"]) and bool(row["series"]) and isfinite(close) and 0 <= settlement <= 1,
                 "window row has an invalid ticker, time or settlement")
        windows[row["ticker"]] = Window(row["series"], close, settlement)
    return windows


def tapes(prints: Iterable[Print]) -> dict[str, list[Print]]:
    """Prints per market in execution order; prints of one instant keep their file order."""
    by_market: dict[str, list[Print]] = defaultdict(list)
    for item in prints:
        by_market[item.ticker].append(item)
    for tape in by_market.values():
        tape.sort(key=lambda item: item.seconds)
    return dict(by_market)


# ---------------------------------------------------------------- measurements

def maker_account(tape: Sequence[Print], settlement: float, oldest_first: bool = False, fee_rate: float = 0.0,
                  fee_quantum: float = 0.0) -> dict:
    """All maker fills of one market as a single account, each fill offset against open contracts.

    A print in which the taker bought NO is a maker buying YES at the print's price; a
    print in which the taker bought YES is a maker selling YES. Each fill first closes open
    contracts of the other direction, the most recent first (the oldest with
    ``oldest_first``), and earns sell price minus buy price on them; the rest opens.
    Contracts still open at the end settle. ``margin + open_result`` is the making side's
    result before fees, which is minus the takers', whatever the pairing order. The order
    only moves result between the two parts: newest-first keeps quick pairs in the margin
    and leaves stale inventory to settle. ``fees`` is what the maker fills paid at
    ``fee_rate * p * (1 - p)`` a contract (``maker_fee``), each print's fee rounded up to
    ``fee_quantum`` dollars (``charged_fee``; 0 leaves it unrounded); it is not taken from
    ``margin`` or ``open_result``.
    """
    _require(isfinite(fee_rate) and fee_rate >= 0, "the fee rate must not be negative")
    _require(isfinite(fee_quantum) and fee_quantum >= 0, "the fee quantum must not be negative")
    cube = SIZE_UNITS * PRICE_UNITS * PRICE_UNITS
    settle = _units(settlement, PRICE_UNITS, "settlement")
    lots: deque[list] = deque()             # [price, size, seconds] of open contracts, all bought or all sold
    long = True
    traded = paired = margin = 0
    fees = 0.0
    held = [0, 0, 0]                        # paired contracts closed within 1, 10 and 60 seconds
    for item in tape:
        price, size = _units(item.price, PRICE_UNITS, "price"), _units(item.contracts, SIZE_UNITS, "size")
        buys = not item.yes
        traded += size
        fees += charged_fee(size * fee_rate * price * (PRICE_UNITS - price) / cube, fee_quantum) * cube if fee_quantum else size * fee_rate * price * (PRICE_UNITS - price)
        if lots and long != buys:
            while size and lots:
                lot = lots[0] if oldest_first else lots[-1]
                part = min(size, lot[1])
                margin += part * (price - lot[0] if long else lot[0] - price)
                paired += part
                wait = item.seconds - lot[2]
                for index, limit in enumerate((1.0, 10.0, 60.0)):
                    held[index] += part * (wait <= limit)
                lot[1] -= part
                size -= part
                if not lot[1]:
                    lots.popleft() if oldest_first else lots.pop()
        if size:
            long = buys
            lots.append([price, size, item.seconds])
    open_size = sum(lot[1] for lot in lots)
    open_result = sum(lot[1] * (settle - lot[0] if long else lot[0] - settle) for lot in lots)
    scale = SIZE_UNITS * PRICE_UNITS
    return {"contracts": traded / SIZE_UNITS, "paired": paired / SIZE_UNITS, "margin": margin / scale,
            "open": open_size / SIZE_UNITS, "open_result": open_result / scale, "fees": fees / (SIZE_UNITS * PRICE_UNITS * PRICE_UNITS),
            "paired_within": {"1s": held[0] / SIZE_UNITS, "10s": held[1] / SIZE_UNITS, "60s": held[2] / SIZE_UNITS}}


def queue_rule(ahead: float) -> str:
    """Name of the fill rule with ``ahead`` contracts in front of the exit at its price."""
    return f"queue_{ahead:g}"


def replay(tape: Sequence[Print], window: Window, thresholds: Sequence[float], lot: float = 100.0, delay: float = 0.25,
           horizons: Sequence[float] = HORIZONS, queues: Sequence[float] = (), marks: str = MARK_LAST,
           fee_rate: float = 0.0, fee_quantum: float = 0.0) -> dict[tuple, list[float]]:
    """Every maker fill as an entry, valued with no exit and with a resting exit at each threshold.

    An entry is ``min(print size, lot)`` contracts at the print's price. After a maker buy
    at ``b`` the exit is a resting sale at ``b + threshold``; after a maker sale, a resting
    buy at ``b - threshold``. It rests from ``delay`` seconds after the entry print and
    fills against later prints only, by ``min(entry size, qualifying contracts)``:

    * ``touch``: contracts traded at the exit price or better for the maker (first in queue);
    * ``queue_N`` (one per entry of ``queues``): contracts traded strictly through the exit
      price, plus those traded at it beyond the first ``N``. Orders ahead that are cancelled
      get no credit, and a trade through the price does not clear the ``N``;
    * ``through``: contracts traded strictly through the exit price only.

    Each state is valued ``horizon`` seconds after the exit was placed: filled contracts
    earned the threshold, the rest are marked at the last print up to then, or at
    settlement once the market has closed. The last value is at settlement. Rule ``hold``
    (threshold None) is the entry with no exit. Entries whose exit would lie outside (0, 1)
    are left out for that threshold. With ``marks`` set to ``sides`` an open contract is
    marked halfway between the last print in which takers bought and the last in which
    they sold, once both have been seen: the last print alone sits on one side of the
    spread, and a contract whose exit just filled was last traded on the exit's side.
    With ``fee_rate`` each entry contract pays the maker fee ``fee_rate * p * (1 - p)`` at
    its price (``maker_fee``), in every column including those with no exit, and each exit
    contract that fills pays it at the exit price. With ``fee_quantum`` the entry's fee and,
    at each valuation time, the fee of the contracts its exit has filled are each rounded up
    to that many dollars (``charged_fee``), as one fill each; 0 leaves fees unrounded.

    Returns sums per ``(threshold, rule, maker side, band, seconds-left bucket)``:
    ``[entries, contracts, contracts a no-edge price would have completed, then filled
    contracts and result in dollars for each horizon and for the close, then what the same
    contracts were worth with no exit at each of those times]``. The last group is what
    the exit is compared with: an exit that filled only when a fair price reached it would
    leave the value unchanged on average.
    """
    steps, cap, settle, times, prices, sizes = _entries(tape, window, thresholds, lot, delay)
    _require(all(isfinite(h) and h > 0 for h in horizons) and all(isfinite(q) and q > 0 for q in queues) and len(set(queues)) == len(queues),
             "horizons and queues must be positive, and no queue may be named twice")
    _require(marks in (MARK_LAST, MARK_SIDES), "open contracts are marked at the last print or between the two sides")
    _require(isfinite(fee_rate) and fee_rate >= 0, "the fee rate must not be negative")
    _require(isfinite(fee_quantum) and fee_quantum >= 0, "the fee quantum must not be negative")
    rules = [(THROUGH, None)] + [(queue_rule(ahead), _units(ahead, SIZE_UNITS, "queue")) for ahead in sorted(queues, reverse=True)] + [(TOUCH, 0)]
    levels = sorted(set(prices))
    ranks = [bisect_left(levels, price) for price in prices]
    exits = [[(price + step if not item.yes else price - step) for step in steps] for item, price in zip(tape, prices)]
    spans = [[(bisect_left(levels, level), bisect_right(levels, level)) for level in row] for row in exits]

    def traded_until(offset: float) -> tuple[list[list[tuple[int, int]]], list[float]]:
        """Per entry: contracts traded (through, at) each exit price, and the mark, up to ``offset`` seconds after it."""
        lifted, hit = _Levels(len(levels)), _Levels(len(levels))    # takers bought YES / takers sold YES, by price level
        rows, mark, added = [], [], 0
        sides: list[int | None] = [None, None]                      # price of the last print in which takers sold / bought YES
        for index, item in enumerate(tape):
            limit = times[index] + offset
            while added < len(tape) and times[added] <= limit:
                (lifted if tape[added].yes else hit).add(ranks[added], sizes[added])
                sides[tape[added].yes] = prices[added]
                added += 1
            mark.append(prices[added - 1] if marks == MARK_LAST or None in sides else (sides[0] + sides[1]) / 2)
            row = []
            for below, upto in spans[index]:
                if not item.yes:        # maker bought: the resting sale fills when takers buy at or above the exit
                    under, upto_total = lifted.first(below), lifted.first(upto)
                    row.append((lifted.total - upto_total, upto_total - under))
                else:                   # maker sold: the resting buy fills when takers sell at or below the exit
                    under = hit.first(below)
                    row.append((under, hit.first(upto) - under))
            rows.append(row)
        return rows, mark

    placed, _ = traded_until(delay)
    later = [traded_until(delay + horizon) for horizon in horizons] + [traded_until(float("inf"))]
    held = 3 + 2 * len(later)               # first column of the values with no exit
    cells: dict[tuple, list[float]] = defaultdict(lambda: [0.0] * (held + len(later)))
    scale = SIZE_UNITS * PRICE_UNITS
    for index, item in enumerate(tape):
        price, size = prices[index], min(sizes[index], cap)
        bought = not item.yes
        side, sign = (BOUGHT, 1) if bought else (SOLD, -1)
        band, bucket = _group(price, window.close - item.seconds)
        entry_fee = size * fee_rate * price * (PRICE_UNITS - price) / PRICE_UNITS     # in size units times price units
        if fee_quantum:
            entry_fee = charged_fee(entry_fee / scale, fee_quantum) * scale
        # What an open contract is worth at each valuation time, per contract and relative to the entry.
        open_value = [sign * ((settle if times[index] + delay + horizon >= window.close else mark[index]) - price)
                      for horizon, (_, mark) in zip(horizons, later)] + [sign * (settle - price)]
        cell = cells[(None, HOLD, side, band, bucket)]
        cell[0] += 1
        cell[1] += size / SIZE_UNITS
        for position, value in enumerate(open_value):
            cell[4 + 2 * position] += size * value / scale - entry_fee / scale
            cell[held + position] += size * value / scale - entry_fee / scale
        room = price if bought else PRICE_UNITS - price
        for number, (threshold, step) in enumerate(zip(thresholds, steps)):
            if not 0 < exits[index][number] < PRICE_UNITS:
                continue
            base_through, base_at = placed[index][number]
            traded = [(rows[index][number][0] - base_through, rows[index][number][1] - base_at) for rows, _ in later]
            level = exits[index][number]
            exit_fee = fee_rate * level * (PRICE_UNITS - level) / PRICE_UNITS          # per filled size unit, in price units
            for name, ahead in rules:
                cell = cells[(threshold, name, side, band, bucket)]
                cell[0] += 1
                cell[1] += size / SIZE_UNITS
                cell[2] += size / SIZE_UNITS * room / (room + step)
                for position, (through, at) in enumerate(traded):
                    filled = min(size, through if ahead is None else through + max(0, at - ahead))
                    cell[3 + 2 * position] += filled / SIZE_UNITS
                    paid = charged_fee(filled * exit_fee / scale, fee_quantum) * scale if fee_quantum else filled * exit_fee
                    cell[4 + 2 * position] += (filled * step + (size - filled) * open_value[position]) / scale - (entry_fee + paid) / scale
                    cell[held + position] += size * open_value[position] / scale - entry_fee / scale
    return dict(cells)


def crossings(tape: Sequence[Print], window: Window, thresholds: Sequence[float], lot: float = 100.0,
              delay: float = 0.25) -> dict[tuple, list[float]]:
    """How each exit price was first reached: at the price, or by a print that was already beyond it.

    For every entry of ``replay`` and each threshold, the first print after the exit starts
    resting that would fill it at the front of its queue: takers buying at or above a
    resting sale, or selling at or below a resting buy. A resting exit sells at its own
    price whatever that print paid, so the distance between the two (the overshoot) is
    given away, and a market that reaches exits in jumps reaches them less often than
    ``room / (room + threshold)`` even when its prices are fair (``no_edge_completion``).

    Returns sums per ``(threshold, maker side, band, seconds-left bucket, entry price)``:
    ``[entries, contracts, contracts whose exit price was reached before the close, those
    whose first such print was beyond the exit price, the overshoot of that print in
    dollars, and the result in dollars when every reached contract is sold at the exit
    price and when it is sold at that print's own price]``. The two results let the
    contracts that were never reached settle and ignore how many contracts the print
    traded, so they bound an exit from above.
    """
    steps, cap, settle, times, prices, sizes = _entries(tape, window, thresholds, lot, delay)
    starts = [bisect_right(times, moment + delay) for moment in times]      # the first print each exit can fill against
    cells: dict[tuple, list[float]] = defaultdict(lambda: [0.0] * 7)
    scale = SIZE_UNITS * PRICE_UNITS
    for bought in (True, False):
        side, sign = (BOUGHT, 1) if bought else (SOLD, -1)
        # Walking back from the end, keep a print only while no earlier print by the same kind of taker went at
        # least as far. The kept prints then go further the later they are, and the first one that reaches a level
        # is found by bisection. ``reach`` holds minus how far each went, in rising order.
        reach, where, added = [], [], len(tape)
        for index in range(len(tape) - 1, -1, -1):
            while added > starts[index]:
                added -= 1
                if tape[added].yes == bought:           # a resting sale meets takers who buy
                    while reach and reach[-1] >= -sign * prices[added]:
                        reach.pop()
                        where.pop()
                    reach.append(-sign * prices[added])
                    where.append(added)
            if tape[index].yes == bought:               # this print is a maker fill of the other direction
                continue
            price, size = prices[index], min(sizes[index], cap)
            band, bucket = _group(price, window.close - times[index])
            for threshold, step in zip(thresholds, steps):
                level = price + sign * step
                if not 0 < level < PRICE_UNITS:
                    continue
                cell = cells[(threshold, side, band, bucket, price / PRICE_UNITS)]
                cell[0] += 1
                cell[1] += size / SIZE_UNITS
                reached = bisect_right(reach, -sign * level)        # kept prints at or beyond the exit price
                if reached:
                    over = sign * (prices[where[reached - 1]] - level)
                    cell[2] += size / SIZE_UNITS
                    cell[3] += size / SIZE_UNITS * (over > 0)
                    cell[4] += size * over / scale
                    cell[5] += size * step / scale
                    cell[6] += size * (step + over) / scale
                else:
                    cell[5] += size * sign * (settle - price) / scale
                    cell[6] += size * sign * (settle - price) / scale
    return dict(cells)


def _entries(tape: Sequence[Print], window: Window, thresholds: Sequence[float], lot: float, delay: float) -> tuple:
    """Checked inputs of a replay in published units: thresholds, lot, settlement, and the tape's times, prices and sizes."""
    _require(len(thresholds) > 0 and all(isfinite(t) and t > 0 for t in thresholds) and len(set(thresholds)) == len(thresholds),
             "thresholds must be positive, and none may be named twice")
    _require(isfinite(lot) and lot > 0 and isfinite(delay) and delay >= 0, "the lot must be positive and the delay not negative")
    times = [item.seconds for item in tape]
    _require(all(earlier <= later for earlier, later in zip(times, times[1:])), "the tape must be in time order")
    return ([_units(threshold, PRICE_UNITS, "threshold") for threshold in thresholds], _units(lot, SIZE_UNITS, "lot"),
            _units(window.settlement, PRICE_UNITS, "settlement"), times,
            [_units(item.price, PRICE_UNITS, "price") for item in tape], [_units(item.contracts, SIZE_UNITS, "size") for item in tape])


def _group(price: int, left: float) -> tuple[str, str]:
    """Price band and seconds-left bucket of an entry at ``price`` (in price units) with ``left`` seconds to the close."""
    return (MIDDLE if PRICE_UNITS // 10 <= price <= 9 * PRICE_UNITS // 10 else TAIL,
            EARLY if left > 300 else LATE if left > 60 else LAST)


class _Levels:
    """Running contract totals by price level (a Fenwick tree)."""

    def __init__(self, count: int):
        self.tree, self.total = [0] * (count + 1), 0

    def add(self, index: int, amount: int) -> None:
        self.total += amount
        index += 1
        while index < len(self.tree):
            self.tree[index] += amount
            index += index & -index

    def first(self, count: int) -> int:
        """Total over the ``count`` lowest levels."""
        total = 0
        while count > 0:
            total += self.tree[count]
            count -= count & -count
        return total


def report(directory: Path, thresholds: Sequence[float] = (0.01, 0.02, 0.05), lot: float = 100.0, delay: float = 0.25,
           queues: Sequence[float] = QUEUES, resamples: int = 1000, seed: int = 0, series: Sequence[str] = (),
           marks: str = MARK_LAST) -> dict:
    """The tape measurements over every saved market (of ``series`` when given), with intervals that resample clock windows.

    Markets that close at the same time move together, so the unit of the 95% percentile
    intervals is the clock window, and groups with fewer than ``LEAST_WINDOWS`` get none.
    Order-book samples saved by ``sample_depth`` in the same folder are summarised too.
    """
    directory = Path(directory)
    windows = read_windows(directory / "windows.csv")
    by_market = tapes(read_prints(directory / "trades.csv"))
    _require(set(by_market) <= set(windows), "trades.csv holds prints of markets that windows.csv does not list")
    if series:
        windows = {ticker: window for ticker, window in windows.items() if window.series in series}
        by_market = {ticker: tape for ticker, tape in by_market.items() if ticker in windows}
        _require(bool(by_market), "no saved market belongs to the named series")
    missing = sorted(set(windows) - set(by_market))
    accounts: dict[str, dict[float, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0] * 8))
    trips: dict[tuple, dict[float, list[float]]] = defaultdict(dict)
    firsts: dict[tuple, dict[float, list[float]]] = defaultdict(dict)
    rooms: dict[tuple, dict[float, float]] = defaultdict(lambda: defaultdict(float))    # contracts by distance to the far end
    prints = 0
    for ticker, tape in sorted(by_market.items()):
        window = windows[ticker]
        prints += len(tape)
        account = maker_account(tape, window.settlement)
        row = (account["contracts"], account["paired"], account["margin"], account["open"], account["open_result"],
               account["paired_within"]["1s"], account["paired_within"]["10s"], account["paired_within"]["60s"])
        for name in ("all", window.series):
            _add(accounts[name][window.close], row)
        groups = lambda side, band, bucket: ((band, "all", "both", "all"), (band, bucket, "both", "all"),  # noqa: E731
                                             (band, "all", side, "all"), (band, "all", "both", window.series))
        cells = replay(tape, window, thresholds, lot=lot, delay=delay, queues=queues, marks=marks)
        for (threshold, rule, side, band, bucket), cell in cells.items():
            for group in groups(side, band, bucket):
                _add(trips[(threshold, rule, *group)].setdefault(window.close, [0.0] * len(cell)), cell)
        for (threshold, side, band, bucket, price), cell in crossings(tape, window, thresholds, lot=lot, delay=delay).items():
            for group in groups(side, band, bucket):
                _add(firsts[(threshold, *group)].setdefault(window.close, [0.0] * len(cell)), cell)
                rooms[(threshold, *group)][price if side == BOUGHT else round(1 - price, 4)] += cell[1]
    depth = directory / "depth.csv"
    books = depth_summary([row for row in read_depth(depth) if not series or row[2] in series]) if depth.exists() else None
    sampler = _Resampler(resamples, seed)
    names = [f"{horizon:g}s" for horizon in HORIZONS] + ["close"]
    order = {rule: number for number, rule in enumerate([THROUGH] + [queue_rule(ahead) for ahead in sorted(queues, reverse=True)] + [TOUCH])}
    rows = {HOLD: [], "exit": []}
    ranked = sorted(trips.items(), key=lambda item: (item[0][0] or 0.0, order.get(item[0][1], -1), *item[0][2:]))
    for (threshold, rule, band, left, maker, series), cells in ranked:
        per_window = [cells[close] for close in sorted(cells)]
        total = [fsum(values[index] for values in per_window) for index in range(len(per_window[0]))]
        line = {"band": band, "seconds_left": left, "maker": maker, "series": series, "clock_windows": len(per_window),
                "entries": int(total[0]), "contracts": total[1],
                "result_cents_per_contract": {name: sampler.interval(per_window, 4 + 2 * position, 1) for position, name in enumerate(names)}}
        if rule == HOLD:
            rows[HOLD].append(line)
        else:
            # The same contracts with the exit and without it, on the same resamples.
            change = {name: sampler.interval(per_window, 4 + 2 * position, 1, less=3 + 2 * len(names) + position)
                      for position, name in enumerate(names)}
            rows["exit"].append({"threshold": threshold, "rule": rule, **line, "change_from_hold_cents_per_contract": change,
                                 "no_edge_completed_share": total[2] / total[1],
                                 "completed_share": {name: total[3 + 2 * position] / total[1] for position, name in enumerate(names)}})
    return {
        "markets": len(by_market), "markets_without_prints": missing, "clock_windows": len({windows[t].close for t in by_market}),
        "series": sorted({window.series for window in windows.values()}),
        "prints": prints, "lot": lot, "delay_seconds": delay, "queues": sorted(queues), "resamples": resamples, "marks": marks,
        "maker_account": {name: _account_summary(cells, sampler) for name, cells in sorted(accounts.items())},
        "entry_markout": rows[HOLD],
        "threshold_exits": rows["exit"],
        "exit_first_reached": [_crossing_summary(key, firsts[key], rooms[key], sampler) for key in sorted(firsts)],
        "order_books": books,
    }


def _crossing_summary(key: tuple, cells: dict[float, list[float]], rooms: dict[float, float], sampler: "_Resampler") -> dict:
    threshold, band, left, maker, series = key
    per_window = [cells[close] for close in sorted(cells)]
    entries, contracts, reached, beyond, overshoot = (fsum(values[index] for values in per_window) for index in range(5))
    mean = overshoot / reached if reached else 0.0          # dollars beyond the exit price, per reached contract
    return {
        "threshold": threshold, "band": band, "seconds_left": left, "maker": maker, "series": series, "clock_windows": len(per_window),
        "entries": int(entries), "contracts": contracts,
        "reached_share": reached / contracts,
        "first_print_beyond_share_of_reached": beyond / reached if reached else None,
        "overshoot_cents": {"per_reached_contract": 100 * mean if reached else None, "when_beyond": 100 * overshoot / beyond if beyond else None},
        # What a fair price reaches: moving continuously, and with jumps of the measured mean size.
        "no_edge_reached_share": {"continuous": fsum(size * room / (room + threshold) for room, size in rooms.items()) / contracts,
                                  "with_overshoot": fsum(size * room / (room + threshold + mean) for room, size in rooms.items()) / contracts},
        "sold_at_exit_price_cents_per_contract": sampler.interval(per_window, 5, 1),
        "sold_at_first_print_cents_per_contract": sampler.interval(per_window, 6, 1),
        "given_away_cents_per_contract": sampler.interval(per_window, 6, 1, less=5),
    }


def _account_summary(cells: dict[float, list[float]], sampler: "_Resampler") -> dict:
    rows = [cells[close] + [cells[close][2] + cells[close][4]] for close in sorted(cells)]
    total = [fsum(row[index] for row in rows) for index in range(9)]
    return {
        "clock_windows": len(rows), "contracts": total[0],
        "paired_share_of_contracts": 2 * total[1] / total[0],
        "margin_cents_per_pair": 100 * total[2] / total[1] if total[1] else None,
        "paired_within_share": {name: total[5 + index] / total[1] if total[1] else None for index, name in enumerate(("1s", "10s", "60s"))},
        "open_share_of_contracts": total[3] / total[0],
        "open_result_cents_per_open_contract": 100 * total[4] / total[3] if total[3] else None,
        "margin_cents_per_contract": sampler.interval(rows, 2, 0),
        "open_result_cents_per_contract": sampler.interval(rows, 4, 0),
        "total_cents_per_contract": sampler.interval(rows, 8, 0),
    }


class _Resampler:
    """Ratios of sums in cents with 95% percentile intervals; whole clock windows are resampled.

    Groups with the same number of windows share their draws, so rows that cover the same
    windows are compared on the same resamples.
    """

    def __init__(self, resamples: int, seed: int):
        _require(resamples >= 0, "resamples must not be negative")
        self.resamples, self.seed, self.draws = resamples, seed, {}

    def interval(self, rows: Sequence[Sequence[float]], top: int, bottom: int, less: int | None = None) -> dict:
        """Column ``top`` (minus column ``less`` when given) over column ``bottom``."""
        tops, bottoms = [row[top] - (row[less] if less is not None else 0.0) for row in rows], [row[bottom] for row in rows]
        result = {"value": 100 * fsum(tops) / fsum(bottoms), "low": None, "high": None}
        count = len(rows)
        if count >= LEAST_WINDOWS and self.resamples:
            if count not in self.draws:
                rng = random.Random(self.seed * 1_000_003 + count)
                self.draws[count] = [rng.choices(range(count), k=count) for _ in range(self.resamples)]
            values = sorted(100 * sum(tops[index] for index in draw) / sum(bottoms[index] for index in draw) for draw in self.draws[count])
            result["low"], result["high"] = values[round(0.025 * (len(values) - 1))], values[round(0.975 * (len(values) - 1))]
        return result


def _add(total: list[float], row: Sequence[float]) -> None:
    for index, value in enumerate(row):
        total[index] += value


def _units(value: float, scale: int, what: str) -> int:
    scaled = value * scale
    if not isfinite(scaled) or abs(scaled - round(scaled)) > 1e-6:
        raise TripError(f"{what} {value!r} is not on the published grid")
    return round(scaled)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TripError(message)


def _rows(path: Path, required: tuple[str, ...]) -> Iterable[dict]:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None or any(name not in reader.fieldnames for name in required):
            raise TripError(f"{Path(path).name} lacks the expected columns")
        yield from reader


# ---------------------------------------------------------------- public tapes

def event_ticker(series: str, close: float) -> str:
    """Kalshi's event ticker for the 15-minute market of ``series`` that closes at ``close``.

    The ticker carries Eastern local time, so the hour that is repeated when daylight time
    ends gives two closes the same ticker. ``fetch_tapes`` saves a market only when it
    closed at the time asked for and records the other close as skipped.
    """
    local = datetime.fromtimestamp(close, _EASTERN)
    return f"{series}-{local:%y}{_MONTHS[local.month - 1]}{local:%d%H%M}"


def _period(now: float, counts: dict[str, int], days: int, settle_margin: int) -> list[int]:
    """Every clock-window close of the ``days`` before ``now``, ending ``settle_margin`` seconds back."""
    _require(days >= 1 and bool(counts) and all(isinstance(count, int) and count >= 1 for count in counts.values()),
             "days and every count must be positive")
    last = (int(now) - settle_margin) // WINDOW * WINDOW
    closes = list(range(last - days * 86400 + WINDOW, last + 1, WINDOW))
    _require(max(counts.values()) <= len(closes), "more windows asked for than the period holds")
    return closes


def choose_windows(now: float, counts: dict[str, int], days: int = 7, seed: int = 0, settle_margin: int = 3600) -> dict[str, list[int]]:
    """Clock windows per series, drawn once so that a series with fewer windows uses a subset of the others'."""
    closes = _period(now, counts, days, settle_margin)
    random.Random(seed).shuffle(closes)
    return {series: sorted(closes[:count]) for series, count in counts.items()}


def listed_windows(now: float, counts: dict[str, int], listed: dict[str, Iterable[int]], days: int = 7, seed: int = 0,
                   settle_margin: int = 3600) -> dict[str, list[int]]:
    """Like ``choose_windows``, but each series takes the first windows of the same draw in which it had a market.

    For series that are not listed around the clock (metals, energy, currencies, yields
    and the S&P 500 trade on weekdays): a series listed in every window gets the windows
    ``choose_windows`` gives it, and series listed in the same windows share theirs. A
    series listed in fewer windows than asked for gets all of them.
    """
    closes = _period(now, counts, days, settle_margin)
    random.Random(seed).shuffle(closes)
    chosen = {}
    for series, count in counts.items():
        mine = set(listed.get(series, ()))
        chosen[series] = sorted([close for close in closes if close in mine][:count])
    return chosen


def list_settled(reader, series: str, first: int, last: int) -> tuple[dict[int, list[dict]], int, int]:
    """Settled markets of ``series`` by the clock window they closed in, read with as few listing GETs as possible.

    Returns the markets per close time, the number of requests, and how many listed markets
    were left out because their close time names no zone, cannot be read or is not one of
    the clock windows from ``first`` to ``last``.
    """
    markets: dict[int, list[dict]] = defaultdict(list)
    cursor, requests, left_out = None, 0, 0
    while True:
        requests += 1
        page = reader.get("/markets", {"series_ticker": series, "status": "settled", "min_close_ts": first, "max_close_ts": last,
                                       "limit": 1000, "cursor": cursor})
        listed = page.get("markets", [])
        for market in listed:
            try:
                closing = datetime.fromisoformat(market["close_time"].replace("Z", "+00:00"))
                close = closing.timestamp()
                placed = closing.tzinfo is not None and close == int(close) and first <= close <= last and int(close) % WINDOW == 0
            except (KeyError, TypeError, AttributeError, ValueError):
                placed = False
            if placed:
                markets[int(close)].append(market)
            else:
                left_out += 1
        cursor = page.get("cursor")
        if not cursor or not listed:
            break
    return dict(markets), requests, left_out


def fetch_tapes(reader, directory: Path, counts: dict[str, int], days: int = 7, seed: int = 0, now: float | None = None,
                max_pages: int = 400, progress=None, listed: bool = False) -> dict:
    """Save every print of each chosen market, and only markets whose tape was read to its end.

    With ``listed`` each series' settled markets of the period are listed once and the
    windows are drawn among those that had a market (``listed_windows``); otherwise every
    clock window can be drawn and each costs one listing GET, also when it had no market.
    A market with a print or a settlement that ``report`` could not read is skipped as a
    whole. The files are written under temporary names and renamed once every market has
    been tried, so a run that is interrupted before that leaves an earlier download as it
    was; an interruption between the two renames can leave a pair that ``report``
    refuses. A run that could save no market is an error and changes nothing.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    now = int(time.time()) if now is None else int(now)
    skipped, requests, rows_written, saved = [], 0, 0, 0
    listings: dict[str, dict[int, list[dict]]] = {}
    found: dict[str, dict[str, int]] = {}
    if listed:
        period = _period(now, counts, days, 3600)
        for series in counts:
            try:
                listings[series], used, left_out = list_settled(reader, series, period[0], period[-1])
            except FlowError as exc:
                listings[series], used, left_out = {}, 1, 0
                skipped.append({"event": series, "reason": f"listing failed: {_reason(exc)}"})
            requests += used
            found[series] = {"markets": sum(len(markets) for markets in listings[series].values()), "left_out": left_out}
        chosen = listed_windows(now, counts, {series: markets.keys() for series, markets in listings.items()}, days=days, seed=seed)
    else:
        chosen = choose_windows(now, counts, days=days, seed=seed)
    parts = [directory / f"{name}.part" for name in ("trades.csv", "windows.csv")]
    with open(parts[0], "w", newline="", encoding="utf-8") as trades_file, open(parts[1], "w", newline="", encoding="utf-8") as windows_file:
        trades, listing = csv.writer(trades_file), csv.writer(windows_file)
        trades.writerow(_TRADE_FIELDS)
        listing.writerow(_WINDOW_FIELDS)
        for series, closes in chosen.items():
            for close in closes:
                event = event_ticker(series, close)
                try:
                    if listed:
                        markets = listings[series].get(close, [])
                    else:
                        requests += 1
                        markets = reader.get("/markets", {"event_ticker": event, "limit": 100}).get("markets", [])
                    if len(markets) != 1:
                        skipped.append({"event": event, "reason": "not listed" if not markets else "more than one market"})
                        continue
                    market = markets[0]
                    ticker, value = market["ticker"], market.get("settlement_value_dollars")
                    closing = datetime.fromisoformat(market["close_time"].replace("Z", "+00:00"))
                    _require(closing.tzinfo is not None, "the market's close time names no zone")
                    closed = closing.timestamp()
                    if closed != close or value in (None, ""):
                        skipped.append({"event": event, "reason": "closed at another time" if closed != close else "not settled"})
                        continue
                    _require(isinstance(ticker, str) and bool(ticker) and 0 <= _units(_read_back(value), PRICE_UNITS, "settlement") <= PRICE_UNITS,
                             "the market lacks a usable ticker or settlement")
                    rows, seen, cursor, pages = [], set(), None, 0
                    while True:
                        requests += 1
                        payload = reader.get("/markets/trades", {"ticker": ticker, "limit": 1000, "cursor": cursor})
                        page = payload.get("trades", [])
                        pages += 1
                        for trade in page:
                            if trade["trade_id"] not in seen:
                                seen.add(trade["trade_id"])
                                rows.append(_saved_print(close, ticker, trade))
                        cursor = payload.get("cursor")
                        if not cursor or not page:
                            break
                        if pages >= max_pages:
                            raise FlowError("tape longer than max_pages")
                    entry = _writable((ticker, series, close, market.get("open_time", ""), market["close_time"], market.get("result", ""),
                                       value, len(rows), pages))
                except (FlowError, KeyError, TypeError, AttributeError, ValueError) as exc:
                    skipped.append({"event": event, "reason": _reason(exc)})
                    continue
                trades.writerows(reversed(rows))        # the venue lists newest first; save oldest first
                listing.writerow(entry)
                trades_file.flush()
                windows_file.flush()
                rows_written += len(rows)
                saved += 1
                if progress:
                    progress(f"{ticker}: {len(rows)} prints in {pages} pages")
    if not saved:
        for part in parts:
            part.unlink()
        first = f", the first because: {skipped[0]['reason']}" if skipped else ""
        raise TripError(f"no market could be saved ({len(skipped)} skipped{first}); the files in the folder were left as they were")
    for part in parts:
        part.replace(part.with_suffix(""))
    meta = {"fetched_at": now, "days": days, "seed": seed, "plan": counts, "requests": requests, "prints": rows_written,
            "markets_saved": saved, "skipped": skipped}
    if listed:
        meta["listed"] = found          # per series: settled markets placed on a window of the period, and those left out
    (directory / "fetch_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def _saved_print(close: int, ticker: str, trade: dict) -> tuple:
    """One row of ``trades.csv`` from a print as the venue lists it.

    Refuses what ``read_prints`` or ``report`` would refuse later, and a time without a
    zone, which they would read in the zone of the machine.
    """
    side = trade.get("taker_outcome_side") or trade.get("taker_side")
    row = _writable((close, trade["created_time"], ticker, side, trade["count_fp"], trade["yes_price_dollars"], trade["trade_id"]))
    contracts, price = _read_back(row[4]), _read_back(row[5])
    zone = datetime.fromisoformat(str(row[1]).replace("Z", "+00:00")).tzinfo
    _require(side in ("yes", "no") and isfinite(contracts) and contracts > 0 and 0 <= price <= 1 and zone is not None
             and trade["ticker"] == ticker, "a print lacks a usable taker side, size, price, time or ticker")
    _units(contracts, SIZE_UNITS, "size")
    _units(price, PRICE_UNITS, "price")
    return row


def _read_back(value) -> float:
    """The number a saved field is read back as: the files hold text."""
    return float(str(value))


def _writable(row: tuple) -> tuple:
    """``row``, once the file is known to be able to hold it: text from the venue need not be valid UTF-8."""
    "".join(map(str, row)).encode("utf-8")
    return row


def _reason(exc: Exception) -> str:
    """Why a market or a book was given up: our own message, or only the kind of error when the text may come from the venue."""
    return str(exc) if isinstance(exc, (FlowError, TripError)) else f"failed: {type(exc).__name__}"


def book_top(book: dict) -> dict | None:
    """Best YES bid and ask of a public order book, with the contracts resting there and within one cent behind.

    The book lists resting YES bids and NO bids; a NO bid at ``q`` is a YES offer at ``1 - q``.
    """
    resting = [sorted(((_units(float(price), PRICE_UNITS, "price"), float(size)) for price, size in book[name] if float(size) > 0), reverse=True)
               for name in ("yes_dollars", "no_dollars")]
    if not all(resting):
        return None
    (bid, bid_size, bid_near), (no_bid, ask_size, ask_near) = (
        (levels[0][0] / PRICE_UNITS, levels[0][1], round(fsum(size for price, size in levels if price >= levels[0][0] - PRICE_UNITS // 100), 2))
        for levels in resting)
    return {"yes_bid": bid, "bid_size": bid_size, "yes_ask": round(1 - no_bid, 4), "ask_size": ask_size,
            "bid_size_2c": bid_near, "ask_size_2c": ask_near}


def sample_depth(reader, directory: Path, series: Sequence[str], samples: int = 12, pause: float = 20.0, sleep=time.sleep,
                 clock=time.time, progress=None) -> dict:
    """Read the order book of each series' open market ``samples`` times and save the best prices and sizes.

    Keyless GETs: one book per series and sample, plus one listing whenever a market has
    closed. The displayed size is what a new order at that price would stand behind; how
    much of it is cancelled before it trades is not known.
    """
    _require(samples >= 1 and pause >= 0 and len(series) > 0, "samples must be positive, the pause not negative and a series named")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    current: dict[str, tuple[str, float]] = {}       # series -> (ticker, close time) of its open market
    rows, failures = [], []
    with open(directory / "depth.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(_DEPTH_FIELDS)
        for number in range(samples):
            for name in series:
                now = clock()
                try:
                    if name not in current or current[name][1] <= now:
                        current.pop(name, None)
                        listed = reader.get("/markets", {"series_ticker": name, "status": "open", "limit": 20}).get("markets", [])
                        stamp = lambda text: datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()  # noqa: E731
                        trading = sorted((stamp(market["close_time"]), market["ticker"]) for market in listed
                                         if stamp(market["close_time"]) > now and stamp(market["open_time"]) <= now)
                        if not trading:
                            failures.append({"series": name, "reason": "no open market"})
                            continue
                        current[name] = (trading[0][1], trading[0][0])
                    ticker, close = current[name]
                    top = book_top(reader.get(f"/markets/{ticker}/orderbook")["orderbook_fp"])
                except (FlowError, TripError, KeyError, TypeError, AttributeError, ValueError) as exc:
                    failures.append({"series": name, "reason": _reason(exc)})
                    continue
                if top is None:
                    failures.append({"series": name, "reason": "one side of the book is empty"})
                    continue
                row = (round(now, 3), ticker, name, round(close - now, 3), top["yes_bid"], top["bid_size"], top["yes_ask"], top["ask_size"],
                       top["bid_size_2c"], top["ask_size_2c"])
                rows.append(row)
                writer.writerow(row)
                handle.flush()
                if progress:
                    progress(f"{ticker}: {top['yes_bid']:.4f} x {top['bid_size']:g} / {top['yes_ask']:.4f} x {top['ask_size']:g}")
            if number + 1 < samples:
                sleep(pause)
    return {"samples": samples, "books_read": len(rows), "failures": failures, "by_series": depth_summary(rows)}


def read_depth(path: Path) -> list[tuple]:
    rows = []
    for row in _rows(path, _DEPTH_FIELDS):
        try:
            rows.append((float(row["observed_ts"]), row["ticker"], row["series"], float(row["seconds_left"]),
                         *(float(row[name]) for name in _DEPTH_FIELDS[4:])))
        except ValueError as exc:
            raise TripError("malformed depth row") from exc
    return rows


def depth_summary(rows: Sequence[tuple]) -> dict:
    """Per series and price band: spread and contracts resting at the best bid and offer (both sides pooled).

    A book is ``middle`` when its best bid and offer both lie between 10 and 90 cents, like
    the entries of ``replay``; a market that is almost decided has a very different book.
    """
    groups: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    for row in rows:
        groups[(row[2], MIDDLE if row[4] >= 0.1 - 1e-9 and row[6] <= 0.9 + 1e-9 else TAIL)].append(row)
    summary: dict[str, dict] = defaultdict(dict)
    for (name, band), group in sorted(groups.items()):
        best = sorted(size for row in group for size in (row[5], row[7]))
        near = [size for row in group for size in (row[8], row[9])]
        cuts = quantiles(best, n=4, method="inclusive")
        summary[name][band] = {"books": len(group), "markets": len({row[1] for row in group}),
                               "median_spread_cents": round(100 * median(row[6] - row[4] for row in group), 4),
                               "contracts_at_best": {"quartile_1": cuts[0], "median": cuts[1], "quartile_3": cuts[2],
                                                     "least": best[0], "most": best[-1]},
                               "median_contracts_within_one_cent": median(near)}
    return dict(summary)


def _plan(text: str) -> dict[str, int]:
    try:
        plan = {name: int(count) for name, count in (part.split("=") for part in text.split(","))}
    except ValueError as exc:
        raise argparse.ArgumentTypeError("the plan reads SERIES=COUNT[,SERIES=COUNT...]") from exc
    if not plan or any(count < 1 or not name for name, count in plan.items()):
        raise argparse.ArgumentTypeError("every series needs a positive count")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Round trips with a resting exit at a threshold: arithmetic and public-tape measurements.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("terms", help="print the fee and no-edge arithmetic")
    fetch = commands.add_parser("fetch", help="save complete tapes of sampled settled 15-minute markets (keyless GETs)")
    fetch.add_argument("directory", type=Path)
    fetch.add_argument("--plan", type=_plan, required=True, help="windows per series, for example KXBTC15M=8,KXETH15M=48")
    fetch.add_argument("--days", type=int, default=7)
    fetch.add_argument("--seed", type=int, default=0)
    fetch.add_argument("--listed", action="store_true",
                       help="list each series' settled markets once and draw only windows that had one (series that trade on weekdays)")
    show = commands.add_parser("report", help="measure saved tapes")
    show.add_argument("directory", type=Path)
    show.add_argument("--thresholds", type=lambda text: tuple(float(part) for part in text.split(",")), default=(0.01, 0.02, 0.05))
    show.add_argument("--lot", type=float, default=100.0)
    show.add_argument("--delay", type=float, default=0.25)
    show.add_argument("--queues", type=lambda text: tuple(float(part) for part in text.split(",") if part), default=QUEUES,
                      help="contracts assumed ahead of the exit, for example 100,1000")
    show.add_argument("--resamples", type=int, default=1000)
    show.add_argument("--series", type=lambda text: tuple(part for part in text.split(",") if part), default=(),
                      help="only these series, for example KXETH15M,KXSOL15M")
    show.add_argument("--marks", choices=(MARK_LAST, MARK_SIDES), default=MARK_LAST,
                      help="value open contracts at the last print, or halfway between the last taker buy and the last taker sale")
    depth = commands.add_parser("depth", help="sample the order book of each series' open market (keyless GETs)")
    depth.add_argument("directory", type=Path)
    depth.add_argument("--series", type=lambda text: tuple(part for part in text.split(",") if part), required=True)
    depth.add_argument("--samples", type=int, default=12)
    depth.add_argument("--pause", type=float, default=20.0)
    args = parser.parse_args(argv)
    if args.command == "terms":
        print(json.dumps(terms(), indent=1))
    elif args.command == "fetch":
        # The venue's rate budget is often spent between requests; wait out its stated reset many times before giving a market up.
        meta = fetch_tapes(PublicReader(tries=60), args.directory, args.plan, days=args.days, seed=args.seed, listed=args.listed,
                           progress=lambda line: print(line, file=sys.stderr, flush=True))
        print(json.dumps({**meta, "skipped": len(meta["skipped"])}, indent=1))
    elif args.command == "depth":
        print(json.dumps(sample_depth(PublicReader(tries=60), args.directory, args.series, samples=args.samples, pause=args.pause,
                                      progress=lambda line: print(line, file=sys.stderr, flush=True)), indent=1))
    else:
        print(json.dumps(report(args.directory, thresholds=args.thresholds, lot=args.lot, delay=args.delay, queues=args.queues,
                                resamples=args.resamples, series=args.series, marks=args.marks), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
