"""Command-line entrypoints for local development."""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys

from kalshiquant.config import ConfigError, Settings, load_env_file
from kalshiquant.logging import configure_logging
from kalshiquant.market_data import MarketDataClient, MarketDataError, save_snapshot
from kalshiquant.research import RecordingError, record_market, replay_recording
from kalshiquant.models import ModelError, decimal_value
from kalshiquant.paper import evaluate_recording
from kalshiquant.strategy import ResearchPolicy
from kalshiquant.demo_api import ExecutionError
from kalshiquant.execution import DemoExecutor, stop_execution
from kalshiquant.market_maker import QuotePolicy, plan_quotes, wire
from kalshiquant.capture import CaptureError, collect_production
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.experiments import ExperimentError, compare_captures, load_experiment, run_experiment, validate_config
from kalshiquant.fees import FeeError


def main() -> int:
    parser = argparse.ArgumentParser(prog="kalshiquant")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-config", help="Validate local configuration.")
    listing = commands.add_parser("list-markets", help="Read one page of open markets; no API key needed.")
    listing.add_argument("--series", help="Filter by series ticker.")
    listing.add_argument("--limit", type=int, default=10)
    listing.add_argument("--cursor", help="Cursor from the preceding page.")
    snapshot = commands.add_parser("snapshot", help="Read and save one market and its order book.")
    snapshot.add_argument("ticker")
    recorder = commands.add_parser("record", help="Record a finite sequence of public market observations.")
    recorder.add_argument("ticker")
    recorder.add_argument("--samples", type=int, default=10)
    recorder.add_argument("--interval", type=float, default=5, help="Minimum seconds between completed attempts (1–3600).")
    capture = commands.add_parser("collect-live", help="Capture real public books and trades without an API key or orders.")
    capture.add_argument("ticker")
    capture.add_argument("--samples", type=int, default=30)
    capture.add_argument("--interval", type=float, default=2)
    capture.add_argument("--data-dir", type=Path)
    backtest = commands.add_parser("backtest-maker", help="Simulate maker queues and fills from a live capture, entirely offline.")
    backtest.add_argument("path", type=Path)
    backtest.add_argument("--output", type=Path)
    backtest.add_argument("--strategy", choices=["adaptive", "fixed", "join", "cash"], default="adaptive")
    backtest.add_argument("--queue-model", choices=["strict", "price_levels"], default="strict")
    backtest.add_argument("--forecasts", type=Path)
    backtest.add_argument("--max-forecast-age", type=int, default=300)
    research = commands.add_parser("research-run", help="Discover active real markets, record public data, and compare strategies without credentials.")
    research.add_argument("--config", type=Path, default=Path("experiments/maker.json"))
    research.add_argument("--samples", type=int, help="Override the bounded sample count per market.")
    research.add_argument("--markets", type=int, help="Override the market count (1–4).")
    research.add_argument("--data-dir", type=Path)
    comparison = commands.add_parser("research-compare", help="Compare strategies and stresses on saved captures offline.")
    comparison.add_argument("paths", type=Path, nargs="+")
    comparison.add_argument("--config", type=Path, default=Path("experiments/maker.json"))
    comparison.add_argument("--fees", type=Path, help="Previously recorded public fee metadata; requires recorded fee mode.")
    comparison.add_argument("--windows", type=int, help="Split the later period into 1–10 disjoint evaluation windows.")
    comparison.add_argument("--output-dir", type=Path, required=True, help="New directory for JSON, CSV and Markdown reports.")
    for option, default in (("bankroll", "100"), ("latency", "1"), ("queue-multiplier", "1"),
                            ("fee-rounding", "0.0001"), ("max-gross-contracts", "10"), ("loss-stop", "0"),
                            ("exit-fee-rate", "0.07")):
        backtest.add_argument("--" + option, default=default)
    replay = commands.add_parser("replay", help="Analyze a recording offline; no account or network needed.")
    replay.add_argument("path", type=Path)
    evaluation = commands.add_parser("evaluate", help="Run a cash-limited paper entry simulation offline.")
    evaluation.add_argument("path", type=Path)
    evaluation.add_argument("--forecasts", type=Path, required=True)
    evaluation.add_argument("--output", type=Path, help="Write a new JSON report; never overwrite an existing file.")
    for name, default in (("bankroll", "100"), ("min-edge", "0.02"), ("slippage", "0.02"),
                          ("fee-rate", "0.07"), ("fee-multiplier", "1"), ("fee-rounding", "0.01")):
        evaluation.add_argument("--" + name, default=default)
    evaluation.add_argument("--max-contracts", type=int, default=10)
    evaluation.add_argument("--max-forecast-age", type=int, default=300)
    evaluation.add_argument("--max-execution-gap", type=int, default=30)
    for name, description in (("demo-status", "Reconcile owned demo orders, fills, and positions."),
                              ("demo-cancel-all", "Cancel orders owned by the local demo journal."),
                              ("demo-stop", "Persistently block new demo orders; does not cancel orders.")):
        demo = commands.add_parser(name, help=description)
        demo.add_argument("--state-dir", type=Path)
    placement = commands.add_parser("demo-place", help="Place one risk-checked demo limit order.")
    placement.add_argument("ticker")
    placement.add_argument("--side", choices=["yes", "no"], required=True)
    placement.add_argument("--price", required=True, help="Price of the selected outcome in dollars.")
    placement.add_argument("--quantity", type=int, default=1)
    placement.add_argument("--ioc", action="store_true", help="Use immediate-or-cancel instead of expiring post-only.")
    placement.add_argument("--state-dir", type=Path)
    cancellation = commands.add_parser("demo-cancel", help="Cancel one order owned by the demo journal.")
    cancellation.add_argument("order_id")
    cancellation.add_argument("--state-dir", type=Path)
    cycle = commands.add_parser("demo-cycle", help="Use a fresh forecast to submit at most one demo IOC entry.")
    cycle.add_argument("ticker")
    cycle.add_argument("--forecasts", type=Path, required=True)
    cycle.add_argument("--state-dir", type=Path)
    preview = commands.add_parser("quote-plan", help="Explain two-sided quotes for a saved snapshot, offline.")
    preview.add_argument("path", type=Path)
    preview.add_argument("--inventory", default="0")
    maker = commands.add_parser("demo-make", help="Run a finite inventory-aware demo market-making session.")
    maker.add_argument("ticker")
    maker.add_argument("--cycles", type=int, default=3)
    maker.add_argument("--interval", type=float, default=5)
    maker.add_argument("--max-runtime", type=int, default=120)
    maker.add_argument("--forecasts", type=Path)
    maker.add_argument("--state-dir", type=Path)
    for command in (preview, maker, backtest):
        for option, default in (("half-spread", "0.03"), ("min-edge", "0.01"), ("inventory-skew", "0.01"),
                                ("max-inventory", "2"), ("maker-fee-rate", "0.0175"), ("fee-multiplier", "1")):
            command.add_argument("--" + option, default=default)
    for command in (preview, backtest):
        command.add_argument("--inventory-edge-relief", default="0",
                             help="Research allowance for reducing existing inventory, in dollars per contract.")
    backtest.add_argument("--exit-floor", default="0",
                          help="Price each simulated buy's exit at b plus this many dollars or beyond, rounded "
                               "to the cent (0: off; closes by orders it never priced are unchecked; ADR-035).")
    backtest.add_argument("--exit-release", default="1",
                          help="Give a buy's floor up while fair value is more than this far below b (1: never).")
    args = parser.parse_args()

    def quote_policy():
        return QuotePolicy(min_half_spread=decimal_value(args.half_spread, "half_spread"),
                           inventory_edge_relief=decimal_value(getattr(args, "inventory_edge_relief", "0"), "inventory_edge_relief"),
                           exit_floor=decimal_value(getattr(args, "exit_floor", "0"), "exit_floor"),
                           exit_release=decimal_value(getattr(args, "exit_release", "1"), "exit_release"),
                           **{name: decimal_value(getattr(args, name), name) for name in
                              ("min_edge", "inventory_skew", "max_inventory", "maker_fee_rate", "fee_multiplier")})

    if args.command == "demo-stop":
        try:
            load_env_file()
            state_dir = args.state_dir or Path(os.environ.get("KQ_DATA_DIR", "data")).expanduser() / "demo"
            print(json.dumps(stop_execution(state_dir), indent=2))
        except (ExecutionError, ConfigError, OSError):
            parser.exit(1, "Unable to write the demo emergency stop; check the state directory and permissions\n")
        return 0

    # Offline analysis must not depend on current API credentials or .env state.
    if args.command in {"replay", "evaluate", "quote-plan", "backtest-maker", "research-compare"}:
        try:
            if args.command == "replay":
                result = replay_recording(args.path)
            elif args.command == "research-compare":
                config = load_experiment(args.config)
                if args.windows is not None:
                    config["evaluation_windows"] = args.windows
                result = compare_captures(args.paths, config, args.output_dir, fee_records=args.fees)
            elif args.command == "backtest-maker":
                simulation = SimulationPolicy(
                    queue_model=args.queue_model,
                    bankroll=decimal_value(args.bankroll, "bankroll"),
                    loss_stop=decimal_value(args.loss_stop, "loss_stop"),
                    exit_fee_rate=decimal_value(args.exit_fee_rate, "exit_fee_rate"),
                    max_forecast_age_seconds=args.max_forecast_age,
                    latency_seconds=decimal_value(args.latency, "latency"),
                    queue_multiplier=decimal_value(args.queue_multiplier, "queue_multiplier"),
                    fee_rounding=decimal_value(args.fee_rounding, "fee_rounding"),
                    max_gross_contracts=decimal_value(args.max_gross_contracts, "max_gross_contracts"))
                result = backtest_maker(args.path, quote_policy(), simulation, strategy=args.strategy,
                                        forecast_path=args.forecasts)
            elif args.command == "quote-plan":
                snapshot = json.loads(args.path.read_text(encoding="utf-8"))
                plan, state = plan_quotes(snapshot, decimal_value(args.inventory, "inventory"), quote_policy())
                result = wire(plan)
            else:
                decimal_fields = {name: decimal_value(getattr(args, name), name) for name in
                                  ("bankroll", "min_edge", "slippage", "fee_rate", "fee_multiplier", "fee_rounding")}
                policy = ResearchPolicy(**decimal_fields, max_contracts=args.max_contracts,
                                        max_forecast_age_seconds=args.max_forecast_age,
                                        max_execution_gap_seconds=args.max_execution_gap)
                result = evaluate_recording(args.path, args.forecasts, policy)
            rendered = json.dumps(result, indent=2, allow_nan=False)
            if args.command in {"evaluate", "backtest-maker"} and args.output:
                with args.output.open("x", encoding="utf-8") as handle:
                    handle.write(rendered + "\n")
            print(rendered)
        except (RecordingError, CaptureError, ExperimentError, FeeError, ModelError, MarketDataError, OSError, json.JSONDecodeError) as exc:
            parser.exit(1, f"Offline research failed: {exc}\n")
        return 0

    if args.command == "research-run":
        try:
            config = load_experiment(args.config)
            for name in ("samples", "markets"):
                if getattr(args, name) is not None:
                    config["collection"][name] = getattr(args, name)
            validate_config(config)
            load_env_file()
            directory = args.data_dir or Path(os.environ.get("KQ_DATA_DIR", "data")).expanduser()
            def progress(status):
                count = status.get("samples_succeeded", 0) + status.get("samples_failed", 0)
                if status.get("stage") or count == 1 or count % 10 == 0:
                    print(json.dumps(status), file=sys.stderr, flush=True)
            result = run_experiment(config, directory, progress=progress)
            print(json.dumps(result, indent=2))
            return 0 if result["complete"] and not result["capture_errors"] else 1
        except KeyboardInterrupt:
            return 130
        except (ExperimentError, FeeError, CaptureError, ConfigError, MarketDataError, ModelError, OSError) as exc:
            parser.exit(1, f"Research experiment failed: {exc}\n")

    if args.command == "collect-live":
        try:
            # Only literal local config for trust roots and storage. Demo key and
            # environment selection never enter this explicitly public GET path.
            load_env_file()
            directory = args.data_dir or Path(os.environ.get("KQ_DATA_DIR", "data")).expanduser()
            result = collect_production(args.ticker, directory, samples=args.samples, interval=args.interval,
                                        progress=lambda status: print(json.dumps(status), file=sys.stderr, flush=True))
            print(json.dumps(result, indent=2))
            return 130 if result["reason"] == "interrupted" else 0 if result["complete"] and not result["failed"] else 1
        except (ConfigError, CaptureError, MarketDataError, OSError) as exc:
            parser.exit(1, f"Public capture failed: {exc}\n")

    try:
        load_env_file()
        settings = Settings.from_env()
    except (ConfigError, OSError) as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    configure_logging(settings.log_level)

    if args.command.startswith("demo-"):
        try:
            executor = DemoExecutor.from_settings(settings, state_dir=args.state_dir)
            if args.command == "demo-place":
                result = executor.place(args.ticker, args.side, args.quantity, decimal_value(args.price, "price"), post_only=not args.ioc)
            elif args.command == "demo-cancel":
                result = executor.cancel(args.order_id)
            elif args.command == "demo-cancel-all":
                result = executor.cancel_all()
            elif args.command == "demo-cycle":
                from kalshiquant.demo_cycle import run_demo_cycle
                result = run_demo_cycle(executor, args.ticker, args.forecasts)
            elif args.command == "demo-make":
                from kalshiquant.maker_runner import run_market_maker
                result = run_market_maker(executor, args.ticker, cycles=args.cycles, interval=args.interval,
                                         policy=quote_policy(), forecast_path=args.forecasts,
                                         max_runtime_seconds=args.max_runtime)
            else:
                result = executor.reconcile()
            print(json.dumps(result, indent=2, allow_nan=False))
            if result.get("interrupted"):
                return 130
            if args.command == "demo-make" and (result.get("reason") not in {"completed", "runtime_limit"} or not result.get("cleanup_complete")):
                return 1
            return 1 if result.get("failed_order_ids") or result.get("unresolved_submissions") else 0
        except (ExecutionError, ModelError) as exc:
            parser.exit(1, f"Demo command failed: {exc}\n")
        except (OSError, sqlite3.Error):
            parser.exit(1, "Demo state or certificate configuration could not be opened safely\n")

    if args.command == "check-config":
        logging.getLogger(__name__).info(
            "configuration_loaded",
            extra={"context": {"env": settings.env, "data_dir": str(settings.data_dir)}},
        )
        return 0

    client = MarketDataClient(settings.kalshi_rest_base_url)
    try:
        if args.command == "list-markets":
            result = client.list_markets(series=args.series, limit=args.limit, cursor=args.cursor)
        elif args.command == "record":
            result = record_market(client, args.ticker, settings.data_dir, samples=args.samples, interval=args.interval)
        else:
            result = client.snapshot(args.ticker)
            path = save_snapshot(result, settings.data_dir)
            logging.getLogger(__name__).info("snapshot_saved", extra={"context": {"ticker": args.ticker, "path": str(path)}})
        print(json.dumps(result, indent=2, allow_nan=False))
    except (MarketDataError, RecordingError, OSError) as exc:
        parser.exit(1, f"Research command failed: {exc}\n")
    if args.command == "record":
        if result["interrupted"]:
            return 130
        if result["failed"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

