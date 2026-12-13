"""Challenge 03's round trips: a cross-book exit on a complement pair, gated by fair value.

Challenge 03 (``complement_quotes.py``) posts a YES offer on every outcome of a mutually
exclusive event and reads the result off the imbalance across outcomes, not per market.
``round_trips.replay`` instead takes every maker fill on ONE ticker as an entry and rests
the exit on the SAME ticker, a fixed distance away -- section 5/6 of
``docs/research-2026-12-10.md`` found that blind entry has no edge of its own on these
tapes. This module backtests a different rule, for a two-outcome event's pair of tickers:

* An entry is a maker fill that clears ``half_spread`` past a running, devigged fair value
  (``complement_quotes.devig`` over each leg's latest trade price) in the maker's favour --
  a taker buying YES at or above ``fair + half_spread`` (the maker sold), or selling YES
  at or below ``fair - half_spread`` (the maker bought). The maker's quotes follow the
  tape ``lag`` seconds late, as its exit rests ``delay`` seconds after a fill: a fill is
  judged on the prices of prints strictly more than ``lag`` seconds before it. So a fill
  that a stale quote takes just after the other leg moves still counts as an entry, and
  with ``lag`` 0 every print of one instant, on either leg, is judged on the prices from
  before that instant. Either way, which tape is passed first changes no entry or fill
  (sums agree to float rounding). Every other fill is skipped: it is the thing the
  research note found losing money, so it earns no row.
* The exit rests on the OTHER leg, not this one, in the same direction. When exactly one
  leg of a two-outcome event settles YES, a maker short YES on both legs keeps
  ``entry + other - 1`` before fees, and one long on both keeps ``1 - entry - other``,
  whatever the outcome (the same arithmetic ``complement_quotes.locked_profit`` scores).
  Selling YES on a leg is the same position as buying NO on it, and ``maker_fee`` is
  symmetric under ``p -> 1 - p``, so each case is ``round_trips.pair_net``'s buy and sale
  in disguise: a sale entry buys NO on this leg at ``1 - entry`` and sells YES on the
  other at ``other``, worth ``pair_net(1 - entry, other, rate)``; a buy entry buys YES on
  this leg at ``entry`` and sells NO on the other at ``1 - other``, worth
  ``pair_net(entry, 1 - other, rate)``. ``tests/test_lbtrading_event_round_trips.py``
  checks both against ``pair_net`` directly, reusing the 0.50/0.01/0.0175 -> 0.1252-cent
  fixture. A filled pair is valued at the two legs' recorded settlements, which gives
  exactly that when they are complementary; a tie or void that settles both legs alike is
  booked as what it paid, not as a lock.
* ``other`` is chosen so the pair keeps exactly ``theta`` before fees once both legs fill,
  when exactly one leg settles YES: ``1 - entry - sign * theta`` where ``sign`` is 1 after
  a buy and -1 after a sale -- the same ``sign`` ``round_trips.exit_order`` uses for the
  same-ticker case, just applied to the entry's complement instead of the entry itself.
* The exit fill rules (``through``, ``touch``, ``queue_N``) mirror ``round_trips.replay``'s,
  read off the OTHER leg's tape instead of this one's, from prints strictly later than
  ``delay`` seconds after the entry, as ``replay``'s are: after a sale entry the exit is a
  resting sale, filled by takers buying at or above its price; after a buy entry, a
  resting buy, filled by takers selling at or below it.

This is deliberately the small piece: no horizons (only settlement and the exit fill are
valued), no band/bucket stratification, one ``half_spread`` and one fee rate per leg at a
time, and no tick rounding of the exit price (callers are expected to pass thresholds
already on a sensible grid, exactly as ``round_trips.replay`` does). ``replay_pair``'s
rows are keyed ``(threshold, rule, side)``, without ``replay``'s band and bucket, and hold
four values (entries, contracts, filled contracts, dollar result at settlement), not
``replay``'s fifteen (no-edge completions, a filled count and result per horizon, held
values): code that folds ``replay``'s rows at fixed columns, as ``all_markets.py`` does,
cannot read them as they are. Pairing two tickers into tapes, a new sample under
``data/exp7/``, and folding this through ``all_markets.py``'s statistics are later,
separate slices.
"""

from __future__ import annotations

from collections import defaultdict
from math import isfinite
from operator import itemgetter
from typing import Sequence

from complement_quotes import devig
from round_trips import BOUGHT, HOLD, SOLD, THROUGH, TOUCH, Window, charged_fee, maker_fee, queue_rule
from taker_flow import Print

_EPSILON = 1e-9


class PairError(ValueError):
    pass


def replay_pair(tape_a: Sequence[Print], tape_b: Sequence[Print], window_a: Window, window_b: Window,
                thresholds: Sequence[float], half_spread: float, lot: float = 100.0, delay: float = 0.25,
                lag: float = 0.25, queues: Sequence[float] = (), fee_rate_a: float = 0.0, fee_rate_b: float = 0.0,
                fee_quantum: float = 0.0) -> dict[tuple, list[float]]:
    """Every fair-value-crossing fill on either leg as an entry, exited on the other leg.

    ``thresholds`` are theta candidates, as ``round_trips.replay`` takes them: at least one,
    each positive and none named twice (not computed here from ``smallest_threshold``;
    callers pick what to test, as the existing study's reports do). An entry whose exit
    price would land outside (0, 1) is left out of that threshold, as ``replay`` also does.
    ``lag`` is how many seconds the maker's quotes trail the tape (see the module
    docstring). Fees use each leg's own rate; ``fee_quantum``
    rounds the entry fill's total fee and the exit fill's total fee separately up to that
    many dollars (``charged_fee``), each as one fill, matching ``replay``'s own rounding.
    Every print needs a finite time, a finite positive size and a price in [0, 1], and each
    window's settlement must be a number in [0, 1]; anything else raises ``PairError``
    before any print is read.

    Returns ``{(theta, rule, side): [entries, contracts, filled, result]}`` for every
    threshold and fill rule, plus ``{(None, "hold", side): [entries, contracts, 0, result]}``
    for the entry alone, held to its own leg's settlement with no exit attempted at all --
    the comparison baseline, as ``replay``'s ``hold`` rule is.
    """
    _require(isfinite(half_spread) and half_spread > 0, "half_spread must be positive")
    _require(len(thresholds) > 0 and all(isfinite(theta) and theta > 0 for theta in thresholds) and len(set(thresholds)) == len(thresholds),
             "thresholds must be positive, and none may be named twice")
    _require(all(isfinite(ahead) and ahead > 0 for ahead in queues) and len({queue_rule(ahead) for ahead in queues}) == len(queues),
             "queues must be positive and none repeated, even as a rule's name")
    _require(isfinite(lot) and lot > 0 and isfinite(delay) and delay >= 0 and isfinite(lag) and lag >= 0,
             "lot must be positive, and delay and lag must not be negative")
    _require(all(isinstance(window.settlement, (int, float)) and isfinite(window.settlement) and 0 <= window.settlement <= 1
                 for window in (window_a, window_b)), "each window's settlement must be a number in [0, 1]")
    _require(isfinite(fee_rate_a) and fee_rate_a >= 0 and isfinite(fee_rate_b) and fee_rate_b >= 0, "fee rates must not be negative")
    _require(isfinite(fee_quantum) and fee_quantum >= 0, "fee_quantum must not be negative")
    _require(all(isfinite(item.seconds) and isfinite(item.contracts) and item.contracts > 0 and 0 <= item.price <= 1
                 for item in (*tape_a, *tape_b)), "every print needs a finite time, a positive size and a price in [0, 1]")
    rules = [(THROUGH, None)] + [(queue_rule(ahead), ahead) for ahead in sorted(queues, reverse=True)] + [(TOUCH, 0.0)]
    fair_a, fair_b = _fair_track(tape_a, tape_b, lag)
    cells: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    _run_leg(tape_a, fair_a, tape_b, window_a.settlement, window_b.settlement, fee_rate_a, fee_rate_b, half_spread, lot, delay,
             thresholds, rules, fee_quantum, cells)
    _run_leg(tape_b, fair_b, tape_a, window_b.settlement, window_a.settlement, fee_rate_b, fee_rate_a, half_spread, lot, delay,
             thresholds, rules, fee_quantum, cells)
    return dict(cells)


def _run_leg(tape: Sequence[Print], fair_before: Sequence[float | None], other_tape: Sequence[Print], settlement: float,
            other_settlement: float, own_rate: float, other_rate: float, half_spread: float, lot: float, delay: float,
            thresholds: Sequence[float], rules: Sequence[tuple[str, float | None]], fee_quantum: float,
            cells: dict[tuple, list[float]]) -> None:
    """Qualifying entries of one leg's tape, each exited against ``other_tape``."""
    for item, fair in zip(tape, fair_before):
        if fair is None:
            continue
        bought = not item.yes
        edge = (fair - item.price) if bought else (item.price - fair)
        if edge < half_spread - _EPSILON:
            continue
        sign = 1 if bought else -1
        size = min(item.contracts, lot)
        entry_fee = size * maker_fee(item.price, own_rate)
        if fee_quantum:
            entry_fee = charged_fee(entry_fee, fee_quantum)
        side = BOUGHT if bought else SOLD
        hold = cells[(None, HOLD, side)]
        hold[0] += 1
        hold[1] += size
        hold[3] += size * sign * (settlement - item.price) - entry_fee
        for theta in thresholds:
            other_price = 1 - item.price - sign * theta
            if not _EPSILON < other_price < 1 - _EPSILON:
                continue
            exit_fee_raw = maker_fee(other_price, other_rate)
            open_value = sign * (settlement - item.price)
            pair_value = open_value + sign * (other_settlement - other_price)     # both legs held to their own settlements
            for name, ahead in rules:
                cell = cells[(theta, name, side)]
                cell[0] += 1
                cell[1] += size
                filled = min(size, _exit_fill(other_tape, item.seconds + delay, other_price, bought, ahead))
                cell[2] += filled
                exit_fee = filled * exit_fee_raw
                if fee_quantum:
                    exit_fee = charged_fee(exit_fee, fee_quantum)
                cell[3] += filled * pair_value - exit_fee + (size - filled) * open_value - entry_fee


def _exit_fill(other_tape: Sequence[Print], after: float, other_price: float, bought: bool, ahead: float | None) -> float:
    """Contracts of a hypothetical exit resting at ``other_price`` that fill from prints strictly later than ``after``.

    Mirrors ``round_trips.replay``'s touch/queue_N/through rules, but same-direction
    rather than mirrored: when exactly one leg settles YES, a position long on both legs
    keeps a fixed margin exactly as one short on both does (see the module docstring), so
    after a buy entry the exit is ALSO a
    resting buy on the other leg, filled by takers selling YES there at or below its
    price; after a sale entry it is also a resting sale, filled by takers buying at or
    above. ``ahead`` is contracts assumed ahead of it at its own price (None: only trades
    strictly through count, rule ``through``; 0: first in queue, rule ``touch``). A print
    at ``after`` itself does not count, as ``replay`` counts it in the baseline taken when
    the exit is placed: with ``delay`` 0 a print of the entry's own instant cannot fill it.
    """
    through = at_level = 0.0
    for other in other_tape:
        if other.seconds <= after:
            continue
        if bought:
            if other.yes:
                continue
            if other.price < other_price - _EPSILON:
                through += other.contracts
            elif other.price <= other_price + _EPSILON:
                at_level += other.contracts
        else:
            if not other.yes:
                continue
            if other.price > other_price + _EPSILON:
                through += other.contracts
            elif other.price >= other_price - _EPSILON:
                at_level += other.contracts
    return through if ahead is None else through + max(0.0, at_level - ahead)


def _fair_track(tape_a: Sequence[Print], tape_b: Sequence[Print], lag: float) -> tuple[list[float | None], list[float | None]]:
    """Each leg's devigged fair value as the maker's quotes had it at each of its own prints.

    A print at ``s`` has reached the quotes at time ``t`` only when ``s + lag < t``: strictly
    more than ``lag`` seconds before. With ``lag`` 0 that is strictly earlier, so no print sees
    another of its own instant, and in every case a print is judged by its time alone, whichever
    tape it came from. Each leg's latest price is its last print to have reached the quotes;
    prints of one instant keep their file order, as ``round_trips.tapes`` keeps them.
    """
    tapes = (tape_a, tape_b)
    order = sorted([(item.seconds, 0, index) for index, item in enumerate(tape_a)] +
                   [(item.seconds, 1, index) for index, item in enumerate(tape_b)], key=itemgetter(0))
    fair_before: list[list[float | None]] = [[None] * len(tape_a), [None] * len(tape_b)]
    last: list[float | None] = [None, None]
    fair: list[float] | None = None
    known = 0
    for seconds, leg, index in order:
        moved = False
        while order[known][0] + lag < seconds:        # never passes this print: lag >= 0
            _, seen, at = order[known]
            last[seen] = tapes[seen][at].price
            known += 1
            moved = True
        if last[0] is None or last[1] is None:
            continue
        if moved or fair is None:
            # devig requires prices strictly inside (0, 1); a real tape can print exactly at either
            # edge near settlement, which carries no useful fair-value information anyway.
            fair = devig([min(max(price, _EPSILON), 1 - _EPSILON) for price in last])
        fair_before[leg][index] = fair[leg]
    return fair_before[0], fair_before[1]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PairError(message)
