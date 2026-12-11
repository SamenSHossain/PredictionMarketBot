"""Finite demo market-making sessions with replacement, telemetry, and cleanup."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import time
from typing import Callable
from uuid import uuid4

from kalshiquant.demo_api import ExecutionError, identifier
from kalshiquant.execution import DemoExecutor, number, stop_execution
from kalshiquant.market_data import MarketDataClient, MarketDataError, save_snapshot
from kalshiquant.market_maker import QuotePolicy, QuoteState, external_book, plan_quotes, wire
from kalshiquant.models import ForecastSeries, ModelError, timestamp


TERMINAL = {"canceled", "executed", "rejected"}


def _inventory(positions: list[dict], ticker: str) -> Decimal:
    return sum((number(row.get("position_fp"), signed=True) for row in positions if row.get("ticker") == ticker), Decimal("0"))


def _net_filled(orders: list[dict], ticker: str) -> Decimal:
    return sum((number(row["filled"]) * (1 if row["side"] == "yes" else -1)
                for row in orders if row["ticker"] == ticker), Decimal("0"))


def _cleanup(executor: DemoExecutor, baseline: set[str], emit, wait: Callable[[float], None], attempted: set[str]) -> dict:
    def own_rows():
        return [row for row in executor.local_orders() if row["client_id"] not in baseline]
    rows = own_rows()
    if any(row["state"] not in TERMINAL and not row["order_id"] for row in rows):
        try:
            executor.reconcile()
        except ExecutionError as exc:
            emit("cleanup_read_error", error=str(exc))
        rows = own_rows()
    for row in rows:
        if row["state"] not in TERMINAL and row["order_id"] and row["order_id"] not in attempted:
            attempted.add(row["order_id"])
            try:
                emit("cancel", result=executor.cancel(row["order_id"]))
            except ExecutionError as exc:
                emit("cancel_error", order_id=row["order_id"], error=str(exc))
    for attempt in range(8):
        if not any(row["state"] not in TERMINAL for row in own_rows()):
            return {"complete": True, "orders": own_rows()}
        try:
            executor.reconcile()
        except ExecutionError as exc:
            emit("cleanup_read_error", error=str(exc))
        if not any(row["state"] not in TERMINAL for row in own_rows()):
            return {"complete": True, "orders": own_rows()}
        if attempt < 7:
            wait(1)
    stop_execution(executor.state_dir)
    return {"complete": False, "orders": own_rows(), "stop_activated": True}


def run_market_maker(executor: DemoExecutor, ticker: str, *, cycles: int = 3, interval: float = 5,
                     policy: QuotePolicy | None = None, forecast_path: Path | None = None,
                     wait: Callable[[float], None] = time.sleep, max_runtime_seconds: int = 120) -> dict:
    ticker = identifier(ticker)
    policy = policy or QuotePolicy()
    if type(cycles) is not int or not 1 <= cycles <= 20:
        raise ExecutionError("Market-making cycles must be between 1 and 20")
    if not math.isfinite(interval) or not 2 <= interval <= 30:
        raise ExecutionError("Market-making interval must be finite and between 2 and 30 seconds")
    if type(max_runtime_seconds) is not int or not 10 <= max_runtime_seconds <= 180:
        raise ExecutionError("Market-making runtime must be between 10 and 180 seconds")
    if policy.quantity > executor.limits.max_order_contracts:
        raise ExecutionError("Quote size exceeds the execution limit")
    if policy.exit_floor:
        raise ExecutionError("The exit floor needs fills paired into open buys, which the demo runner does not "
                             "track; it is applied only by the offline maker")
    forecasts = ForecastSeries.load(forecast_path) if forecast_path else None
    if forecasts and forecasts.ticker != ticker:
        raise ExecutionError("Forecast ticker does not match the market-making ticker")
    reader = MarketDataClient(executor.client.base_url)
    summary = {"ticker": ticker, "demo": True, "cycles_completed": 0, "orders_submitted": 0,
               "reason": "completed", "cleanup_complete": False, "interrupted": False}
    with executor.session():
        baseline = {row["client_id"] for row in executor.local_orders()}
        cancel_attempts: set[str] = set()
        path = executor.state_dir / ("maker-run-" + uuid4().hex + ".jsonl")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            def emit(kind: str, **fields):
                event = wire({"schema_version": 1, "type": kind,
                              "recorded_at": datetime.fromtimestamp(time.time(), timezone.utc).isoformat(), **fields})
                handle.write(json.dumps(event, allow_nan=False, separators=(",", ":")) + "\n")
                handle.flush()

            def paused_wait(seconds: float):
                remaining = seconds
                while remaining > 0:
                    if (executor.state_dir / "STOP").exists():
                        raise ExecutionError("Demo emergency stop is active")
                    chunk = min(remaining, 0.25)
                    wait(chunk)
                    remaining -= chunk

            state = QuoteState()
            initial_inventory = initial_fills = None
            deadline = time.monotonic() + max_runtime_seconds
            emit("run_start", ticker=ticker, cycles=cycles, interval_seconds=interval,
                 policy=asdict(policy), reference_mode="external_forecast" if forecasts else "book_microprice",
                 forecast_sha256=forecasts.sha256 if forecasts else None)
            try:
                start = executor.reconcile()
                if start["stopped"]:
                    raise ExecutionError("Demo emergency stop is active")
                if any(row["state"] not in TERMINAL for row in start["orders"]) or executor.client.orders(status="resting"):
                    raise ExecutionError("Start a maker session with no unresolved or resting account orders")
                initial_inventory = _inventory(start["positions"], ticker)
                initial_fills = _net_filled(start["orders"], ticker)
                summary["starting_cash"] = str(number(executor.client.balance().get("balance_dollars")))
                summary["starting_inventory"] = str(initial_inventory)
                for cycle in range(1, cycles + 1):
                    if time.monotonic() >= deadline:
                        summary["reason"] = "runtime_limit"
                        break
                    if cycle > 1:
                        paused_wait(interval)
                    if time.monotonic() >= deadline:
                        summary["reason"] = "runtime_limit"
                        break
                    account = executor.reconcile()
                    if account["stopped"]:
                        raise ExecutionError("Demo emergency stop is active")
                    inventory = _inventory(account["positions"], ticker)
                    expected = initial_inventory + _net_filled(account["orders"], ticker) - initial_fills
                    if inventory != expected:
                        emit("pause", cycle=cycle, reason="inventory_views_disagree", broker_inventory=inventory,
                             journal_inventory=expected)
                        if not _cleanup(executor, baseline, emit, wait, cancel_attempts)["complete"]:
                            raise ExecutionError("Could not reconcile canceled quotes")
                        summary["cycles_completed"] += 1
                        continue
                    snapshot = reader.snapshot(ticker)
                    observed_at = timestamp(snapshot["observed_at"])
                    age = time.time() - observed_at.timestamp()
                    if not 0 <= age <= 5:
                        raise ExecutionError("Market-making observation is stale or future-dated")
                    saved = save_snapshot(snapshot, executor.state_dir / "maker-data")
                    stripped = external_book(snapshot, account["orders"])
                    forecast = forecasts.at(observed_at, 300) if forecasts else None
                    if forecasts and forecast is None:
                        plan = {"action": "pause", "reason": "no_available_fresh_forecast", "legs": []}
                    else:
                        plan, state = plan_quotes(stripped, inventory, policy, state,
                                                  probability_yes=forecast.probability_yes if forecast else None,
                                                  source=forecast.source if forecast else None)
                    emit("quote_plan", cycle=cycle, snapshot_path=str(saved), plan=plan)
                    summary["cycles_completed"] += 1
                    active = [row for row in account["orders"] if row["client_id"] not in baseline and row["state"] == "open"]
                    desired = {(leg["side"], leg["price"], leg["quantity"]) for leg in plan["legs"]}
                    existing = {(row["side"], number(row["price"]), number(row["remaining"])) for row in active}
                    fresh = all(row["created"] + executor.limits.order_ttl_seconds - time.time() > interval + 5 for row in active)
                    if desired == existing and fresh:
                        emit("quotes_kept", cycle=cycle, count=len(active))
                        continue
                    cleanup = _cleanup(executor, baseline, emit, wait, cancel_attempts)
                    if not cleanup["complete"]:
                        raise ExecutionError("Old quote cancellation remains uncertain; replacement blocked")
                    if plan["action"] != "quote":
                        continue
                    for leg in plan["legs"]:
                        # A fill can occur while a quote pair is being placed.
                        # The execution caps remain independent of this model.
                        local = executor.local_orders()
                        last = max((row["created"] for row in local), default=0)
                        delay = executor.limits.min_order_interval_seconds - (time.time() - last)
                        if delay > 0:
                            paused_wait(delay + 0.01)
                        valid_until = min(observed_at.timestamp() + 5,
                                          time.time() + max(0, deadline - time.monotonic()))
                        if forecast:
                            valid_until = min(valid_until, forecast.as_of.timestamp() + 300)
                        if time.time() >= valid_until:
                            emit("placement_skipped", cycle=cycle, reason="quote_plan_expired")
                            break
                        result = executor.place(ticker, leg["side"], leg["quantity"], leg["price"],
                                                post_only=True, valid_until=valid_until)
                        summary["orders_submitted"] += 1
                        emit("quote_submitted", cycle=cycle, leg=leg, result=result)
            except KeyboardInterrupt:
                summary.update(reason="interrupted", interrupted=True)
            except (ExecutionError, MarketDataError, ModelError) as exc:
                summary.update(reason="error", error=str(exc))
                emit("run_error", error=str(exc))
            except Exception as exc:
                summary.update(reason="error", error=f"Unexpected runner failure ({type(exc).__name__})")
                emit("run_error", error=summary["error"])
            finally:
                cleanup = _cleanup(executor, baseline, emit, wait, cancel_attempts)
                summary["cleanup_complete"] = cleanup["complete"]
                if not cleanup["complete"] and summary["reason"] == "completed":
                    summary["reason"] = "cleanup_failed"
                summary["orders"] = cleanup["orders"]
                try:
                    end = executor.reconcile()
                    summary["ending_inventory"] = str(_inventory(end["positions"], ticker))
                    summary["ending_cash"] = str(number(executor.client.balance().get("balance_dollars")))
                    if "starting_cash" in summary:
                        summary["cash_change"] = str(Decimal(summary["ending_cash"]) - Decimal(summary["starting_cash"]))
                    summary["filled_contracts"] = str(sum((number(row["filled"]) for row in cleanup["orders"]), Decimal("0")))
                    summary["fill_records_total"] = end["fills_recorded"]
                    order_ids = {row["order_id"] for row in cleanup["orders"] if row["order_id"]}
                    fills = [row for row in executor.local_fills() if row["order_id"] in order_ids]
                    summary["fees_paid"] = str(sum((number(row["fee"]) for row in fills), Decimal("0")))
                    summary["fills_reconciled"] = sum((number(row["quantity"]) for row in fills), Decimal("0")) == Decimal(summary["filled_contracts"])
                    if initial_inventory is not None:
                        expected_end = initial_inventory + _net_filled(end["orders"], ticker) - initial_fills
                        summary["expected_ending_inventory"] = str(expected_end)
                        summary["inventory_reconciled"] = Decimal(summary["ending_inventory"]) == expected_end
                        if not summary["inventory_reconciled"] or not summary["fills_reconciled"]:
                            stop_execution(executor.state_dir)
                            summary.update(reason="inventory_or_fills_unreconciled", stop_activated=True)
                except ExecutionError as exc:
                    summary["final_account_read_error"] = str(exc)
                    if cleanup["orders"]:
                        stop_execution(executor.state_dir)
                        summary.update(reason="final_account_read_failed", stop_activated=True)
                summary["report_path"] = str(path)
                emit("run_end", summary=summary)
    return wire(summary)
