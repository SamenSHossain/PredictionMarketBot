"""Pure inventory-aware, fee-aware two-sided quoting baseline."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from kalshiquant.market_data import normalize_orderbook
from kalshiquant.models import ModelError, decimal_value, timestamp
from kalshiquant.strategy import ResearchPolicy, estimated_fee


@dataclass(frozen=True)
class QuotePolicy:
    reference_mode: str = "microprice"
    quantity: int = 1
    min_half_spread: Decimal = Decimal("0.03")
    min_edge: Decimal = Decimal("0.01")
    inventory_skew: Decimal = Decimal("0.01")
    inventory_edge_relief: Decimal = Decimal("0")
    max_inventory: Decimal = Decimal("2")
    alpha: Decimal = Decimal("0.25")
    volatility_multiplier: Decimal = Decimal("2")
    max_reference_jump: Decimal = Decimal("0.08")
    max_half_spread: Decimal = Decimal("0.15")
    max_book_spread: Decimal = Decimal("0.30")
    min_top_size: Decimal = Decimal("1")
    maker_fee_rate: Decimal = Decimal("0.0175")
    fee_multiplier: Decimal = Decimal("1")
    fee_rounding: Decimal = Decimal("0.01")
    min_seconds_to_close: int = 60
    # F rule 3 of the 2026-12-10 note (ADR-035): the exit leg sells an open buy at b + exit_floor
    # or beyond while fair value is no more than exit_release below b. Zero turns the floor
    # off; a release of one never gives it up. Only the offline maker, which pairs its
    # simulated fills into open buys, applies it; a close by an order the floor never priced
    # is reported as unchecked and can lock less.
    exit_floor: Decimal = Decimal("0")
    exit_release: Decimal = Decimal("1")

    def __post_init__(self):
        if self.reference_mode not in {"microprice", "midpoint"}:
            raise ModelError("Quote reference must be microprice or midpoint")
        values = (self.min_half_spread, self.min_edge, self.inventory_skew, self.inventory_edge_relief, self.max_inventory,
                  self.alpha, self.volatility_multiplier, self.max_reference_jump, self.max_half_spread,
                  self.max_book_spread, self.min_top_size, self.maker_fee_rate, self.fee_multiplier, self.fee_rounding,
                  self.exit_floor, self.exit_release)
        if any(not isinstance(value, Decimal) or not value.is_finite() or value < 0 for value in values):
            raise ModelError("Quote parameters must be finite nonnegative decimals")
        if type(self.quantity) is not int or not 1 <= self.quantity <= 10:
            raise ModelError("Quote quantity must be between one and ten whole contracts")
        if not (0 < self.alpha <= 1 and 0 < self.min_edge < 1 and 0 < self.min_half_spread <= self.max_half_spread < 1):
            raise ModelError("Invalid quote smoothing, edge, or spread bounds")
        if self.max_inventory < self.quantity or not 0 < self.max_reference_jump <= 1 or not 0 < self.max_book_spread <= 1:
            raise ModelError("Invalid inventory, jump, or book-spread limit")
        if self.min_top_size <= 0 or self.fee_rounding <= 0 or self.maker_fee_rate > 1 or self.fee_multiplier > 100:
            raise ModelError("Invalid quote depth or fee parameters")
        if self.inventory_edge_relief > Decimal("0.10"):
            raise ModelError("Inventory edge relief cannot exceed ten cents per contract")
        if type(self.min_seconds_to_close) is not int or self.min_seconds_to_close < 5:
            raise ModelError("The market-close buffer must be at least five seconds")
        if self.exit_floor > Decimal("0.50") or self.exit_release > 1:
            raise ModelError("The exit floor cannot exceed fifty cents nor its release one dollar")

    def fee_policy(self) -> ResearchPolicy:
        return ResearchPolicy(max_contracts=self.quantity, min_edge=self.min_edge, slippage=Decimal("0"),
                              fee_rate=self.maker_fee_rate, fee_multiplier=self.fee_multiplier,
                              fee_rounding=self.fee_rounding)


@dataclass(frozen=True)
class QuoteState:
    reference: Decimal | None = None
    previous_raw: Decimal | None = None
    volatility: Decimal = Decimal("0")


def wire(value):
    """Keep exact money/probability values as decimal strings in reports."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {key: wire(item) for key, item in value.items()}
    if isinstance(value, list):
        return [wire(item) for item in value]
    return value


def external_book(snapshot: dict, own_orders: list[dict]) -> dict:
    """Remove our visible resting size before deriving a market reference."""
    normalize_orderbook(snapshot["orderbook_response"])
    result = deepcopy(snapshot)
    for side, name in (("yes", "yes_dollars"), ("no", "no_dollars")):
        owned = {}
        for row in own_orders:
            if row["ticker"] == snapshot["ticker"] and row["side"] == side and row["state"] in {"open", "cancel_pending"}:
                price = Decimal(row["price"])
                owned[price] = owned.get(price, Decimal("0")) + Decimal(row["remaining"])
        levels = {}
        for price, size in snapshot["orderbook_response"]["orderbook_fp"][name]:
            p = Decimal(price)
            levels[p] = levels.get(p, Decimal("0")) + Decimal(size)
        result["orderbook_response"]["orderbook_fp"][name] = [
            [str(price), str(max(Decimal("0"), size - owned.get(price, Decimal("0"))))]
            for price, size in sorted(levels.items()) if size > owned.get(price, Decimal("0"))]
    result["normalized"] = normalize_orderbook(result["orderbook_response"])
    return result


def plan_quotes(snapshot: dict, inventory: Decimal, policy: QuotePolicy | None = None,
                state: QuoteState | None = None, *, probability_yes: Decimal | None = None,
                source: str | None = None) -> tuple[dict, QuoteState]:
    policy = policy or QuotePolicy()
    state = state or QuoteState()
    if not isinstance(inventory, Decimal) or not inventory.is_finite():
        raise ModelError("Inventory must be a finite decimal")
    def pause(reason):
        return {"action": "pause", "reason": reason, "legs": [], "inventory": inventory}, state

    market = snapshot.get("market", {})
    if market.get("status") not in {"active", "open"}:
        return pause("market_not_active")
    try:
        notional = decimal_value(market.get("notional_value_dollars"), "contract_notional")
    except ModelError:
        return pause("unsupported_contract_notional")
    if notional != 1:
        return pause("unsupported_contract_notional")
    if not market.get("close_time") or (timestamp(market["close_time"]) - timestamp(snapshot["observed_at"])).total_seconds() < policy.min_seconds_to_close:
        return pause("market_close_buffer")
    quotes = normalize_orderbook(snapshot["orderbook_response"])
    if quotes["yes_bid"] is None or quotes["yes_ask"] is None:
        return pause("missing_external_quote_side")
    bid, ask = Decimal(quotes["yes_bid"]), Decimal(quotes["yes_ask"])
    if ask <= bid:
        return pause("locked_or_crossed_book")
    if ask - bid > policy.max_book_spread:
        return pause("book_spread_too_wide")
    book = snapshot["orderbook_response"]["orderbook_fp"]
    bid_size = sum((Decimal(q) for p, q in book["yes_dollars"] if Decimal(p) == bid), Decimal("0"))
    ask_size = sum((Decimal(q) for p, q in book["no_dollars"] if Decimal(p) == 1 - ask), Decimal("0"))
    if min(bid_size, ask_size) < policy.min_top_size:
        return pause("insufficient_external_depth")
    if probability_yes is None:
        if policy.reference_mode == "midpoint":
            raw = (ask + bid) / 2
            source = "book_midpoint"
        else:
            raw = (ask * bid_size + bid * ask_size) / (bid_size + ask_size)
            source = "book_microprice"
    else:
        if not probability_yes.is_finite() or not 0 <= probability_yes <= 1:
            raise ModelError("External probability must be between zero and one")
        raw = probability_yes
        source = source or "external_forecast"
    change = abs(raw - state.previous_raw) if state.previous_raw is not None else Decimal("0")
    volatility = policy.alpha * change + (1 - policy.alpha) * state.volatility
    reference = (policy.alpha * raw + (1 - policy.alpha) * state.reference) if state.reference is not None else raw
    next_state = QuoteState(reference, raw, volatility)
    if change > policy.max_reference_jump:
        # Withdraw once and reset the center rather than carrying a stale quote
        # through a discontinuous move in the reference.
        return {"action": "pause", "reason": "reference_jump", "legs": [], "inventory": inventory}, QuoteState(raw, raw, volatility)
    fee_policy = policy.fee_policy()
    fee = estimated_fee(reference, policy.quantity, fee_policy) / policy.quantity
    half_spread = max(policy.min_half_spread, policy.volatility_multiplier * volatility + fee + policy.min_edge)
    if half_spread > policy.max_half_spread:
        return {"action": "pause", "reason": "volatility_too_high", "legs": [], "inventory": inventory}, next_state
    reservation = reference - inventory * policy.inventory_skew
    tick = Decimal("0.01")
    target_bid = min(reservation - half_spread, ask - tick).quantize(tick, rounding=ROUND_FLOOR)
    target_ask = max(reservation + half_spread, bid + tick).quantize(tick, rounding=ROUND_CEILING)
    legs = []
    # Quotes always use a YES-price axis. The execution adapter expresses an ask
    # as buying the complementary NO contract at (1 - yes_ask).
    for side, yes_price, direction in (("yes", target_bid, -tick), ("no", target_ask, tick)):
        if (side == "yes" and inventory + policy.quantity > policy.max_inventory
                or side == "no" and inventory - policy.quantity < -policy.max_inventory):
            continue
        reducing = (policy.quantity <= abs(inventory) and
                    (side == "no" and inventory > 0 or side == "yes" and inventory < 0))
        relief = (policy.inventory_edge_relief * min(abs(inventory) / policy.max_inventory, Decimal("1"))
                  if reducing else Decimal("0"))
        required_edge = policy.min_edge - relief
        for _ in range(100):
            if not 0 < yes_price < 1:
                break
            price = yes_price if side == "yes" else 1 - yes_price
            fair = reference if side == "yes" else 1 - reference
            estimated = estimated_fee(price, policy.quantity, fee_policy)
            edge = fair - price - estimated / policy.quantity
            if edge >= required_edge:
                legs.append({"side": side, "yes_price": yes_price, "price": price,
                             "quantity": policy.quantity, "estimated_fee": estimated, "estimated_edge": edge,
                             "risk_reducing": reducing, "minimum_required_edge": required_edge})
                break
            yes_price += direction
    return {"action": "quote" if legs else "pause", "reason": "quotes_ready" if legs else "no_safe_quotes",
            "source": source, "raw_reference": raw, "reference": reference, "reservation_price": reservation,
            "volatility": volatility, "half_spread": half_spread, "inventory": inventory,
            "external_bid": bid, "external_ask": ask, "legs": legs}, next_state


def exit_floor(plan: dict, entries: list[tuple[Decimal, Decimal]], entry_side: str,
               policy: QuotePolicy) -> tuple[dict, list[int]]:
    """Hold the exit of every open buy at least ``exit_floor`` beyond its price (ADR-035).

    ``entries`` are the open (unpaired) buys of ``entry_side`` as (price, open quantity),
    oldest first, each price on its own outcome's axis. Their exit is the leg that buys
    the other outcome: a YES bought at b is closed by a NO bought at 1 - b - floor or
    less (rounded down to the cent), which is a YES sale at b + floor or more. A buy
    whose outcome's fair value (the plan's reference) is more than ``exit_release``
    below its price is released and takes any exit price. The test is repeated every
    round, so the floor returns if fair value recovers.

    With a released buy the leg keeps the planner's price. Otherwise it keeps that price
    when it already clears the floor of the cheapest open buy, is moved to that floor,
    or is dropped, holding the buys, when no price above zero is left. The leg closes
    only the buys its price clears: released buys oldest first, then the others
    cheapest first (ties to the oldest). Its quantity is cut to their open quantity, so
    no buy it closes is sold inside its floor. Its estimated fee and edge are for the
    planner's quantity, not the cut one; a leg moved to the floor gets those of its new
    price.

    Returns the plan and the indices in ``entries`` of the buys the exit closes, in
    closing order: empty when no exit leg was planned or it was dropped. The leg records
    ``exit_basis`` (quote, floor, released), the price of the first buy it closes, and
    the planner's own price and quantity. With the floor off the plan is unchanged.
    """
    if entry_side not in {"yes", "no"}:
        raise ModelError("Entries must be YES or NO buys")
    exit_side = "no" if entry_side == "yes" else "yes"
    leg = next((leg for leg in plan.get("legs", []) if leg["side"] == exit_side), None)
    if policy.exit_floor == 0 or not entries or leg is None:
        return plan, []
    # A plan without a reference gives no fair value: nothing is released, the floor still holds.
    reference = plan.get("reference")
    fair = None if reference is None else reference if entry_side == "yes" else 1 - reference
    released = [] if fair is None else [index for index, (price, _) in enumerate(entries)
                                        if fair < price - policy.exit_release]
    tick = Decimal("0.01")

    def floor_price(price):  # the highest exit price that still sells a buy at ``price`` beyond its floor
        return (1 - price - policy.exit_floor).quantize(tick, rounding=ROUND_FLOOR)

    moved = dict(leg)
    if released:
        basis = "released"
    else:
        cheapest = min(range(len(entries)), key=lambda position: (entries[position][0], position))
        cap = floor_price(entries[cheapest][0])
        if leg["price"] <= cap:
            basis = "quote"
        elif cap <= 0:
            others = [other for other in plan["legs"] if other is not leg]
            return {**plan, "legs": others, "action": "quote" if others else "pause",
                    "exit_floor_held": {"entry_price": entries[cheapest][0], "quote_price": leg["price"]}}, []
        else:
            basis = "floor"
            quantity = int(leg["quantity"]) if Decimal(leg["quantity"]) == int(leg["quantity"]) else policy.quantity
            fee = estimated_fee(cap, quantity, policy.fee_policy())
            moved.update(price=cap, yes_price=cap if exit_side == "yes" else 1 - cap, estimated_fee=fee,
                         estimated_edge=None if fair is None else 1 - fair - cap - fee / quantity)
    cleared = sorted((index for index, (price, _) in enumerate(entries)
                      if index not in released and floor_price(price) >= moved["price"]),
                     key=lambda position: (entries[position][0], position))
    closing = released + cleared
    open_quantity = sum((entries[index][1] for index in closing), Decimal("0"))
    if Decimal(leg["quantity"]) > open_quantity:
        moved["quantity"] = open_quantity
    moved.update(exit_basis=basis, exit_entry_price=entries[closing[0]][0], quote_price=leg["price"],
                 quote_quantity=leg["quantity"])
    # Keep the planner's order of legs: placement reserves cash in that order.
    return {**plan, "legs": [moved if other is leg else other for other in plan["legs"]]}, closing
