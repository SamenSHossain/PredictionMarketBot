"""Reproducible, credential-free research runs and offline strategy comparisons."""

from collections import Counter
from copy import deepcopy
from dataclasses import fields, replace
from datetime import datetime, timezone
from decimal import Decimal
import csv
import hashlib
import json
import math
import platform
from pathlib import Path
import re
import sys
from uuid import uuid4

from kalshiquant.capture import CaptureError, PRODUCTION_URL, PRODUCTION_URLS, collect_markets, normalize_trade, read_capture
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.market_data import MarketDataClient, MarketDataError, normalize_orderbook
from kalshiquant.market_maker import QuotePolicy, wire
from kalshiquant.models import ModelError, decimal_value, timestamp
from kalshiquant.fees import FeeError, load_fee_records, select_fee_record
from kalshiquant.evaluation_windows import frame_partitions, summarize_windows
from kalshiquant.research_quotes import STRATEGIES


class ExperimentError(ValueError):
    pass


def _policy(cls, values):
    if not isinstance(values, dict):
        raise ExperimentError("Policy overrides must be objects")
    defaults = cls()
    allowed = {field.name for field in fields(defaults)}
    if set(values) - allowed:
        raise ExperimentError("Unknown policy field")
    converted = {key: decimal_value(value, key) if isinstance(getattr(defaults, key), Decimal) else value
                 for key, value in values.items()}
    return replace(defaults, **converted)


def validate_config(config: dict) -> dict:
    """Strict config schema; validate before creating artifacts or making requests."""
    try:
        required = {"schema_version", "collection", "evaluation_fraction", "evidence", "profiles", "stresses"}
        if (not isinstance(config, dict) or not required <= set(config) or set(config) - required - {"fees", "evaluation_windows"}
                or type(config["schema_version"]) is not int or config["schema_version"] != 1):
            raise ExperimentError("Invalid experiment schema")
        windows = config.get("evaluation_windows", 1)
        if type(windows) is not int or not 1 <= windows <= 10:
            raise ExperimentError("Evaluation windows must be between one and ten")
        fee_options = config.get("fees", {"mode": "assumed", "max_age_seconds": 86400})
        if (set(fee_options) != {"mode", "max_age_seconds"} or fee_options["mode"] not in {"assumed", "recorded"}
                or type(fee_options["max_age_seconds"]) is not int or not 1 <= fee_options["max_age_seconds"] <= 604800):
            raise ExperimentError("Invalid fee source or metadata age")
        collection = config["collection"]
        if set(collection) != {"markets", "samples", "interval_seconds", "candidate_limit", "min_seconds_to_close"}:
            raise ExperimentError("Invalid collection fields")
        for key, low, high in (("markets", 1, 4), ("samples", 10, 10000), ("candidate_limit", 1, 30),
                               ("min_seconds_to_close", 60, 86400)):
            if type(collection[key]) is not int or not low <= collection[key] <= high:
                raise ExperimentError("Collection bound is out of range: " + key)
        interval = collection["interval_seconds"]
        if type(interval) not in (int, float) or not math.isfinite(interval) or not 1 <= interval <= 60:
            raise ExperimentError("Collection interval must be between 1 and 60 seconds")
        fraction = decimal_value(config["evaluation_fraction"], "evaluation_fraction")
        if not Decimal("0.2") <= fraction <= Decimal("0.8"):
            raise ExperimentError("Evaluation fraction must be between 0.2 and 0.8")
        evidence = config["evidence"]
        if set(evidence) != {"min_frames", "min_duration_seconds", "min_fills", "min_markout_coverage"}:
            raise ExperimentError("Invalid evidence fields")
        for key in ("min_frames", "min_duration_seconds", "min_fills"):
            if type(evidence[key]) is not int or not 1 <= evidence[key] <= 1000000:
                raise ExperimentError("Evidence thresholds must be positive bounded integers")
        if not 0 < decimal_value(evidence["min_markout_coverage"], "min_markout_coverage") <= 1:
            raise ExperimentError("Markout coverage must be in (0, 1]")
        for kind, maximum in (("profiles", 8), ("stresses", 4)):
            rows = config[kind]
            if not isinstance(rows, list) or not 1 <= len(rows) <= maximum:
                raise ExperimentError("Invalid number of " + kind)
            names = set()
            for row in rows:
                expected = {"name", "strategy", "quotes"} if kind == "profiles" else {"name", "simulation", "fee_multiplier"}
                optional = set() if kind == "profiles" else {"maker_fee_rate_floor"}
                if (not expected <= set(row) or set(row) - expected - optional or not isinstance(row["name"], str)
                        or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", row["name"])):
                    raise ExperimentError("Invalid experiment case fields or name")
                if row["name"] in names:
                    raise ExperimentError("Duplicate experiment case name")
                names.add(row["name"])
                if kind == "profiles":
                    if row["strategy"] not in STRATEGIES:
                        raise ExperimentError("Unknown research strategy")
                    _policy(QuotePolicy, row["quotes"])
                else:
                    _policy(SimulationPolicy, row["simulation"])
                    multiplier = decimal_value(row["fee_multiplier"], "fee_multiplier")
                    if not 1 <= multiplier <= 10:
                        raise ExperimentError("Fee stress multiplier must be between 1 and 10")
                    floor = decimal_value(row.get("maker_fee_rate_floor", "0"), "maker_fee_rate_floor")
                    if not 0 <= floor <= 1:
                        raise ExperimentError("Maker fee rate floor must be between zero and one")
        # Validate cross-products too; individually valid multipliers can exceed quote bounds.
        for profile in config["profiles"]:
            quote = _policy(QuotePolicy, profile["quotes"])
            for stress in config["stresses"]:
                replace(quote, fee_multiplier=quote.fee_multiplier * Decimal(stress["fee_multiplier"]))
        return config
    except (KeyError, TypeError, AttributeError, ModelError) as exc:
        raise ExperimentError("Invalid experiment configuration: " + (str(exc) if isinstance(exc, ModelError) else "check field types")) from None


def load_experiment(path: Path) -> dict:
    try:
        if path.stat().st_size > 100000:
            raise ExperimentError("Experiment config exceeds 100 KB")
        return validate_config(json.loads(path.read_text(encoding="utf-8")))
    except json.JSONDecodeError:
        raise ExperimentError("Experiment config is not valid JSON") from None


def _source_files() -> dict[str, bytes]:
    files = {}
    for path in sorted(Path(__file__).parent.glob("*.py")):
        if path.is_symlink():
            raise ExperimentError("Source snapshots require regular package files")
        files[path.name] = path.read_bytes()
    return files


def _source_fingerprint(files: dict[str, bytes]) -> tuple[str, dict]:
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
    canonical = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest(), hashes


def implementation_hash() -> str:
    return _source_fingerprint(_source_files())[0]


def _write_json(path: Path, value: dict):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(wire(value), handle, indent=2, allow_nan=False)
        handle.write("\n")


def _snapshot_source(directory: Path, expected_hash: str):
    files = _source_files()
    digest, hashes = _source_fingerprint(files)
    if digest != expected_hash:
        raise ExperimentError("Source changed before its snapshot could be saved")
    package = directory / "source" / "kalshiquant"
    package.mkdir(parents=True, exist_ok=False)
    for name, raw in files.items():
        with (package / name).open("xb") as handle:
            handle.write(raw)
    _write_json(directory / "source-manifest.json", {"schema_version": 1,
                "hash_method": "sha256_of_canonical_file_hashes", "implementation_sha256": digest,
                "files": hashes, "python_version": sys.version, "platform": platform.platform()})


def discover_markets(client: MarketDataClient, config: dict) -> dict:
    if client.base_url not in PRODUCTION_URLS:
        raise ExperimentError("Discovery requires an approved public production endpoint")
    now = datetime.now(timezone.utc)
    counts, quantity = Counter(), Counter()
    ignored = 0
    for row in client.recent_trades():
        try:
            normalized = normalize_trade(row, row["ticker"])
            age = (now - timestamp(normalized["executed_at"])).total_seconds()
            if normalized["is_block_trade"] or not 0 <= age <= 300:
                continue
            ticker = normalized["ticker"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", ticker):
                continue
            if ticker.startswith("KXMVE"):
                continue  # Composite products are outside the current single-contract model.
            counts[ticker] += 1
            quantity[ticker] += Decimal(normalized["quantity"])
        except (CaptureError, KeyError, TypeError):
            ignored += 1
    candidates = sorted(counts, key=lambda t: (-counts[t], -quantity[t], t))[:config["candidate_limit"]]
    selected, rejections, events = [], [], set()
    for ticker in candidates:
        try:
            snap = client.snapshot(ticker)
            market = snap["market"]
            book = normalize_orderbook(snap["orderbook_response"])
            bid, ask = book["yes_bid"], book["yes_ask"]
            if market.get("status") not in {"active", "open"} or decimal_value(market.get("notional_value_dollars"), "notional") != 1:
                raise ExperimentError("inactive_or_unsupported_contract")
            if bid is None or ask is None or not Decimal("0.05") <= Decimal(bid) < Decimal(ask) <= Decimal("0.95") or Decimal(ask) - Decimal(bid) > Decimal("0.10"):
                raise ExperimentError("unsuitable_book")
            # All markets are visited each round. Allow two seconds per market
            # for HTTP work; this is an estimate, not a runtime guarantee.
            required = max(config["min_seconds_to_close"], config["markets"] * config["samples"] * (config["interval_seconds"] + 2) + 60)
            if (timestamp(market["close_time"]) - now).total_seconds() < required:
                raise ExperimentError("closing_too_soon")
            event = market.get("event_ticker") or ticker
            if event in events:
                raise ExperimentError("same_event_already_selected")
            depth = snap["orderbook_response"]["orderbook_fp"]
            for side, price in (("yes", Decimal(bid)), ("no", 1 - Decimal(ask))):
                size = sum((Decimal(q) for p, q in depth[side + "_dollars"] if Decimal(p) == price), Decimal("0"))
                if size < 1:
                    raise ExperimentError("thin_book")
            events.add(event)
            selected.append({"ticker": ticker, "recent_prints": counts[ticker], "recent_quantity": str(quantity[ticker]),
                             "snapshot": snap})
            if len(selected) == config["markets"]:
                break
        except (MarketDataError, ModelError, ExperimentError, KeyError, TypeError) as exc:
            rejections.append({"ticker": ticker, "reason": str(exc) if isinstance(exc, ValueError) else "invalid_metadata"})
    return {"selected": selected, "rejected": rejections, "invalid_prints": ignored,
            "candidate_count": len(candidates), "observed_at": now.isoformat(),
            "limitation": "Selection uses one recent public trade page, not all markets or a representative sample."}


def compare_captures(paths: list[Path], config: dict, output_dir: Path, *, prospective: bool = False,
                     fee_records: Path | None = None) -> dict:
    config = deepcopy(config)
    validate_config(config)
    if not 1 <= len(paths) <= 20 or len({p.resolve() for p in paths}) != len(paths):
        raise ExperimentError("Provide one to twenty unique captures")
    fee_options = config.get("fees", {"mode": "assumed", "max_age_seconds": 86400})
    if (fee_options["mode"] == "recorded") != (fee_records is not None):
        raise ExperimentError("Recorded fee mode requires --fees; assumed mode must not supply a fee file")
    recorded_fees, fee_hash = load_fee_records(fee_records) if fee_records else ({}, None)
    output_dir.mkdir(parents=True, exist_ok=False)
    _write_json(output_dir / "config.json", config)
    implementation = implementation_hash()
    _snapshot_source(output_dir, implementation)
    rows, datasets, excluded = [], [], []
    for index, path in enumerate(paths):
        digest = hashlib.sha256()
        frame_count = 0
        first_at = last_at = ticker = None
        for event in read_capture(path, digest=digest):
            if event["type"] == "capture_start":
                ticker = event["ticker"]
            elif event["type"] == "market_frame":
                frame_count += 1
                last_at = timestamp(event["snapshot"]["observed_at"])
                first_at = first_at or last_at
        partitions = frame_partitions(frame_count, Decimal(config["evaluation_fraction"]), config.get("evaluation_windows", 1))
        if not partitions:
            excluded.append({"path": str(path), "sha256": digest.hexdigest(), "frames": frame_count,
                             "reason": "not_enough_frames_for_requested_periods"})
            continue
        split = partitions[0][2]
        dataset = {"path": str(path), "sha256": digest.hexdigest(), "development_frames": split,
                   "evaluation_frames": frame_count - split,
                   "partitions": [{"name": name, "start": first, "end": last} for name, first, last in partitions]}
        datasets.append(dataset)
        fee_record = (select_fee_record(recorded_fees, ticker, first_at, last_at, fee_options["max_age_seconds"])
                      if fee_records else None)
        fee_source = ({"mode": "recorded", "records_sha256": fee_hash, "fee_type": fee_record.fee_type,
                       "observed_at": fee_record.observed_at.isoformat(), "event_override": fee_record.event_override,
                       "recorded_maker_rate": str(fee_record.rate), "recorded_multiplier": str(fee_record.multiplier),
                       "assumption": "Public metadata held constant for this period; scheduled changes and rebates are not modeled."}
                      if fee_record else {"mode": "assumed"})
        for partition, first, last in partitions:
            for profile in config["profiles"]:
                for stress in config["stresses"]:
                    quote = _policy(QuotePolicy, profile["quotes"])
                    if fee_record:
                        quote = replace(quote, maker_fee_rate=fee_record.rate, fee_multiplier=fee_record.multiplier)
                    quote = replace(quote, maker_fee_rate=max(quote.maker_fee_rate, Decimal(stress.get("maker_fee_rate_floor", "0"))))
                    quote = replace(quote, fee_multiplier=quote.fee_multiplier * Decimal(stress["fee_multiplier"]))
                    simulation = _policy(SimulationPolicy, stress["simulation"])
                    report = backtest_maker(path, quote, simulation, strategy=profile["strategy"], start_frame=first, end_frame=last)
                    report["fee_source"] = {**fee_source, "stress_rate_floor": stress.get("maker_fee_rate_floor", "0"),
                                            "stress_multiplier": stress["fee_multiplier"]}
                    if "sha256" in dataset and dataset["sha256"] != report["input_sha256"]:
                        raise ExperimentError("A capture changed during comparison; rerun using immutable inputs")
                    dataset["sha256"] = report["input_sha256"]
                    dataset["ticker"] = report["ticker"]
                    filename = f"{index:02d}-{partition}-{profile['name']}-{stress['name']}.json"
                    _write_json(output_dir / filename, report)
                    filled = Decimal(report["contracts_filled"])
                    coverage = Decimal(report["markout_contracts"]) / filled if filled else Decimal("0")
                    reasons = []
                    thresholds = config["evidence"]
                    if report["frames"] < thresholds["min_frames"]: reasons.append("too_few_frames")
                    if report["duration_seconds"] < thresholds["min_duration_seconds"]: reasons.append("too_short")
                    if report["fill_count"] < thresholds["min_fills"]: reasons.append("too_few_fills")
                    if coverage < Decimal(thresholds["min_markout_coverage"]): reasons.append("insufficient_markouts")
                    if not report["capture_complete"]: reasons.append("incomplete_capture")
                    if (report["failed_frames"] or report["gaps_skipped"] or report["late_trades_excluded"]
                            or report["trade_filters"]["response_overlap"]):
                        reasons.append("data_quality_issues")
                    if profile["strategy"] == "cash": reasons = ["cash_control"]
                    metrics = ("frames", "duration_seconds", "public_trades", "fill_count", "contracts_filled", "fees",
                               "simulated_midpoint_pnl", "simulated_book_exit_pnl", "max_midpoint_drawdown", "max_abs_inventory",
                               "net_yes_inventory", "inventory_abs_seconds", "time_at_inventory_limit_seconds",
                               "mean_markout_after_fees", "failed_frames", "gaps_skipped")
                    rows.append({"ticker": report["ticker"], "dataset": index, "partition": partition,
                                 "profile": profile["name"], "stress": stress["name"],
                                 "fee_mode": fee_source["mode"],
                                 "loss_stop_triggered": report["loss_stop"]["triggered_at"] is not None,
                                 "risk_legs_suppressed": report["loss_stop"]["risk_legs_suppressed"],
                                 "book_exit_complete": report["book_exit"]["complete"],
                                 **{key: report[key] for key in metrics}, "markout_coverage": str(coverage),
                                 "evidence": "insufficient" if reasons else "simulation_thresholds_met",
                                 "reasons": ";".join(reasons), "report": filename})
    if implementation_hash() != implementation:
        raise ExperimentError("Research implementation changed during comparison; rerun with stable code")
    _write_json(output_dir / "excluded-captures.json", {"captures": excluded})
    if not rows:
        raise ExperimentError("No captures have enough frames to compare; inspect excluded-captures.json")
    result = {"schema_version": 1, "implementation_sha256": implementation, "config": config,
              "fee_records_sha256": fee_hash,
              "settings_fixed_before_capture": prospective, "datasets": datasets, "excluded_datasets": excluded,
              "comparisons": rows,
              "window_consistency": summarize_windows(rows),
              "interpretation": "No strategy is selected automatically. Thresholds are screening rules, not statistical proof or trading approval.",
              "capital_assumption": "Each dataset/partition/case starts with its own bankroll; rows are not a pooled portfolio."}
    _write_json(output_dir / "summary.json", result)
    _write_json(output_dir / "window-consistency.json", {"cases": result["window_consistency"]})
    with (output_dir / "window-consistency.csv").open("x", newline="", encoding="utf-8") as handle:
        consistency = result["window_consistency"]
        writer = csv.DictWriter(handle, fieldnames=list(consistency[0]))
        writer.writeheader()
        writer.writerows(consistency)
    with (output_dir / "summary.csv").open("x", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    with (output_dir / "summary.md").open("x", encoding="utf-8") as handle:
        handle.write("# Strategy comparison\n\nAll returns and fills are simulated. No real orders were placed.\n\n")
        handle.write("| Market | Period | Strategy | Stress | Fills | Fees | P&L at midpoint | Max drawdown | Evidence |\n")
        handle.write("| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
        for row in rows:
            values = (row[key] for key in ("ticker", "partition", "profile", "stress", "fill_count", "fees", "simulated_midpoint_pnl", "max_midpoint_drawdown", "evidence"))
            handle.write("| " + " | ".join(str(value).replace("|", "\\|").replace("\n", " ") for value in values) + " |\n")
    return {"output_dir": str(output_dir), "summary": str(output_dir / "summary.json"),
            "cases": len(rows), "datasets": len(datasets), "excluded_datasets": len(excluded),
            "evidence_sufficient_cases": sum(row["evidence"] == "simulation_thresholds_met" for row in rows)}


def run_experiment(config: dict, data_dir: Path, *, client: MarketDataClient | None = None, progress=None) -> dict:
    config = deepcopy(config)
    validate_config(config)
    client = client or MarketDataClient(PRODUCTION_URL)
    if client.base_url not in PRODUCTION_URLS:
        raise ExperimentError("Experiment collection requires approved public production GETs")
    run_dir = data_dir / "experiments" / uuid4().hex
    run_dir.mkdir(parents=True, exist_ok=False)
    implementation = implementation_hash()
    _snapshot_source(run_dir, implementation)
    _write_json(run_dir / "plan.json", {"schema_version": 1, "config": config, "implementation_sha256": implementation,
                                      "sampling_mode": "round_robin",
                                      "created_at": datetime.now(timezone.utc).isoformat()})
    captures = []
    try:
        selection = discover_markets(client, config["collection"])
        _write_json(run_dir / "selection.json", selection)
        if len(selection["selected"]) < config["collection"]["markets"]:
            raise ExperimentError("Not enough eligible active markets; inspect selection.json or use existing captures")
        tickers = [market["ticker"] for market in selection["selected"]]
        fee_path = None
        if config.get("fees", {}).get("mode") == "recorded":
            fee_path = run_dir / "fee-records.json"
            records = [client.fee_metadata(ticker) for ticker in tickers]
            _write_json(fee_path, {"schema_version": 1, "records": records})
            load_fee_records(fee_path)
        if progress:
            progress({"run_dir": str(run_dir), "tickers": tickers, "stage": "collecting"})
        collection = collect_markets(tickers, run_dir, samples=config["collection"]["samples"],
                                     interval=config["collection"]["interval_seconds"], client=client, progress=progress)
        captures = collection["captures"]
        _write_json(run_dir / "collection.json", collection)
        if collection["interrupted"]:
            raise KeyboardInterrupt
        if implementation_hash() != implementation:
            raise ExperimentError("Research code changed after the plan was saved; compare captures as retrospective research")
        result = compare_captures([Path(c["path"]) for c in captures], config, run_dir / "reports", prospective=True,
                                  fee_records=fee_path)
        result.update({"run_dir": str(run_dir), "capture_errors": sum(c["failed"] for c in captures), "complete": all(c["complete"] for c in captures)})
        _write_json(run_dir / "status.json", {"status": "completed", **result})
        return result
    except (ExperimentError, FeeError, CaptureError, MarketDataError, ModelError, OSError, KeyboardInterrupt) as exc:
        _write_json(run_dir / "status.json", {"status": "failed", "captures": captures,
                                           "error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__})
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise ExperimentError(f"Experiment failed; artifacts preserved in {run_dir}: {exc}") from None
