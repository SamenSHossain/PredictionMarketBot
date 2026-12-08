"""Bounded collection and offline replay of versioned market observations."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import time
from typing import Callable
from uuid import uuid4

from kalshiquant.market_data import MarketDataClient, MarketDataError, normalize_orderbook


MAX_SAMPLES = 10_000
MAX_LINE_BYTES = 12_000_000


class RecordingError(ValueError):
    """Invalid recording settings or an unreadable research recording."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def record_market(
    client: MarketDataClient,
    ticker: str,
    data_dir: Path,
    *,
    samples: int = 10,
    interval: float = 5,
    wait: Callable[[float], None] = time.sleep,
) -> dict:
    """Record a finite number of attempts, flushing every event to disk.

    The interval is a minimum pause after an attempt, not a fixed sampling rate.
    Each attempt makes the adapter's metadata and order-book GET requests.
    """
    ticker = ticker.strip()
    if not ticker:
        raise RecordingError("A nonempty ticker is required")
    if type(samples) is not int or not 1 <= samples <= MAX_SAMPLES:
        raise RecordingError(f"Samples must be between 1 and {MAX_SAMPLES}")
    if not math.isfinite(interval) or not 1 <= interval <= 3600:
        raise RecordingError("Interval must be finite and between 1 and 3600 seconds")
    directory = data_dir / "recordings"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid4().hex}.jsonl"
    succeeded = failed = 0
    interrupted = False
    with path.open("x", encoding="utf-8") as handle:
        def emit(kind: str, **fields) -> None:
            event = {"schema_version": 1, "type": kind, "recorded_at": _now(), **fields}
            line = json.dumps(event, allow_nan=False, separators=(",", ":")) + "\n"
            if len(line.encode("utf-8")) > MAX_LINE_BYTES:
                raise RecordingError("Observation exceeds the recording event size limit")
            handle.write(line)
            handle.flush()

        emit("run_start", ticker=ticker, samples_requested=samples, interval_seconds=interval,
             rest_base_url=client.base_url)
        try:
            for sequence in range(1, samples + 1):
                if sequence > 1:
                    wait(interval)
                started_at = _now()
                started = time.monotonic()
                try:
                    snapshot = client.snapshot(ticker)
                    emit("snapshot", sequence=sequence, attempt_started_at=started_at,
                         elapsed_seconds=time.monotonic() - started, snapshot=snapshot)
                except (MarketDataError, RecordingError) as exc:
                    failed += 1
                    emit("sample_error", sequence=sequence, attempt_started_at=started_at,
                         elapsed_seconds=time.monotonic() - started, error=str(exc))
                else:
                    succeeded += 1
        except KeyboardInterrupt:
            interrupted = True
        summary = {"succeeded": succeeded, "failed": failed, "interrupted": interrupted}
        emit("run_end", **summary)
    return {"path": str(path), "ticker": ticker, "samples_requested": samples, **summary}


def replay_recording(path: Path, *, with_market_context: bool = False) -> dict:
    """Recompute quotes from recorded raw books, with no network or credentials.

    Missing run_end is reported as incomplete. Malformed lines and inconsistent
    sequences fail rather than silently changing the research sample.
    """
    rows = []
    errors = 0
    start = end = None
    previous_time = None
    max_gap = 0.0
    warnings: Counter[str] = Counter()
    try:
        with path.open("rb") as handle:
            line_number = 0
            while raw := handle.readline(MAX_LINE_BYTES + 1):
                line_number += 1
                try:
                    if len(raw) > MAX_LINE_BYTES:
                        raise ValueError("line exceeds the size limit")
                    event = json.loads(raw)
                    if not isinstance(event, dict) or event.get("schema_version") != 1:
                        raise ValueError("unsupported event schema")
                    if end is not None:
                        raise ValueError("events follow run_end")
                    kind = event.get("type")
                    recorded_at = datetime.fromisoformat(event["recorded_at"])
                    if recorded_at.tzinfo is None:
                        raise ValueError("event timestamp must include a timezone")
                    if kind == "run_start":
                        if start is not None or line_number != 1:
                            raise ValueError("run_start must appear once at the beginning")
                        if not isinstance(event["ticker"], str) or not event["ticker"].strip():
                            raise ValueError("invalid run ticker")
                        if type(event["samples_requested"]) is not int or not 1 <= event["samples_requested"] <= MAX_SAMPLES:
                            raise ValueError("invalid requested sample count")
                        interval = event["interval_seconds"]
                        if not isinstance(interval, (int, float)) or not math.isfinite(interval) or not 1 <= interval <= 3600:
                            raise ValueError("invalid recording interval")
                        start = event
                        continue
                    if start is None:
                        raise ValueError("recording must begin with run_start")
                    if kind == "run_end":
                        if (type(event["succeeded"]) is not int or type(event["failed"]) is not int
                                or type(event["interrupted"]) is not bool
                                or event["succeeded"] != len(rows) or event["failed"] != errors):
                            raise ValueError("run_end counts do not match the observations")
                        if not event["interrupted"] and len(rows) + errors != start["samples_requested"]:
                            raise ValueError("completed run has missing samples")
                        end = event
                        continue
                    if kind not in {"snapshot", "sample_error"}:
                        raise ValueError("unknown event type")
                    expected = len(rows) + errors + 1
                    if type(event["sequence"]) is not int or event["sequence"] != expected or expected > start["samples_requested"]:
                        raise ValueError("sample sequence is missing, duplicated, or out of order")
                    if kind == "sample_error":
                        if not isinstance(event["error"], str):
                            raise ValueError("invalid error event")
                        errors += 1
                        continue
                    snapshot = event["snapshot"]
                    if snapshot["schema_version"] != 1 or snapshot["source"] != "kalshi" or snapshot["ticker"] != start["ticker"]:
                        raise ValueError("snapshot identity or schema does not match the run")
                    observed_at = datetime.fromisoformat(snapshot["observed_at"])
                    if observed_at.tzinfo is None:
                        raise ValueError("observation timestamp must include a timezone")
                    if previous_time is not None:
                        gap = (observed_at - previous_time).total_seconds()
                        if gap < 0:
                            raise ValueError("observation timestamps move backwards")
                        max_gap = max(max_gap, gap)
                    previous_time = observed_at
                    quotes = normalize_orderbook(snapshot["orderbook_response"])
                    if snapshot.get("normalized") != quotes:
                        warnings["stored_quotes_differ_from_recomputed"] += 1
                    if quotes["yes_bid"] is None or quotes["yes_ask"] is None:
                        warnings["missing_quote_side"] += 1
                    if quotes["yes_spread"] is not None and Decimal(quotes["yes_spread"]) < 0:
                        warnings["crossed_book"] += 1
                    row = {"sequence": event["sequence"], "observed_at": snapshot["observed_at"], **quotes}
                    if with_market_context:
                        book = snapshot["orderbook_response"]["orderbook_fp"]
                        for side, book_side in (("yes", "no_dollars"), ("no", "yes_dollars")):
                            levels = [(Decimal(p), Decimal(q)) for p, q in book[book_side] if Decimal(q) > 0]
                            best = max((p for p, q in levels), default=None)
                            size = sum((q for p, q in levels if p == best), Decimal("0"))
                            row[side + "_ask_size"] = format(size, "f")
                        market = snapshot.get("market", {})
                        row["market_status"] = market.get("status")
                        row["market_close_time"] = market.get("close_time")
                        row["contract_notional"] = market.get("notional_value_dollars")
                    rows.append(row)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    # Do not echo raw market data, credentials, or malformed input.
                    raise RecordingError(f"Invalid recording event on line {line_number} ({type(exc).__name__})") from None
    except OSError:
        raise RecordingError("Cannot read the recording file") from None
    if start is None:
        raise RecordingError("Recording is empty")
    spreads = [Decimal(row["yes_spread"]) for row in rows if row["yes_spread"] is not None]
    return {
        "ticker": start["ticker"],
        "samples_requested": start["samples_requested"],
        "succeeded": len(rows),
        "failed": errors,
        "complete": end is not None and not end["interrupted"],
        "interrupted": end["interrupted"] if end else None,
        "max_observation_gap_seconds": max_gap if len(rows) > 1 else None,
        "mean_observed_spread": format(sum(spreads) / len(spreads), "f") if spreads else None,
        "warnings": dict(warnings),
        "observations": rows,
    }
