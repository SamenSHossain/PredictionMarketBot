"""One-entry, cash-limited next-observation simulation; never sends orders."""

from collections import Counter
from dataclasses import asdict
from decimal import Decimal, ROUND_FLOOR
import hashlib
from pathlib import Path

from kalshiquant.models import ForecastSeries, ModelError, decimal_value, timestamp
from kalshiquant.research import replay_recording
from kalshiquant.strategy import ResearchPolicy, choose_entry, estimated_fee


def _strings(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {key: _strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_strings(item) for item in value]
    return value


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _market_unavailable(row: dict) -> str | None:
    if row["market_status"] not in {"active", "open"}:
        return "market_not_active"
    try:
        notional = decimal_value(row["contract_notional"], "contract notional")
    except ModelError:
        return "unsupported_contract_notional"
    if notional != 1:
        return "unsupported_contract_notional"
    if not row["market_close_time"]:
        return "missing_market_close_time"
    if timestamp(row["observed_at"]) >= timestamp(row["market_close_time"]):
        return "market_closed"
    if row["yes_bid"] is None or row["yes_ask"] is None:
        return "missing_quote_side"
    if Decimal(row["yes_ask"]) < Decimal(row["yes_bid"]):
        return "crossed_book"
    return None


def _fill(pending: dict, row: dict, policy: ResearchPolicy) -> tuple[dict | None, str | None]:
    elapsed = (timestamp(row["observed_at"]) - pending["observed_at"]).total_seconds()
    if row["sequence"] != pending["sequence"] + 1 or not 0 < elapsed <= policy.max_execution_gap_seconds:
        return None, "execution_observation_gap"
    forecast = pending["forecast"]
    if (timestamp(row["observed_at"]) - forecast.as_of).total_seconds() > policy.max_forecast_age_seconds:
        return None, "forecast_expired_before_execution"
    side = pending["side"]
    price = Decimal(row["yes_ask"]) if side == "yes" else 1 - Decimal(row["yes_bid"])
    if price > pending["limit_price"]:
        return None, "price_moved_beyond_limit"
    quantity = min(policy.max_contracts, int(Decimal(row[side + "_ask_size"]).to_integral_value(rounding=ROUND_FLOOR)))
    if quantity < 1:
        return None, "insufficient_displayed_size"
    # Cost is monotonic in size; find an affordable whole-contract quantity.
    low, high = 0, quantity
    while low < high:
        middle = (low + high + 1) // 2
        cost = price * middle + estimated_fee(price, middle, policy)
        if cost <= policy.bankroll:
            low = middle
        else:
            high = middle - 1
    quantity = low
    if quantity == 0:
        return None, "insufficient_cash"
    fee = estimated_fee(price, quantity, policy)
    probability = forecast.probability_yes if side == "yes" else 1 - forecast.probability_yes
    edge = probability - price - fee / quantity
    if edge < policy.min_edge:
        return None, "execution_edge_below_threshold"
    cost = price * quantity + fee
    return {
        "signal_sequence": pending["sequence"], "fill_sequence": row["sequence"],
        "observed_at": row["observed_at"], "side": side, "quantity": quantity,
        "price": price, "fee": fee, "total_cost": cost, "net_edge_per_contract": edge,
        "forecast_as_of": forecast.as_of.isoformat(), "forecast_source": forecast.source,
        "probability_of_winning": probability, "model_expected_pnl": probability * quantity - cost,
    }, None


def evaluate_recording(recording_path: Path, forecast_path: Path, policy: ResearchPolicy) -> dict:
    replay = replay_recording(recording_path, with_market_context=True)
    forecasts = ForecastSeries.load(forecast_path)
    if forecasts.ticker != replay["ticker"]:
        raise ModelError("Forecast ticker does not match the recording")
    pending = position = None
    decisions = []
    reasons: Counter[str] = Counter()
    for row in replay["observations"]:
        sequence = row["sequence"]
        if position is not None:
            continue
        unavailable = _market_unavailable(row)
        if unavailable:
            pending = None
            reasons[unavailable] += 1
            decisions.append({"sequence": sequence, "action": "no_trade", "reason": unavailable})
            continue
        if pending is not None:
            position, reason = _fill(pending, row, policy)
            pending = None
            if position is not None:
                decisions.append({"sequence": sequence, "action": "simulated_fill"})
                continue
            reasons[reason] += 1
            decisions.append({"sequence": sequence, "action": "order_not_filled", "reason": reason})
        observed_at = timestamp(row["observed_at"])
        forecast = forecasts.at(observed_at, policy.max_forecast_age_seconds)
        if forecast is None:
            reasons["no_available_fresh_forecast"] += 1
            decisions.append({"sequence": sequence, "action": "no_trade", "reason": "no_available_fresh_forecast"})
            continue
        entry = choose_entry(forecast.probability_yes, row, policy)
        decisions.append({"sequence": sequence, **entry, "forecast_as_of": forecast.as_of.isoformat(),
                          "forecast_source": forecast.source})
        if entry["action"] == "no_trade":
            reasons[entry["reason"]] += 1
        else:
            pending = {**entry, "sequence": sequence, "observed_at": observed_at, "forecast": forecast}
    if pending is not None:
        reasons["no_next_observation"] += 1
        decisions.append({"sequence": pending["sequence"], "action": "order_not_filled", "reason": "no_next_observation"})
    cost = position["total_cost"] if position else Decimal("0")
    cash = policy.bankroll - cost
    scenarios = {}
    for outcome in ("yes", "no"):
        payout = Decimal(position["quantity"]) if position and position["side"] == outcome else Decimal("0")
        scenarios[outcome] = {"payout": payout, "ending_cash": cash + payout, "net_pnl": payout - cost}
    collection = {key: value for key, value in replay.items() if key != "observations"}
    return _strings({
        "schema_version": 1, "ticker": replay["ticker"], "mode": "one_entry_next_observation_taker_simulation",
        "inputs": {"recording_sha256": _sha256(recording_path), "forecasts_sha256": _sha256(forecast_path)},
        "policy": asdict(policy), "collection": collection,
        "decisions": decisions, "no_trade_or_no_fill_reasons": dict(reasons),
        "position": position, "cash_remaining": cash,
        "model_expected_pnl": position["model_expected_pnl"] if position else Decimal("0"),
        "settlement_scenarios": scenarios,
        "assumptions": ["At most one entry; held to settlement, with no exit trades.",
                        "A signal can fill only on the immediately following recorded attempt.",
                        "Whole contracts only; limited by displayed top-level size and starting cash.",
                        "Displayed liquidity may disappear before a real order arrives.",
                        "Settlement cases are scenarios, not observed results or realized profit."]})
