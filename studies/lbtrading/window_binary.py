"""Challenge 01: fair YES probability of "end of window >= start of window" contracts.

The contract pays $1 if a reference value fixed at the end of a window is at least the
reference value fixed at its start. Two fixing conventions are covered by one model:

* point fixing: the exact index level at the start and at the end;
* averaged fixing: the mean of several index observations (for example sixty one-second
  values) before the start and before the end.

Model: the index moves as a driftless Gaussian random walk with volatility ``sigma`` per
square-root second, expressed as a fraction of the price (0.0001 = 1 basis point). Any
fixing is a weighted sum of future increments, so the settlement difference is Gaussian:

    P(YES) = Phi( m / (sigma * price * sqrt(G)) )

``m`` is the expected (end fixing - start fixing) given what has been observed, and ``G``
is the remaining "variance time" in seconds. For point fixing ``G`` is simply the seconds
left; averaging shortens it and makes it decay cubically inside the final window.

These are model outputs, not a claim that the model is calibrated for any real index.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from math import acos, exp, isfinite, pi, sqrt
from statistics import NormalDist
from typing import Sequence

_NORMAL = NormalDist()
_P_FLOOR = 1e-12


class WindowModelError(ValueError):
    pass


def _phi(z: float) -> float:
    return exp(-0.5 * z * z) / sqrt(2.0 * pi)


def _clip(p: float) -> float:
    return min(1.0 - _P_FLOOR, max(_P_FLOOR, p))


# --------------------------------------------------------------------------------------
# Point fixing: exact start and end prices
# --------------------------------------------------------------------------------------

def fair_yes_point(log_move: float, seconds_left: float, sigma: float, drift: float = 0.0) -> float:
    """P(S_end >= S_start) given ``log_move = ln(S_now / S_start)``.

    ``sigma`` is per square-root second. ``drift`` is the log-price drift per second;
    for a lognormal price with no expected return use ``-sigma**2 / 2`` (about 0.05
    percentage points over fifteen minutes at 50% annual volatility, so zero is the
    practical default).
    """
    _require(isfinite(log_move) and isfinite(drift), "log_move and drift must be finite")
    _require(sigma > 0 and isfinite(sigma), "sigma must be positive")
    _require(seconds_left >= 0 and isfinite(seconds_left), "seconds_left must be non-negative")
    if seconds_left == 0:
        return 1.0 if log_move >= 0 else 0.0
    return _NORMAL.cdf((log_move + drift * seconds_left) / (sigma * sqrt(seconds_left)))


def shift_point(p_before: float, d_log_price: float, seconds_left_before: float,
                seconds_left_after: float, sigma: float) -> float:
    """Map an index move and the passage of time into the new fair YES probability.

    This is the function the challenge asks for. It needs no strike: the current fair
    probability already encodes the distance to the strike in standard deviations
    (``z = Phi^-1(p)``), and under the model

        z_after = z_before * sqrt(tau_before / tau_after) + d_log_price / (sigma * sqrt(tau_after))

    so ``p_after = Phi(z_after)``. The first term is time decay (a contract that is in
    the money drifts towards 1 as time runs out); the second is the price move scaled by
    the volatility that is left.
    """
    _require(0 < p_before < 1, "p_before must be strictly between 0 and 1")
    _require(sigma > 0 and isfinite(sigma) and isfinite(d_log_price), "sigma must be positive and the move finite")
    _require(seconds_left_before > 0 and 0 <= seconds_left_after <= seconds_left_before,
             "time must run forward within the window")
    z = _NORMAL.inv_cdf(_clip(p_before))
    if seconds_left_after == 0:
        moved = z * sigma * sqrt(seconds_left_before) + d_log_price
        return 1.0 if moved >= 0 else 0.0
    return _NORMAL.cdf(z * sqrt(seconds_left_before / seconds_left_after) + d_log_price / (sigma * sqrt(seconds_left_after)))


@dataclass(frozen=True)
class Sensitivity:
    """Local sensitivities of the fair probability (probability units, not cents)."""

    delta_per_bp: float      # change for a +1 basis-point index move
    theta_per_second: float  # change per second of elapsed time with the index unchanged
    one_sigma_move: float    # change for a one-standard-deviation index move over `horizon`


def sensitivity_point(p: float, seconds_left: float, sigma: float, horizon: float = 1.0) -> Sensitivity:
    """Delta, time decay and the move expected over ``horizon`` seconds (e.g. quote latency).

    ``one_sigma_move = phi(z) * sqrt(horizon / seconds_left)`` does not depend on sigma:
    a more volatile index moves more, but each unit of movement matters less. Quote
    width therefore has to scale with sqrt(latency / time left), whatever the asset.
    """
    _require(0 < p < 1 and seconds_left > 0 and sigma > 0 and horizon >= 0, "invalid sensitivity inputs")
    z = _NORMAL.inv_cdf(_clip(p))
    density = _phi(z)
    return Sensitivity(delta_per_bp=density * 1e-4 / (sigma * sqrt(seconds_left)),
                       theta_per_second=density * z / (2.0 * seconds_left),
                       one_sigma_move=density * sqrt(horizon / seconds_left))


# --------------------------------------------------------------------------------------
# General fixing: any set of observation times for the start and end references
# --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class WindowContract:
    """Observation times (seconds, any common origin) of the start and end fixings.

    Point fixing is ``WindowContract((0,), (900,))``. Sixty one-second observations
    ending at each boundary is ``WindowContract.trailing_average(900, 60)``.
    """

    start_times: tuple[float, ...]
    end_times: tuple[float, ...]

    def __post_init__(self) -> None:
        for name in ("start_times", "end_times"):
            times = tuple(float(t) for t in getattr(self, name))
            _require(len(times) > 0 and all(isfinite(t) for t in times), f"{name} must be non-empty and finite")
            _require(all(a < b for a, b in zip(times, times[1:])), f"{name} must be strictly increasing")
            object.__setattr__(self, name, times)
        _require(self.start_times[-1] < self.end_times[0], "start fixing must finish before the end fixing begins")

    @classmethod
    def trailing_average(cls, window_seconds: float, samples: int, spacing: float = 1.0) -> "WindowContract":
        """``samples`` observations spaced ``spacing`` apart, the last one on each boundary."""
        _require(samples >= 1 and spacing > 0 and window_seconds > samples * spacing, "window too short for the averages")
        back = [-(samples - 1 - i) * spacing for i in range(samples)]
        return cls(tuple(back), tuple(window_seconds + b for b in back))

    def remaining_weight(self, now: float) -> float:
        """Weight of the current index level in the expected settlement difference.

        Share of end observations still to come minus share of start observations still
        to come. It is the contract's delta in units of "per unit index move".
        """
        return _share_after(self.end_times, now) - _share_after(self.start_times, now)

    def variance_time(self, now: float) -> float:
        """Remaining variance time ``G`` in seconds: integral of squared weights after ``now``."""
        future = sorted({t for t in (*self.start_times, *self.end_times) if t > now})
        total, previous = 0.0, now
        for t in future:
            # An increment in (previous, t] reaches every observation at time >= t.
            weight = _share_from(self.end_times, t) - _share_from(self.start_times, t)
            total += weight * weight * (t - previous)
            previous = t
        return total

    def expected_difference(self, now: float, price_now: float, start_seen: Sequence[float],
                            end_seen: Sequence[float]) -> float:
        """E[end fixing - start fixing | observations so far], in price units."""
        _require(price_now > 0 and isfinite(price_now), "price_now must be positive")
        return (_expected_fixing(self.end_times, end_seen, now, price_now)
                - _expected_fixing(self.start_times, start_seen, now, price_now))

    def fair_yes(self, now: float, price_now: float, sigma: float, start_seen: Sequence[float] = (),
                 end_seen: Sequence[float] = ()) -> float:
        """Fair YES probability at ``now`` given the observations already published."""
        _require(sigma > 0 and isfinite(sigma), "sigma must be positive")
        mean = self.expected_difference(now, price_now, start_seen, end_seen)
        variance_time = self.variance_time(now)
        if variance_time <= 0:
            return 1.0 if mean >= 0 else 0.0
        return _NORMAL.cdf(mean / (sigma * price_now * sqrt(variance_time)))


def variance_time_continuous(seconds_from_start: float, window: float, average: float) -> float:
    """Closed form of ``G`` for continuous trailing averages of length ``average``.

    before the start average      window - average/3
    inside the start average      window - 2*average/3 + (average/3) * (1 - (1 - r/average)**3),  r = time to start
    between the averages          (window - t) - 2*average/3
    inside the end average        (window - t)**3 / (3 * average**2)
    """
    _require(window > average > 0, "the window must be longer than the average")
    t, left = seconds_from_start, window - seconds_from_start
    if t <= -average:
        return window - average / 3.0
    if t <= 0:
        return window - 2.0 * average / 3.0 + (average / 3.0) * (1.0 - (1.0 + t / average) ** 3)
    if left >= average:
        return left - 2.0 * average / 3.0
    return max(left, 0.0) ** 3 / (3.0 * average * average)


def settlement_disagreement(window: float, average: float) -> float:
    """P(an averaged-fixing and a point-fixing contract on one path settle differently).

    Both differences are Gaussian with correlation
    ``rho = (window - average/2) / sqrt(window * (window - average/3))``; two centred
    Gaussians have opposite signs with probability ``acos(rho) / pi``.
    """
    _require(window > average > 0, "the window must be longer than the average")
    rho = (window - average / 2.0) / sqrt(window * (window - average / 3.0))
    return acos(min(1.0, rho)) / pi


def opening_dispersion(window: float, average: float) -> float:
    """Standard deviation of the fair YES probability at the instant the window opens.

    With point fixing the contract opens at exactly one half. With trailing averages the
    strike is the mean of the previous ``average`` seconds, so the index already sits
    away from it by a Gaussian amount with variance ``average/3`` variance-seconds.
    Returned as the delta-approximate standard deviation, ``phi(0) * sd(z)``.
    """
    _require(window > average > 0, "the window must be longer than the average")
    return _phi(0.0) * sqrt((average / 3.0) / (window - 2.0 * average / 3.0))


def probit_spread(seconds_from_start: float, window: float, average: float = 0.0) -> float:
    """Standard deviation, across windows, of ``z = Phi^-1(fair YES)`` at a given time.

    Seen from before any fixing the settlement difference has variance time ``T``. With
    ``G`` of it still to come, ``z`` is Gaussian with variance ``(T - G) / G`` whatever
    the volatility. ``average = 0`` is point fixing, where this is ``t / (window - t)``.
    """
    _require(0 <= seconds_from_start < window, "the time must lie inside the window")
    if average == 0:
        total, left = window, window - seconds_from_start
    else:
        total = variance_time_continuous(-average, window, average)
        left = variance_time_continuous(seconds_from_start, window, average)
    return sqrt((total - left) / left)


def share_inside(low: float, high: float, seconds_from_start: float, window: float, average: float = 0.0) -> float:
    """Share of windows whose fair YES probability lies in ``[low, high]`` at a given time.

    No volatility is needed, so the figure can be set against market prices with nothing
    fitted. Late in the window an averaged contract is undecided far less often than a
    point contract: with 15 of 900 seconds left, 2% against 13% for ``[0.1, 0.9]``.
    """
    _require(0 < low < high < 1, "bounds must satisfy 0 < low < high < 1")
    spread = probit_spread(seconds_from_start, window, average)
    if spread == 0:
        return 1.0 if low <= 0.5 <= high else 0.0
    return _NORMAL.cdf(_NORMAL.inv_cdf(high) / spread) - _NORMAL.cdf(_NORMAL.inv_cdf(low) / spread)


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------

def _require(condition: bool, message: str) -> None:
    if not condition:
        raise WindowModelError(message)


def _share_after(times: tuple[float, ...], now: float) -> float:
    """Share of observation times strictly after ``now``."""
    return (len(times) - _count_at_or_before(times, now)) / len(times)


def _share_from(times: tuple[float, ...], t: float) -> float:
    """Share of observation times at or after ``t``."""
    return (len(times) - bisect_left(times, t)) / len(times)


def _count_at_or_before(times: tuple[float, ...], now: float) -> int:
    return bisect_right(times, now)


def _expected_fixing(times: tuple[float, ...], seen: Sequence[float], now: float, price_now: float) -> float:
    due = _count_at_or_before(times, now)
    _require(len(seen) == due, f"expected {due} published observations by now, got {len(seen)}")
    _require(all(v > 0 and isfinite(v) for v in seen), "observations must be positive")
    return (sum(seen) + (len(times) - due) * price_now) / len(times)
