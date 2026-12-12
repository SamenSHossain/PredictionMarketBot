"""Explicit queue assumptions for offline maker fills; no cancellation credit."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING

from kalshiquant.models import ModelError


ZERO = Decimal("0")
COUNT_TICK = Decimal("0.01")
QUEUE_MODELS = {"strict", "price_levels"}


@dataclass
class FillQueue:
    limit: Decimal
    levels: dict[Decimal, Decimal]
    model: str

    @classmethod
    def from_book(cls, levels: list, limit: Decimal, multiplier: Decimal, model: str):
        if model not in QUEUE_MODELS:
            raise ModelError("Queue model must be strict or price_levels")
        ahead = {}
        for price, quantity in levels:
            price, quantity = Decimal(price), Decimal(quantity)
            if price >= limit:
                ahead[price] = ahead.get(price, ZERO) + quantity
        if model == "strict":
            ahead = {limit: sum(ahead.values(), ZERO)}
        # Round every estimated level upward; never invent fractional priority.
        ahead = {price: (quantity * multiplier / COUNT_TICK).to_integral_value(rounding=ROUND_CEILING) * COUNT_TICK
                 for price, quantity in ahead.items()}
        return cls(limit, ahead, model)

    def consume(self, price: Decimal, quantity: Decimal) -> tuple[Decimal, Decimal]:
        """Return queue consumed and remaining volume eligible to fill our bid.

        Prices use the selected outcome's bid axis (YES or complementary NO).
        A better-price print can only reduce its exact observed price level.
        A print reaching our limit must clear all remaining ahead volume first.
        """
        if price > self.limit:
            if self.model == "strict":
                return ZERO, ZERO
            consumed = min(self.levels.get(price, ZERO), quantity)
            if consumed:
                self.levels[price] -= consumed
            return consumed, ZERO
        remaining = quantity
        for level in sorted(self.levels, reverse=True):
            consumed = min(self.levels[level], remaining)
            self.levels[level] -= consumed
            remaining -= consumed
            if remaining == 0:
                break
        return quantity - remaining, remaining
