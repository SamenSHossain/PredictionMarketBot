"""Hypothetical exit at displayed bid depth; no account or order access."""

from decimal import Decimal, ROUND_FLOOR

from kalshiquant.fees import rounded_cash_change
from kalshiquant.market_data import normalize_orderbook
from kalshiquant.models import ModelError


ZERO = Decimal("0")


def midpoint_value(cash: Decimal, holdings: dict[str, Decimal], midpoint: Decimal | None) -> Decimal | None:
    """Matched $1 YES/NO pairs have known payout value even without a quote."""
    if holdings["yes"] == holdings["no"]:
        return cash + holdings["yes"]
    if midpoint is None:
        return None
    return cash + holdings["yes"] * midpoint + holdings["no"] * (1 - midpoint)


def estimate_exit(book: dict, holdings: dict[str, Decimal], fee_rate: Decimal, multiplier: Decimal,
                  precision: Decimal, *, market_open: bool = True) -> dict:
    if (set(holdings) != {"yes", "no"} or any(not isinstance(v, Decimal) or not v.is_finite()
            or v < 0 or v % Decimal("0.01") for v in holdings.values())):
        raise ModelError("Exit holdings must be nonnegative quantities in hundredths")
    if (any(not isinstance(v, Decimal) or not v.is_finite() for v in (fee_rate, multiplier, precision))
            or not 0 <= fee_rate <= 1 or not 0 <= multiplier <= 100 or not 0 < precision <= 1):
        raise ModelError("Invalid exit fee assumptions")
    quotes = normalize_orderbook(book)
    crossed = (quotes["yes_bid"] is not None and quotes["yes_ask"] is not None
               and Decimal(quotes["yes_bid"]) >= Decimal(quotes["yes_ask"]))
    remaining, fills = dict(holdings), []
    proceeds = fees = ZERO
    if market_open and not crossed:
        for side in ("yes", "no"):
            levels = {}
            for price, quantity in book["orderbook_fp"][side + "_dollars"]:
                price, quantity = Decimal(price), Decimal(quantity)
                levels[price] = levels.get(price, ZERO) + quantity
            for price in sorted(levels, reverse=True):
                if remaining[side] == 0:
                    break
                if price <= 0:
                    continue
                capacity = (levels[price] / Decimal("0.01")).to_integral_value(rounding=ROUND_FLOOR) * Decimal("0.01")
                quantity = min(capacity, remaining[side])
                if quantity == 0:
                    continue
                gross = price * quantity
                raw_fee = fee_rate * multiplier * quantity * price * (1 - price)
                charge = rounded_cash_change(gross, raw_fee, precision)
                remaining[side] -= quantity
                proceeds += charge["cash_change"]
                fees += charge["fee"]
                fills.append({"side": side, "price": price, "quantity": quantity, "gross_revenue": gross,
                              "net_proceeds": charge["cash_change"], "fee": charge["fee"]})
    return {"complete": all(value == 0 for value in remaining.values()), "net_proceeds": proceeds,
            "fees": fees, "remaining": remaining, "fills": fills, "assumed_fee_rate": fee_rate,
            "fee_multiplier": multiplier, "market_open": market_open, "crossed_book": crossed,
            "assumption": "Displayed depth survives until exit; one aggregate fill per price level, no rebates or collateral netting."}
