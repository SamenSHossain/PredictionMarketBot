"""Keyless production books/trades capture with explicit timing and failure records."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import time
from typing import Callable
from uuid import uuid4

from kalshiquant.market_data import MarketDataClient, MarketDataError, normalize_orderbook
from kalshiquant.models import ModelError, decimal_value, timestamp


PRODUCTION_URL = "https://external-api.kalshi.com/trade-api/v2"
PRODUCTION_URLS = {PRODUCTION_URL, "https://api.elections.kalshi.com/trade-api/v2"}
MAX_EVENT_BYTES = 12_000_000


class CaptureError(ValueError):
    pass


def normalize_trade(row: dict, ticker: str) -> dict:
    try:
        if not isinstance(row, dict) or not isinstance(ticker, str) or not ticker.strip():
            raise ValueError
        trade_id = row["trade_id"]
        if not isinstance(trade_id, str) or not 1 <= len(trade_id) <= 128 or row["ticker"] != ticker:
            raise ValueError
        price = decimal_value(row["yes_price_dollars"], "trade price")
        quantity = decimal_value(row["count_fp"], "trade quantity")
        if not 0 <= price <= 1 or not 0 < quantity <= Decimal("1000000000") or quantity % Decimal("0.01"):
            raise ValueError
        if "no_price_dollars" in row and price + decimal_value(row["no_price_dollars"], "NO price") != 1:
            raise ValueError
        direction = row.get("taker_outcome_side", row.get("taker_side"))
        book_side = row.get("taker_book_side")
        if direction is None and book_side in {"bid", "ask"}:
            direction = "yes" if book_side == "bid" else "no"
        if direction not in {"yes", "no"} or (book_side is not None and book_side != ("bid" if direction == "yes" else "ask")):
            raise ValueError
        executed_at = timestamp(row["created_time"])
        block = row.get("is_block_trade")
        if type(block) is not bool:
            raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise CaptureError("Invalid public trade identity, price, quantity, direction, or timestamp") from None
    return {"trade_id": trade_id, "ticker": ticker, "yes_price": str(price), "quantity": str(quantity),
            "taker_outcome_side": direction, "executed_at": executed_at.isoformat(), "is_block_trade": block}


def collect_production(ticker: str, data_dir: Path, *, samples: int = 30, interval: float = 2,
                       client: MarketDataClient | None = None, wait: Callable[[float], None] = time.sleep,
                       progress: Callable[[dict], None] | None = None) -> dict:
    if not isinstance(ticker, str) or not ticker.strip() or len(ticker) > 128:
        raise CaptureError("A nonempty market ticker is required")
    if type(samples) is not int or not 1 <= samples <= 10000:
        raise CaptureError("Samples must be between 1 and 10000")
    if not math.isfinite(interval) or not 1 <= interval <= 60:
        raise CaptureError("Capture interval must be between 1 and 60 seconds")
    client = client or MarketDataClient(PRODUCTION_URL)
    if client.base_url not in PRODUCTION_URLS:
        raise CaptureError("Live capture requires an approved public production endpoint")
    directory = data_dir / "production"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("capture-" + uuid4().hex + ".jsonl")
    seen: dict[str, dict] = {}
    succeeded = failed = late = consecutive = 0
    reason = "completed"
    previous_cutoff = datetime.now(timezone.utc)
    initial_cutoff = previous_cutoff
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as handle:
        def emit(kind, **fields):
            event = {"schema_version": 1, "type": kind, "recorded_at": datetime.now(timezone.utc).isoformat(), **fields}
            line = json.dumps(event, allow_nan=False, separators=(",", ":")) + "\n"
            if len(line.encode()) > MAX_EVENT_BYTES:
                raise CaptureError("Capture event exceeds the 12 MB limit")
            handle.write(line)
            handle.flush()
        emit("capture_start", ticker=ticker, source_url=client.base_url, samples_requested=samples,
             interval_seconds=interval, trade_window_start=previous_cutoff.isoformat())
        try:
            for sequence in range(1, samples + 1):
                if sequence > 1:
                    wait(interval)
                try:
                    snapshot = client.snapshot(ticker)
                    cutoff = timestamp(snapshot["book_requested_at"])
                    observed_at = timestamp(snapshot["observed_at"])
                    if cutoff < previous_cutoff or observed_at < cutoff:
                        raise CaptureError("Capture timestamps move backwards")
                    raw = client.trades(ticker, min_ts=max(0, int(previous_cutoff.timestamp()) - 2),
                                        max_ts=math.ceil(cutoff.timestamp()))
                    accepted, updates, late_ids = [], {}, set()
                    for trade in raw:
                        normalized = normalize_trade(trade, ticker)
                        executed = timestamp(normalized["executed_at"])
                        trade_id = normalized["trade_id"]
                        prior = seen.get(trade_id, updates.get(trade_id))
                        if prior is not None:
                            if prior != normalized:
                                raise CaptureError("A public trade ID changed its contents")
                            continue
                        if normalized["is_block_trade"] or executed > cutoff:
                            continue
                        updates[trade_id] = normalized
                        if executed <= previous_cutoff:
                            if executed > initial_cutoff:
                                late_ids.add(trade_id)
                        else:
                            accepted.append(trade)
                    if len(seen) + len(updates) > 500000:
                        raise CaptureError("Capture trade-ID memory limit reached")
                    accepted.sort(key=lambda row: (timestamp(row["created_time"]), row["trade_id"]))
                    emit("market_frame", sequence=sequence, snapshot=snapshot,
                         trade_window_start=previous_cutoff.isoformat(), trade_window_end=cutoff.isoformat(),
                         trades=accepted, late_trades_excluded=len(late_ids), trade_coverage_complete=True)
                    seen.update(updates)
                    late += len(late_ids)
                    previous_cutoff = cutoff
                    succeeded += 1
                    consecutive = 0
                except (MarketDataError, CaptureError, ModelError, KeyError, TypeError) as exc:
                    failed += 1
                    consecutive += 1
                    emit("frame_error", sequence=sequence, error=str(exc) if isinstance(exc, ValueError) else "Malformed market response")
                if progress:
                    progress({"path": str(path), "samples_succeeded": succeeded, "samples_failed": failed,
                              "unique_trades_seen": len(seen), "late_trades_excluded": late})
                if consecutive >= 3:
                    reason = "consecutive_errors"
                    break
        except KeyboardInterrupt:
            reason = "interrupted"
        summary = {"ticker": ticker, "path": str(path), "succeeded": succeeded, "failed": failed,
                   "unique_trades_seen": len(seen), "late_trades_excluded": late, "reason": reason,
                   "complete": reason == "completed" and succeeded + failed == samples}
        emit("capture_end", summary=summary)
    return summary


def read_capture(path: Path, *, digest=None):
    """Stream validated events; consumers return a result only after footer validation."""
    start = end = None
    frames = errors = 0
    previous_cutoff = None
    previous_observed = None
    with path.open("rb") as handle:
        line_number = 0
        while raw := handle.readline(MAX_EVENT_BYTES + 1):
            if digest is not None:
                digest.update(raw)
            line_number += 1
            try:
                if len(raw) > MAX_EVENT_BYTES:
                    raise ValueError
                event = json.loads(raw)
                if not isinstance(event, dict) or type(event.get("schema_version")) is not int or event["schema_version"] != 1 or end:
                    raise ValueError
                timestamp(event["recorded_at"])
                kind = event["type"]
                if start is None:
                    if kind != "capture_start" or line_number != 1 or event["source_url"] not in PRODUCTION_URLS:
                        raise ValueError
                    if type(event["samples_requested"]) is not int or not 1 <= event["samples_requested"] <= 10000:
                        raise ValueError
                    if not isinstance(event["ticker"], str) or not event["ticker"].strip() or len(event["ticker"]) > 128:
                        raise ValueError
                    start = event
                    previous_cutoff = timestamp(event["trade_window_start"])
                elif kind == "capture_end":
                    summary = event["summary"]
                    if (type(summary["complete"]) is not bool or type(summary["succeeded"]) is not int
                            or type(summary["failed"]) is not int or summary["succeeded"] != frames
                            or summary["failed"] != errors or summary["ticker"] != start["ticker"]
                            or summary["reason"] not in {"completed", "interrupted", "consecutive_errors"}):
                        raise ValueError
                    if summary["complete"] and frames + errors != start["samples_requested"]:
                        raise ValueError
                    end = event
                elif kind in {"market_frame", "frame_error"}:
                    if type(event["sequence"]) is not int or event["sequence"] != frames + errors + 1 or event["sequence"] > start["samples_requested"]:
                        raise ValueError
                    if kind == "frame_error":
                        errors += 1
                    else:
                        snapshot = event["snapshot"]
                        observed = timestamp(snapshot["observed_at"])
                        cutoff = timestamp(event["trade_window_end"])
                        if (snapshot["ticker"] != start["ticker"] or snapshot["market"]["ticker"] != start["ticker"]
                                or snapshot["source"] != "kalshi" or snapshot["rest_base_url"] != start["source_url"]
                                or timestamp(event["trade_window_start"]) != previous_cutoff
                                or cutoff < previous_cutoff or timestamp(snapshot["book_requested_at"]) != cutoff
                                or observed < cutoff or (previous_observed is not None and observed <= previous_observed)
                                or event["trade_coverage_complete"] is not True or not isinstance(event["trades"], list)):
                            raise ValueError
                        normalize_orderbook(snapshot["orderbook_response"])
                        previous_cutoff, previous_observed = cutoff, observed
                        frames += 1
                else:
                    raise ValueError
            except (ValueError, KeyError, TypeError, AttributeError):
                raise CaptureError(f"Invalid capture event on line {line_number}") from None
            yield event
    if start is None or end is None:
        raise CaptureError("Capture is empty or missing its completion footer")
