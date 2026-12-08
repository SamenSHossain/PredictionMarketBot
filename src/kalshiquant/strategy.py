"""Pure fee-adjusted decisions for buying standard $1 binary contracts."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING

from kalshiquant.models import ModelError


@dataclass(frozen=True)
class ResearchPolicy:
    bankroll: Decimal = Decimal("100")
    max_contracts: int = 10
    min_edge: Decimal = Decimal("0.02")
    slippage: Decimal = Decimal("0.02")
    fee_rate: Decimal = Decimal("0.07")
    fee_multiplier: Decimal = Decimal("1")
    fee_rounding: Decimal = Decimal("0.01")
    max_forecast_age_seconds: int = 300
    max_execution_gap_seconds: int = 30

    def __post_init__(self):
        for value in (self.bankroll, self.min_edge, self.slippage, self.fee_rate, self.fee_multiplier, self.fee_rounding):
            if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
                raise ModelError("Policy decimal values must be finite and nonnegative")
        if self.bankroll <= 0 or self.fee_rounding <= 0 or not 0 < self.min_edge < 1 or self.slippage >= 1:
            raise ModelError("Invalid bankroll, rounding, edge, or slippage policy")
        if self.fee_rate > 1 or self.fee_multiplier > 100:
            raise ModelError("Fee settings exceed the supported range")
        if type(self.max_contracts) is not int or not 1 <= self.max_contracts <= 10000:
            raise ModelError("max_contracts must be between 1 and 10000")
        for seconds in (self.max_forecast_age_seconds, self.max_execution_gap_seconds):
            if type(seconds) is not int or seconds <= 0:
                raise ModelError("Age and execution-gap limits must be positive integer seconds")


def estimated_fee(price: Decimal, quantity: int, policy: ResearchPolicy) -> Decimal:
    """Configurable conservative fee estimate, rounded on total cost.

    General formula is rate * multiplier * quantity * price * (1-price).
    The default cent quantum is a research assumption, not a promise of billing
    accuracy. Series-specific rates/rounding must be supplied when applicable.
    """
    if not price.is_finite() or not 0 <= price <= 1 or type(quantity) is not int or quantity < 1:
        raise ModelError("Fee calculation needs a valid price and positive integer quantity")
    raw = policy.fee_rate * policy.fee_multiplier * quantity * price * (1 - price)
    if raw == 0:
        return Decimal("0")
    cost = price * quantity
    rounded = ((cost + raw) / policy.fee_rounding).to_integral_value(rounding=ROUND_CEILING) * policy.fee_rounding
    return rounded - cost


def choose_entry(probability_yes: Decimal, quotes: dict, policy: ResearchPolicy) -> dict:
    """Select a side only if conservative unit economics clear the threshold."""
    if not probability_yes.is_finite() or not 0 <= probability_yes <= 1:
        raise ModelError("Probability must be between zero and one")
    bid = Decimal(quotes["yes_bid"]) if quotes["yes_bid"] is not None else None
    ask = Decimal(quotes["yes_ask"]) if quotes["yes_ask"] is not None else None
    if bid is None or ask is None:
        return {"action": "no_trade", "reason": "missing_quote_side"}
    if not all(v.is_finite() and 0 <= v <= 1 for v in (bid, ask)) or ask < bid:
        return {"action": "no_trade", "reason": "invalid_or_crossed_book"}
    candidates = []
    for side, probability, price in [("yes", probability_yes, ask), ("no", 1 - probability_yes, 1 - bid)]:
        limit_price = price + policy.slippage
        if limit_price >= 1:
            continue
        fee = estimated_fee(limit_price, policy.max_contracts, policy)
        edge = probability - limit_price - fee / policy.max_contracts
        candidates.append({"action": "buy_" + side, "side": side, "probability": probability,
                           "limit_price": limit_price, "conservative_edge": edge})
    if not candidates:
        return {"action": "no_trade", "reason": "price_outside_limit"}
    best = max(candidates, key=lambda item: item["conservative_edge"])
    if best["conservative_edge"] < policy.min_edge:
        return {"action": "no_trade", "reason": "edge_below_threshold"}
    return best
