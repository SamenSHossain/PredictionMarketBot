"""Challenge 03: quote the event, not the market, when takers mostly buy YES.

Premise: a taker who wants exposure to outcome X almost always buys YES on X. Few sell
YES on the complementary outcome, although that is the same position. A maker who quotes
each market separately as "bid below fair, ask above fair" then has two problems:

* every economic quote exists twice (a bid on A is an offer on B), and the copy that
  takers actually use is only ever the offer, so the bids rest unused;
* each market's inventory looks one-sided (short YES everywhere), so per-market skew and
  limits react, even though being short YES on every outcome of an exhaustive event is a
  locked position rather than a risk.

Proposal implemented here: post only offers to sell YES, one per outcome of a mutually
exclusive event, priced fair + spread; measure inventory as the imbalance across outcomes;
shade the offers to rebalance without changing their sum. Per-market inventory skew is the
same shading plus a common term proportional to the average position, and that common term
is the part that misfires under YES-biased flow.

The simulation is synthetic and illustrates the mechanism only. It is not evidence about
any real market, fee schedule or profitability.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import exp, fsum, isfinite
import random
from typing import Sequence


class QuoteError(ValueError):
    pass


def devig(prices: Sequence[float]) -> list[float]:
    """Fair probabilities from one price per outcome of an exhaustive event.

    When takers buy YES on every outcome, every outcome's mid sits a little high and the
    mids sum to more than one. Dividing by the sum removes the common part of that bias,
    which no single market's mid can reveal on its own.
    """
    _require(len(prices) >= 2 and all(isfinite(p) and 0 < p < 1 for p in prices), "prices must lie strictly inside (0, 1)")
    total = fsum(prices)
    return [p / total for p in prices]


def event_offers(fair: Sequence[float], half_spread: float, sold: Sequence[float], shade: float = 0.0,
                 min_edge: float = 0.0) -> list[float]:
    """YES offer for every outcome of one mutually exclusive event.

    ``sold[i]`` is net YES sold on outcome i (the maker pays that many dollars if i wins).
    The book is balanced when all entries are equal. Each offer is

        fair[i] + half_spread + shade * (sold[i] - mean(sold))

    so an over-sold outcome gets dearer and an under-sold one cheaper by amounts that sum
    to zero: the margin ``sum(offers) - sum(fair)`` stays ``n * half_spread`` unless the
    ``fair + min_edge`` floor binds, in which case it can only grow. The fair values may
    sum to less than one when the listed outcomes are not exhaustive.
    """
    _check_event(fair, sold)
    _require(isfinite(half_spread) and half_spread > 0, "half_spread must be positive")
    _require(isfinite(shade) and shade >= 0 and isfinite(min_edge) and 0 <= min_edge <= half_spread,
             "shade must be non-negative and min_edge within the half spread")
    mean_sold = fsum(sold) / len(sold)
    return [min(1.0, max(f + min_edge, f + half_spread + shade * (q - mean_sold))) for f, q in zip(fair, sold)]


def per_market_quotes(fair: float, half_spread: float, sold: float, skew: float = 0.0) -> tuple[float, float]:
    """The baseline being replaced: (YES bid, YES ask) centred on this market's own inventory."""
    _require(isfinite(fair) and 0 < fair < 1 and isfinite(half_spread) and half_spread > 0, "invalid market quote inputs")
    centre = fair + skew * sold  # short YES pushes both quotes up to attract sellers
    return max(0.0, centre - half_spread), min(1.0, centre + half_spread)


def outcome_pnl(cash: float, sold: Sequence[float]) -> list[float]:
    """Profit if each outcome wins: cash collected minus one dollar per YES sold on the winner."""
    _require(isfinite(cash) and all(isfinite(q) for q in sold), "cash and positions must be finite")
    return [cash - q for q in sold]


def locked_profit(cash: float, sold: Sequence[float]) -> float:
    """Worst-case profit over outcomes. Positive means the book is an arbitrage already."""
    return min(outcome_pnl(cash, sold))


@dataclass(frozen=True)
class SimulationResult:
    policy: str
    fills: int
    edge_captured: float          # sum over fills of (price - fair) in the maker's favour
    expected_pnl: float           # probability-weighted settlement profit
    worst_case_pnl: float         # profit under the least favourable outcome
    pnl_spread: float             # best-case minus worst-case settlement profit
    peak_abs_imbalance: float     # largest |net economic exposure| during the session
    peak_gross_position: float    # largest sum of per-market |positions| during the session
    resting_orders: int           # orders the policy keeps in the books


def simulate(policy: str, arrivals: int, yes_buyer_share: float, fair_a: float = 0.5, half_spread: float = 0.01,
             skew: float = 0.0005, market_limit: float | None = None, elasticity: float = 60.0, reroute: float = 1.0,
             seed: int = 0, min_edge: float | None = None) -> SimulationResult:
    """Two-outcome event (A, B) under identical taker arrivals for either policy.

    Each arriving taker wants exposure to A or B with equal chance. With probability
    ``yes_buyer_share`` they express it by buying YES on that outcome; otherwise they
    sell YES on the other outcome, which is the same position. A taker trades with
    probability ``exp(-elasticity * markup)`` where ``markup`` is how far the price they
    face is from fair, so dearer quotes fill less often.

    ``policy="per_market"`` posts a bid and an ask in each market, skews each market on its
    own inventory, and stops adding to a market at ``market_limit``.
    ``policy="event"`` posts one YES offer per outcome and shades on the imbalance between
    them with the same ``skew`` coefficient, never offering closer than a quarter of the
    half spread to fair. A taker who would have sold has no bid to hit; ``reroute`` is the
    chance they buy YES on their outcome instead.

    ``event_two_sided`` also posts each event offer as a complementary bid, so takers
    can use their original route. Set min_edge to apply the same floor to every
    policy. Omitting it preserves the original policy-specific behavior.
    """
    _require(policy in ("per_market", "event", "event_two_sided"), "unknown policy")
    _require(min_edge is None or (isfinite(min_edge) and 0 <= min_edge <= half_spread),
             "min_edge must be within the half spread")
    _require(arrivals >= 0 and 0 <= yes_buyer_share <= 1 and 0 < fair_a < 1 and 0 <= reroute <= 1, "invalid simulation inputs")
    rng = random.Random(seed)
    fair = (fair_a, 1.0 - fair_a)
    sold = [0.0, 0.0]          # per-market net YES sold (bought YES counts negative)
    cash = edge = 0.0
    fills = 0
    peak_imbalance = peak_gross = 0.0

    for _ in range(arrivals):
        wants = 0 if rng.random() < 0.5 else 1          # outcome the taker wants to be long
        other = 1 - wants
        buys_yes = rng.random() < yes_buyer_share
        accept, rerouted = rng.random(), rng.random()
        if policy in ("event", "event_two_sided"):
            if policy == "event" and not buys_yes and rerouted >= reroute:
                continue
            offers = event_offers(fair, half_spread, sold, shade=skew,
                                  min_edge=half_spread / 4 if min_edge is None else min_edge)
            price = offers[wants]
            # Buying YES on the other book at 1 - price carries the same exposure.
            market, change = (other, -1.0) if policy == "event_two_sided" and not buys_yes else (wants, 1.0)
        elif buys_yes:
            _, price = per_market_quotes(fair[wants], half_spread, sold[wants], skew)
            market, change = wants, 1.0
            if market_limit is not None and sold[market] + 1 > market_limit:
                continue
        else:
            bid, _ = per_market_quotes(fair[other], half_spread, sold[other], skew)
            price, market, change = 1.0 - bid, other, -1.0   # taker pays 1 - bid for exposure to `wants`
            if market_limit is not None and sold[market] - 1 < -market_limit:
                continue
        if policy == "per_market" and min_edge is not None:
            price = min(1.0, max(price, fair[wants] + min_edge))
        markup = price - fair[wants]
        if accept >= exp(-elasticity * max(markup, 0.0)):
            continue
        fills += 1
        edge += markup
        sold[market] += change
        cash += price if change > 0 else -(1.0 - price)   # buying YES at the bid costs the bid
        peak_imbalance = max(peak_imbalance, abs(sold[0] - sold[1]))
        peak_gross = max(peak_gross, abs(sold[0]) + abs(sold[1]))

    pnl = outcome_pnl(cash, sold)
    return SimulationResult(policy=policy, fills=fills, edge_captured=edge,
                            expected_pnl=fair[0] * pnl[0] + fair[1] * pnl[1], worst_case_pnl=min(pnl),
                            pnl_spread=max(pnl) - min(pnl), peak_abs_imbalance=peak_imbalance,
                            peak_gross_position=peak_gross, resting_orders=2 if policy == "event" else 4)


def _check_event(fair: Sequence[float], sold: Sequence[float]) -> None:
    _require(len(fair) >= 2 and len(fair) == len(sold), "need one fair value and one position per outcome")
    _require(all(isfinite(f) and 0 < f < 1 for f in fair) and all(isfinite(q) for q in sold), "invalid fair values or positions")
    _require(fsum(fair) <= 1.0 + 1e-9, "fair probabilities of mutually exclusive outcomes cannot sum to more than one")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise QuoteError(message)
