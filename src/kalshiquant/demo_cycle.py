"""A bounded forecast-to-demo IOC bridge; each call can submit at most one order."""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from kalshiquant.demo_api import ExecutionError, identifier
from kalshiquant.execution import DemoExecutor
from kalshiquant.market_data import MarketDataClient, MarketDataError
from kalshiquant.models import ForecastSeries, timestamp
from kalshiquant.strategy import ResearchPolicy, choose_entry, estimated_fee


def run_demo_cycle(executor: DemoExecutor, ticker: str, forecast_path: Path) -> dict:
    identifier(ticker)
    series = ForecastSeries.load(forecast_path)
    if series.ticker != ticker:
        raise ExecutionError("Forecast ticker does not match the requested demo market")
    policy = ResearchPolicy(max_contracts=1)
    try:
        snapshot = MarketDataClient(executor.client.base_url).snapshot(ticker)
    except MarketDataError:
        raise ExecutionError("Demo public market-data read failed") from None
    now = datetime.now(timezone.utc)
    observed_at = timestamp(snapshot["observed_at"])
    if not 0 <= (now - observed_at).total_seconds() <= 5:
        raise ExecutionError("Demo book observation is stale or future-dated")
    forecast = series.at(observed_at, policy.max_forecast_age_seconds)
    if forecast is None:
        return {"action": "no_trade", "reason": "no_available_fresh_forecast", "demo": True}
    decision = choose_entry(forecast.probability_yes, snapshot["normalized"], policy)
    if decision["action"] == "no_trade":
        return {**decision, "demo": True}
    # This first bridge submits only whole-cent limits, rounding the outcome
    # price downward so rounding cannot spend beyond the computed limit.
    price = decision["limit_price"].quantize(Decimal("0.01"), rounding="ROUND_FLOOR")
    probability = decision["probability"]
    if probability - price - estimated_fee(price, 1, policy) < policy.min_edge:
        return {"action": "no_trade", "reason": "edge_below_threshold", "demo": True}
    valid_until = min(observed_at.timestamp() + 5, forecast.as_of.timestamp() + policy.max_forecast_age_seconds)
    outcome = executor.place(ticker, decision["side"], 1, price, post_only=False, valid_until=valid_until)
    return {"action": decision["action"], "forecast_as_of": forecast.as_of.isoformat(),
            "forecast_source": forecast.source, "limit_price": str(price), "result": outcome, "demo": True}
