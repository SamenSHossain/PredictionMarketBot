"""Explicit point-in-time forecast inputs and a normal-threshold baseline."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import hashlib
import math
from pathlib import Path


class ModelError(ValueError):
    """Invalid forecast inputs; never silently substitute a market price."""


def decimal_value(value, name: str) -> Decimal:
    if not isinstance(value, (str, Decimal)):
        raise ModelError(f"{name} must be a decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ModelError(f"Invalid {name}") from None
    if not result.is_finite():
        raise ModelError(f"{name} must be finite")
    return result


def timestamp(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        raise ModelError("Invalid ISO timestamp") from None
    if result.tzinfo is None:
        raise ModelError("Timestamps must include a timezone")
    return result


def normal_threshold_probability(mean: Decimal, stddev: Decimal, threshold: Decimal, direction: str) -> Decimal:
    """P(X > threshold) or P(X < threshold), assuming a continuous normal X.

    Inputs are in the same units, and stddev is outcome uncertainty, not a
    confidence score. Discrete/rounded resolution rules require a different model.
    """
    if not all(v.is_finite() for v in (mean, stddev, threshold)) or stddev <= 0:
        raise ModelError("Normal inputs must be finite and stddev must be positive")
    if direction not in {"above", "below"}:
        raise ModelError("Threshold direction must be above or below")
    z = float((threshold - mean) / stddev)
    if not math.isfinite(z):
        raise ModelError("Normal threshold inputs exceed the supported numeric range")
    probability = math.erfc(z / math.sqrt(2)) / 2 if direction == "above" else math.erfc(-z / math.sqrt(2)) / 2
    return Decimal(str(probability))


@dataclass(frozen=True)
class Forecast:
    as_of: datetime
    source: str
    probability_yes: Decimal


class ForecastSeries:
    def __init__(self, ticker: str, forecasts: list[Forecast]):
        if not isinstance(ticker, str) or not ticker.strip() or not forecasts:
            raise ModelError("A ticker and at least one forecast are required")
        if any(a.as_of >= b.as_of for a, b in zip(forecasts, forecasts[1:])):
            raise ModelError("Forecast times must be strictly increasing without duplicates")
        for forecast in forecasts:
            if not forecast.source.strip() or not forecast.probability_yes.is_finite() or not 0 <= forecast.probability_yes <= 1:
                raise ModelError("Forecast needs a source and a probability between zero and one")
        self.ticker = ticker
        self.forecasts = forecasts
        self.times = [forecast.as_of for forecast in forecasts]
        self.sha256 = None

    def at(self, observed_at: datetime, max_age_seconds: float) -> Forecast | None:
        index = bisect_right(self.times, observed_at) - 1
        if index < 0:
            return None
        forecast = self.forecasts[index]
        return forecast if (observed_at - forecast.as_of).total_seconds() <= max_age_seconds else None

    @classmethod
    def load(cls, path: Path) -> "ForecastSeries":
        try:
            with path.open("rb") as handle:
                raw = handle.read(5_000_001)
            if len(raw) > 5_000_000:
                raise ModelError("Forecast file exceeds the 5 MB limit")
            payload = json.loads(raw)
            if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
                raise ModelError("Unsupported forecast schema")
            forecasts = []
            for row in payload["forecasts"]:
                model = row["model"]
                if model["type"] == "probability":
                    probability = decimal_value(model["probability_yes"], "probability_yes")
                elif model["type"] == "normal_threshold":
                    probability = normal_threshold_probability(
                        decimal_value(model["mean"], "mean"), decimal_value(model["stddev"], "stddev"),
                        decimal_value(model["threshold"], "threshold"), model["direction"])
                else:
                    raise ModelError("Unsupported forecast model")
                forecasts.append(Forecast(timestamp(row["as_of"]), row["source"], probability))
            result = cls(payload["ticker"], forecasts)
            result.sha256 = hashlib.sha256(raw).hexdigest()
            return result
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if isinstance(exc, ModelError):
                raise
            raise ModelError("Cannot load a valid forecast file") from None
