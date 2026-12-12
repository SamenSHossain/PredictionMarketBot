"""Offline maker simulation with explicit queues, latency, cash and data gaps."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import timedelta
from decimal import Decimal
import hashlib
from pathlib import Path
from statistics import median

from kalshiquant.capture import CaptureError, normalize_trade, read_capture
from kalshiquant.fill_queue import FillQueue, QUEUE_MODELS
from kalshiquant.fees import rounded_cash_change
from kalshiquant.liquidation import estimate_exit, midpoint_value
from kalshiquant.market_data import normalize_orderbook
from kalshiquant.market_maker import QuotePolicy, QuoteState, exit_floor, wire
from kalshiquant.models import ForecastSeries, ModelError, timestamp
from kalshiquant.research_quotes import STRATEGIES, research_quotes


ZERO = Decimal("0")
EXIT_KEYS = ("closes", "exit_basis", "exit_entry_price", "quote_price", "quote_quantity")


@dataclass(frozen=True)
class SimulationPolicy:
    queue_model: str = "strict"
    bankroll: Decimal = Decimal("100")
    latency_seconds: Decimal = Decimal("1")
    queue_multiplier: Decimal = Decimal("1")
    fee_rounding: Decimal = Decimal("0.0001")
    max_gross_contracts: Decimal = Decimal("10")
    loss_stop: Decimal = Decimal("0")
    exit_fee_rate: Decimal = Decimal("0.07")
    quote_ttl_seconds: int = 30
    max_observation_gap_seconds: int = 30
    markout_seconds: int = 10
    max_markout_delay_seconds: int = 5
    max_forecast_age_seconds: int = 300

    def __post_init__(self):
        if not isinstance(self.queue_model, str) or self.queue_model not in QUEUE_MODELS:
            raise ModelError("Queue model must be strict or price_levels")
        values = (self.bankroll, self.latency_seconds, self.queue_multiplier,
                  self.fee_rounding, self.max_gross_contracts, self.loss_stop, self.exit_fee_rate)
        if any(not isinstance(v, Decimal) or not v.is_finite() for v in values):
            raise ModelError("Simulation parameters must be finite decimals")
        if not (0 < self.bankroll <= 1000000 and 0 <= self.latency_seconds <= 30
                and 1 <= self.queue_multiplier <= 100 and 0 < self.fee_rounding <= 1
                and 0 < self.max_gross_contracts <= 10000 and 0 <= self.loss_stop <= self.bankroll
                and 0 <= self.exit_fee_rate <= 1):
            raise ModelError("Simulation bankroll, latency, queue, fee or gross limit is out of range")
        for value in (self.quote_ttl_seconds, self.max_observation_gap_seconds, self.markout_seconds,
                      self.max_markout_delay_seconds):
            if type(value) is not int or not 1 <= value <= 300:
                raise ModelError("Simulation time limits must be whole seconds between 1 and 300")
        if type(self.max_forecast_age_seconds) is not int or not 1 <= self.max_forecast_age_seconds <= 86400:
            raise ModelError("Forecast age must be between one second and one day")


def fill_fee(price, quantity, quotes: QuotePolicy, policy: SimulationPolicy):
    cost = price * quantity
    raw = quotes.maker_fee_rate * quotes.fee_multiplier * quantity * price * (1 - price)
    return rounded_cash_change(-cost, raw, policy.fee_rounding)["fee"]


def backtest_maker(path: Path, quotes: QuotePolicy | None = None,
                   policy: SimulationPolicy | None = None, *, strategy: str = "adaptive",
                   start_frame: int = 0, end_frame: int | None = None, forecast_path: Path | None = None) -> dict:
    quotes, policy = quotes or QuotePolicy(), policy or SimulationPolicy()
    if strategy not in STRATEGIES:
        raise ModelError("Unknown research strategy")
    if forecast_path is not None and strategy != "adaptive":
        raise ModelError("External forecasts apply only to the adaptive strategy; run controls without them")
    forecasts = ForecastSeries.load(forecast_path) if forecast_path else None
    forecast_observations = []
    if (type(start_frame) is not int or start_frame < 0 or
            end_frame is not None and (type(end_frame) is not int or end_frame <= start_frame)):
        raise ModelError("Invalid evaluation frame range")
    cash = policy.bankroll
    held = {"yes": ZERO, "no": ZERO}
    active, seen, fills, decisions = {}, {}, [], {}
    state = QuoteState()
    frames = errors = gaps = late = trade_count = replacements = expired = 0
    previous_observed = first_observed = last_snapshot = start = footer = None
    gap_pending = False
    total_fees = ZERO
    trade_filters = dict.fromkeys(("data_gap", "response_overlap", "no_quote", "latency", "expired", "price_not_reached",
                                  "better_price_queue", "queue_only", "fills"), 0)
    queue_consumed = ZERO
    evaluated_frames = 0
    equity_curve = []
    peak_equity = policy.bankroll
    max_drawdown = max_inventory = ZERO
    loss_stop_triggered_at = None
    risk_legs_suppressed = 0
    partial_reduction_quotes = 0
    digest = hashlib.sha256()
    exposure_last_time = None
    inventory_abs_seconds = time_at_inventory_limit_seconds = ZERO
    # Unpaired buys, oldest first, all of one outcome: a fill of the other outcome closes
    # them (ADR-035). They price the exit floor and give the round-trip records.
    open_entries, trips = [], []
    entry_sequence = 0
    floor_counts = dict.fromkeys(("quote", "floor", "released", "held"), 0)
    floor_capped = 0

    def pair_fill(side, price, quantity, fee, executed, trade_id, closes, basis):
        """Close open buys of the other outcome.

        An exit priced by the floor closes only the buys it was priced for, in its order;
        its quantity never exceeds theirs. Any other fill closes the oldest first.
        """
        nonlocal entry_sequence
        opposite = "no" if side == "yes" else "yes"
        fee_each = fee / quantity
        remaining = quantity
        candidates = [entry for entry in open_entries if entry["side"] == opposite]
        if closes is not None:
            order = {identity: position for position, identity in enumerate(closes)}
            candidates = sorted((entry for entry in candidates if entry["id"] in order),
                                key=lambda entry: order[entry["id"]])
        for entry in candidates:
            if remaining == 0:
                break
            taken = min(remaining, entry["quantity"])
            trips.append({"entry_side": opposite, "entry_price": entry["price"], "exit_side": side, "exit_price": price,
                          "quantity": taken, "entry_at": entry["executed_at"].isoformat(),
                          "exit_at": executed.isoformat(),
                          "seconds_open": (executed - entry["executed_at"]).total_seconds(),
                          "profit_per_contract": 1 - entry["price"] - price - entry["fee_each"] - fee_each,
                          "exit_basis": basis, "entry_trade_id": entry["trade_id"], "exit_trade_id": trade_id})
            entry["quantity"] -= taken
            remaining -= taken
        if remaining > 0 and closes is not None:
            raise ModelError("A simulated exit filled beyond the buys its floor was set for")
        open_entries[:] = [entry for entry in open_entries if entry["quantity"] > 0]
        if remaining > 0:
            entry_sequence += 1
            open_entries.append({"id": entry_sequence, "side": side, "price": price, "quantity": remaining,
                                 "executed_at": executed, "fee_each": fee_each, "trade_id": trade_id})
        return quantity - remaining

    def track_exposure(at):
        nonlocal exposure_last_time, inventory_abs_seconds, time_at_inventory_limit_seconds
        if exposure_last_time is not None:
            seconds = Decimal(str((at - exposure_last_time).total_seconds()))
            if seconds < 0:
                raise ModelError("Simulated inventory timestamps move backwards")
            inventory = abs(held["yes"] - held["no"])
            inventory_abs_seconds += inventory * seconds
            if inventory >= quotes.max_inventory:
                time_at_inventory_limit_seconds += seconds
        exposure_last_time = at

    def invalidate_markouts():
        for fill in fills:
            if fill["markout_status"] == "pending":
                fill["markout_status"] = "data_gap"

    for event in read_capture(path, digest=digest):
        kind = event["type"]
        if kind == "capture_start":
            start = event
            if forecasts and forecasts.ticker != start["ticker"]:
                raise ModelError("Forecast ticker does not match the recorded market")
            continue
        if kind == "capture_end":
            footer = event["summary"]
            continue
        if kind == "frame_error":
            if frames >= start_frame and (end_frame is None or frames < end_frame):
                errors += 1
                invalidate_markouts()
            active.clear()
            state = QuoteState()
            gap_pending = True
            continue

        snapshot = event["snapshot"]
        now = timestamp(snapshot["observed_at"])
        window_start, window_end = timestamp(event["trade_window_start"]), timestamp(event["trade_window_end"])
        frames += 1
        late_count = event["late_trades_excluded"]
        if type(late_count) is not int or late_count < 0:
            raise CaptureError("Invalid excluded-trade count")
        trades = []
        for raw in event["trades"]:
            trade = normalize_trade(raw, start["ticker"])
            executed = timestamp(trade["executed_at"])
            if not window_start < executed <= window_end:
                raise CaptureError("Trade falls outside its recorded time window")
            identity = trade["trade_id"]
            if identity in seen:
                raise CaptureError("Duplicate public trade in capture")
            seen[identity] = True
            if len(seen) > 500000:
                raise CaptureError("Simulation trade-ID memory limit reached")
            if not trade["is_block_trade"]:
                trades.append(trade)
        trades.sort(key=lambda t: (timestamp(t["executed_at"]), t["trade_id"]))
        # Validate the entire capture, but start each evaluation partition flat.
        # No positions, quote state or trades carry over from the earlier partition.
        if frames <= start_frame or end_frame is not None and frames > end_frame:
            continue
        evaluated_frames += 1
        first_observed = first_observed or now
        late += late_count
        gap = previous_observed is not None and (gap_pending or
              (now - previous_observed).total_seconds() > policy.max_observation_gap_seconds)
        if gap:
            gaps += 1
            invalidate_markouts()
            active.clear()
            state = QuoteState()
        trade_count += len(trades)

        if gap:
            trade_filters["data_gap"] += len(trades)
        else:
            for trade in trades:
                executed = timestamp(trade["executed_at"])
                # A print from inside the preceding HTTP read is delivered only
                # after that book's decision. Its quote/cancel state is ambiguous.
                if previous_observed is not None and executed <= previous_observed:
                    trade_filters["response_overlap"] += 1
                    continue
                side = "yes" if trade["taker_outcome_side"] == "no" else "no"
                order = active.get(side)
                if not order:
                    trade_filters["no_quote"] += 1
                    continue
                if executed < order["activates_at"]:
                    trade_filters["latency"] += 1
                    continue
                if executed >= order["expires_at"]:
                    trade_filters["expired"] += 1
                    continue
                trade_price = Decimal(trade["yes_price"])
                volume = Decimal(trade["quantity"])
                outcome_price = trade_price if side == "yes" else 1 - trade_price
                ahead, available = order["queue"].consume(outcome_price, volume)
                queue_consumed += ahead
                if outcome_price > order["price"]:
                    trade_filters["better_price_queue" if ahead > 0 else "price_not_reached"] += 1
                    continue
                quantity = min(order["remaining"], available)
                if quantity <= 0:
                    trade_filters["queue_only"] += 1
                    continue
                fee = fill_fee(order["price"], quantity, quotes, policy)
                debit = order["price"] * quantity + fee
                if debit > cash:
                    raise ModelError("Simulation cash reservation failed")
                track_exposure(executed)
                cash -= debit
                held[side] += quantity
                max_inventory = max(max_inventory, abs(held["yes"] - held["no"]))
                total_fees += fee
                trade_filters["fills"] += 1
                order["remaining"] -= quantity
                # An order the floor never priced (the floor is off, or no buy of the other
                # outcome was open in the latest planning round) closes buys unchecked.
                closed = pair_fill(side, order["price"], quantity, fee, executed, trade["trade_id"],
                                   order.get("closes"), order.get("exit_basis", "unchecked"))
                fills.append({"trade_id": trade["trade_id"], "side": side, "quantity": quantity,
                              "price": order["price"], "yes_price": order["yes_price"], "fee": fee,
                              "executed_at": executed.isoformat(), "markout_per_contract": None,
                              "markout_status": "pending", "closed_quantity": closed,
                              "exit_basis": order.get("exit_basis"),
                              "displayed_ahead_at_placement": order["displayed_ahead_at_placement"],
                              "queue_ahead_at_placement": order["queue_ahead_at_placement"],
                              "seconds_resting": (executed - order["activates_at"]).total_seconds()})
                if order["remaining"] == 0:
                    del active[side]

        normalized = normalize_orderbook(snapshot["orderbook_response"])
        midpoint = ((Decimal(normalized["yes_bid"]) + Decimal(normalized["yes_ask"])) / 2
                    if normalized["yes_bid"] is not None and normalized["yes_ask"] is not None
                    and Decimal(normalized["yes_bid"]) < Decimal(normalized["yes_ask"]) else None)
        equity = midpoint_value(cash, held, midpoint)
        if equity is not None:
            peak_equity = max(peak_equity, equity)
            max_drawdown = max(max_drawdown, peak_equity - equity)
            equity_curve.append({"observed_at": now.isoformat(), "equity": equity,
                                 "cash": cash, "net_inventory": held["yes"] - held["no"]})
            if policy.loss_stop > 0 and equity <= policy.bankroll - policy.loss_stop and loss_stop_triggered_at is None:
                loss_stop_triggered_at = now.isoformat()
        if midpoint is not None:
            for fill in fills:
                due = timestamp(fill["executed_at"]) + timedelta(seconds=policy.markout_seconds)
                if fill["markout_status"] == "pending" and now >= due:
                    if (now - due).total_seconds() > policy.max_markout_delay_seconds:
                        fill["markout_status"] = "missed_window"
                        continue
                    value = midpoint if fill["side"] == "yes" else 1 - midpoint
                    fill["markout_per_contract"] = value - fill["price"] - fill["fee"] / fill["quantity"]
                    fill["markout_status"] = "observed"
                    fill["markout_observed_at"] = now.isoformat()

        track_exposure(now)
        inventory = held["yes"] - held["no"]
        forecast = forecasts.at(now, policy.max_forecast_age_seconds) if forecasts else None
        if forecast and now >= forecast.as_of + timedelta(seconds=policy.max_forecast_age_seconds):
            forecast = None
        if forecasts:
            forecast_observations.append({"observed_at": now.isoformat(),
                                          "as_of": forecast.as_of.isoformat() if forecast else None,
                                          "source": forecast.source if forecast else None,
                                          "probability_yes": forecast.probability_yes if forecast else None})
        if forecasts and forecast is None:
            plan = {"reason": "no_available_fresh_forecast", "legs": []}
        else:
            plan, state = research_quotes(snapshot, inventory, quotes, state, strategy,
                                         probability_yes=forecast.probability_yes if forecast else None,
                                         source=forecast.source if forecast else None)
        if quotes.exit_floor > 0 and open_entries:
            if len({entry["side"] for entry in open_entries}) != 1:
                raise ModelError("Open simulated buys of both outcomes should have been paired")
            plan, closing = exit_floor(plan, [(entry["price"], entry["quantity"]) for entry in open_entries],
                                       open_entries[0]["side"], quotes)
            closes = [open_entries[index]["id"] for index in closing]
            legs = []
            for leg in plan["legs"]:
                if "exit_basis" in leg:
                    floor_counts[leg["exit_basis"]] += 1
                    floor_capped += Decimal(leg["quantity"]) < Decimal(leg["quote_quantity"])
                    leg = {**leg, "closes": closes}
                legs.append(leg)
            plan = {**plan, "legs": legs}
            if "exit_floor_held" in plan:
                floor_counts["held"] += 1
        if loss_stop_triggered_at is not None:
            reducing = []
            for leg in plan["legs"]:
                if leg["side"] == "no" and inventory > 0 or leg["side"] == "yes" and inventory < 0:
                    quantity = min(Decimal(leg["quantity"]), abs(inventory))
                    if quantity < Decimal(leg["quantity"]):
                        partial_reduction_quotes += 1
                    reducing.append({**leg, "quantity": quantity})
            risk_legs_suppressed += len(plan["legs"]) - len(reducing)
            plan = {**plan, "legs": reducing, "reason": "loss_stop_reducing_only"}
        decisions[plan["reason"]] = decisions.get(plan["reason"], 0) + 1
        desired = {leg["side"]: leg for leg in plan["legs"]}
        for side, order in list(active.items()):
            leg = desired.get(side)
            if now >= order["expires_at"]:
                expired += 1
                del active[side]
            elif (not leg or leg["price"] != order["price"]
                  or order["remaining"] > Decimal(leg["quantity"])):
                replacements += 1
                del active[side]
            else:
                # The order keeps its place in the queue; which buy it closes follows the plan.
                for key in EXIT_KEYS:
                    if key in leg:
                        order[key] = leg[key]
                    else:
                        order.pop(key, None)
        for side, leg in desired.items():
            if side in active:
                continue
            quantity = Decimal(leg["quantity"])
            reserved_quantity = sum((order["remaining"] for order in active.values()), ZERO)
            reserved_cash = sum((order["remaining"] * order["price"] + order["fee_reserve"]
                                 for order in active.values()), ZERO)
            # At most 100 fractional executions per whole contract. Round each
            # possible fill up; retaining the full reserve after partials is conservative.
            fee_reserve = (quotes.maker_fee_rate * quotes.fee_multiplier * quantity * leg["price"] * (1 - leg["price"])
                           + quantity * 100 * policy.fee_rounding)
            if sum(held.values()) + reserved_quantity + quantity > policy.max_gross_contracts:
                decisions["gross_limit"] = decisions.get("gross_limit", 0) + 1
                continue
            if reserved_cash + leg["price"] * quantity + fee_reserve > cash:
                decisions["cash_limit"] = decisions.get("cash_limit", 0) + 1
                continue
            levels = snapshot["orderbook_response"]["orderbook_fp"][side + "_dollars"]
            queue = FillQueue.from_book(levels, leg["price"], policy.queue_multiplier, policy.queue_model)
            # What the book showed at or better than the order's price; the modelled queue
            # multiplies it by queue_multiplier and rounds it up (level by level under price_levels).
            displayed = sum((Decimal(quantity) for price, quantity in levels if Decimal(price) >= leg["price"]), ZERO)
            expires_at = now + timedelta(seconds=policy.quote_ttl_seconds)
            if forecast:
                expires_at = min(expires_at, forecast.as_of + timedelta(seconds=policy.max_forecast_age_seconds))
            active[side] = {**leg, "remaining": quantity, "queue": queue,
                            "displayed_ahead_at_placement": displayed,
                            "queue_ahead_at_placement": sum(queue.levels.values(), ZERO), "placed_at": now,
                            "fee_reserve": fee_reserve,
                            "activates_at": now + timedelta(seconds=float(policy.latency_seconds)),
                            "expires_at": expires_at}
        previous_observed, last_snapshot, gap_pending = now, snapshot, False

    if not evaluated_frames:
        raise CaptureError("Capture has no successful market frames")
    final = normalize_orderbook(last_snapshot["orderbook_response"])
    bid, ask = final["yes_bid"], final["yes_ask"]
    mid = (Decimal(bid) + Decimal(ask)) / 2 if bid is not None and ask is not None and Decimal(bid) < Decimal(ask) else None
    equity = midpoint_value(cash, held, mid)
    market = last_snapshot["market"]
    can_exit = (market.get("status") in {"active", "open"} and market.get("close_time") is not None
                and timestamp(market["close_time"]) > previous_observed)
    exit_report = estimate_exit(last_snapshot["orderbook_response"], held, policy.exit_fee_rate,
                                quotes.fee_multiplier, policy.fee_rounding, market_open=can_exit)
    exit_equity = cash + exit_report["net_proceeds"] if exit_report["complete"] else None
    marked = [f for f in fills if f["markout_per_contract"] is not None]
    marked_quantity = sum((f["quantity"] for f in marked), ZERO)
    missing_markouts = {reason: sum(f["markout_status"] == reason for f in fills)
                        for reason in ("pending", "data_gap", "missed_window")}
    closed_contracts = sum((trip["quantity"] for trip in trips), ZERO)
    open_contracts = sum((entry["quantity"] for entry in open_entries), ZERO)

    def trip_summary(rows):
        contracts = sum((row["quantity"] for row in rows), ZERO)
        return {"trips": len(rows), "contracts": contracts,
                "mean_profit_per_contract": (sum((row["profit_per_contract"] * row["quantity"] for row in rows), ZERO)
                                             / contracts if contracts else None)}

    def queue_summary(rows):
        ahead = sorted(row["displayed_ahead_at_placement"] for row in rows)
        return {"fills": len(ahead), "at_front": sum(value == 0 for value in ahead),
                "median_ahead": median(ahead) if ahead else None,
                "mean_ahead": sum(ahead, ZERO) / len(ahead) if ahead else None,
                "max_ahead": ahead[-1] if ahead else None}
    return wire({"schema_version": 1, "simulation": "maker_rest_trade_queue_v2", "ticker": start["ticker"],
                 "strategy": strategy, "frame_range": {"start": start_frame, "end": end_frame},
                 "reference_mode": "external_forecast" if forecasts else quotes.reference_mode,
                 "forecast_sha256": forecasts.sha256 if forecasts else None,
                 "forecast_observations": forecast_observations,
                 "performance_evidence": "insufficient_no_fills" if not fills else "simulation_only",
                 "input_path": str(path), "input_sha256": digest.hexdigest(), "capture_complete": footer["complete"],
                 "quote_policy": asdict(quotes), "simulation_policy": asdict(policy),
                 "frames": evaluated_frames, "capture_frames": frames, "failed_frames": errors,
                 "gaps_skipped": gaps, "late_trades_excluded": late,
                 "public_trades": trade_count, "duration_seconds": (previous_observed - first_observed).total_seconds(),
                 "trade_filters": trade_filters, "queue_contracts_consumed": queue_consumed,
                 "decisions": decisions, "quotes_replaced": replacements, "quotes_expired": expired,
                 "fill_count": len(fills), "contracts_filled": sum((f["quantity"] for f in fills), ZERO),
                 "fees": total_fees, "cash": cash, "holdings": held, "net_yes_inventory": held["yes"] - held["no"],
                 "midpoint_equity": equity, "simulated_midpoint_pnl": equity - policy.bankroll if equity is not None else None,
                 "book_exit": exit_report, "book_exit_equity": exit_equity,
                 "simulated_book_exit_pnl": exit_equity - policy.bankroll if exit_equity is not None else None,
                 "max_midpoint_drawdown": max_drawdown, "max_abs_inventory": max_inventory,
                 "inventory_abs_seconds": inventory_abs_seconds,
                 "time_at_inventory_limit_seconds": time_at_inventory_limit_seconds,
                 "loss_stop": {"enabled": policy.loss_stop > 0, "threshold": policy.loss_stop,
                               "triggered_at": loss_stop_triggered_at, "risk_legs_suppressed": risk_legs_suppressed,
                               "partial_reduction_quotes": partial_reduction_quotes,
                               "scope": "Blocks new position risk after an observed loss; does not liquidate or cap final losses."},
                 "equity_curve": equity_curve,
                 "settlement_pnl_if_yes": cash + held["yes"] - policy.bankroll,
                 "settlement_pnl_if_no": cash + held["no"] - policy.bankroll,
                 "mean_markout_after_fees": sum((f["markout_per_contract"] * f["quantity"] for f in marked), ZERO) / marked_quantity if marked_quantity else None,
                 "markout_contracts": marked_quantity,
                 "exit_floor": {"enabled": quotes.exit_floor > 0, "threshold": quotes.exit_floor,
                                "release": quotes.exit_release, "exit_rounds_by_basis": floor_counts,
                                "exit_rounds_capped": floor_capped},
                 "round_trips": {**trip_summary(trips), "contracts_open": open_contracts,
                                 "completion": (closed_contracts / (closed_contracts + open_contracts)
                                                if closed_contracts + open_contracts else None),
                                 "by_basis": {basis: trip_summary([trip for trip in trips if trip["exit_basis"] == basis])
                                              for basis in ("quote", "floor", "released", "unchecked")},
                                 "open_entries": [{"side": entry["side"], "price": entry["price"],
                                                   "quantity": entry["quantity"],
                                                   "executed_at": entry["executed_at"].isoformat(),
                                                   "trade_id": entry["trade_id"]} for entry in open_entries],
                                 "closed": trips},
                 "queue_at_fill": {"all": queue_summary(fills),
                                   "opening": queue_summary([f for f in fills if f["closed_quantity"] == 0]),
                                   "closing": queue_summary([f for f in fills if f["closed_quantity"] > 0])},
                 "fills": fills,
                 "missing_markouts": missing_markouts,
                 "limitations": ["Simulated fills and P&L, not actual executions or evidence of profitability.",
                                 "REST books are not atomic with trades; missing events and cancel races can bias results.",
                                 "Queue model is explicit: strict or matching price levels. Neither gives cancellation credit.",
                                 "New competing orders during latency are unknown. Queue assumptions are not guaranteed lower bounds.",
                                 "Gaps cancel simulated quotes and skip trades through the recovery book; this can omit adverse fills.",
                                 "Prints overlapping the preceding book response are excluded; their quote/cancel state is unknown.",
                                 "Book exit is a separate hypothetical estimate, not an executed liquidation. Holdings stay fully funded.",
                                 "Exit fee rates and per-level fills are assumptions; rebates, fee refunds and settlement labels are omitted.",
                                 "Fee rate is a configurable assumption; verify series-specific fees before interpreting results."]})
