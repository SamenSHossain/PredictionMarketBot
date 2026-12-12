"""Research-only controls against which to compare the execution quote planner."""

from dataclasses import replace
from decimal import Decimal

from kalshiquant.market_maker import QuotePolicy, QuoteState, plan_quotes
from kalshiquant.models import ModelError


STRATEGIES = {"adaptive", "fixed", "join", "cash"}


def research_quotes(snapshot: dict, inventory: Decimal, policy: QuotePolicy,
                    state: QuoteState, strategy: str, *, probability_yes: Decimal | None = None,
                    source: str | None = None) -> tuple[dict, QuoteState]:
    if strategy not in STRATEGIES:
        raise ModelError("Unknown research strategy")
    if strategy == "cash":
        return {"action": "pause", "reason": "cash_control", "legs": []}, state
    if strategy == "adaptive":
        return plan_quotes(snapshot, inventory, policy, state, probability_yes=probability_yes, source=source)
    # Disable smoothing, skew and volatility widening for simple controls.
    baseline = replace(policy, reference_mode="midpoint", alpha=Decimal("1"),
                       inventory_skew=Decimal("0"), inventory_edge_relief=Decimal("0"), volatility_multiplier=Decimal("0"),
                       max_reference_jump=Decimal("1"))
    plan, next_state = plan_quotes(snapshot, inventory, baseline, state)
    if strategy == "fixed" or plan["reason"] not in {"quotes_ready", "no_safe_quotes"}:
        return plan, next_state
    # Joining is a fill benchmark. It intentionally makes no minimum-edge claim.
    # It is unavailable to the demo runner and still obeys book/inventory guards.
    legs = []
    for side, yes_price, sign in (("yes", plan["external_bid"], 1), ("no", plan["external_ask"], -1)):
        if not 0 < yes_price < 1 or abs(inventory + sign * policy.quantity) > policy.max_inventory:
            continue
        legs.append({"side": side, "yes_price": yes_price,
                     "price": yes_price if side == "yes" else 1 - yes_price, "quantity": policy.quantity})
    return {**plan, "reason": "join_benchmark", "action": "quote" if legs else "pause", "legs": legs}, next_state
