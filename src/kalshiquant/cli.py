"""Command-line entrypoints for local development."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from kalshiquant.config import ConfigError, Settings, load_env_file
from kalshiquant.logging import configure_logging
from kalshiquant.market_data import MarketDataClient, MarketDataError, save_snapshot
from kalshiquant.research import RecordingError, record_market, replay_recording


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
    replay = commands.add_parser("replay", help="Analyze a recording offline; no account or network needed.")
    replay.add_argument("path", type=Path)
    args = parser.parse_args()

    # Offline analysis must not depend on current API credentials or .env state.
    if args.command == "replay":
        try:
            print(json.dumps(replay_recording(args.path), indent=2, allow_nan=False))
        except RecordingError as exc:
            parser.exit(1, f"Replay failed: {exc}\n")
        return 0

    try:
        load_env_file()
        settings = Settings.from_env()
    except (ConfigError, OSError) as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    configure_logging(settings.log_level)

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

