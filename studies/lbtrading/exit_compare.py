"""Experiment 5: the per-fill exit floor against the maker's inventory-skew exit, on recorded books.

``compare`` runs the package's offline maker (``backtest_maker``) on every finished
capture that ``window_capture.py record`` wrote, under each case and condition below,
and sets the result against the market's settlement from ``outcomes.json``. ``tapes``
saves the complete public tape of every recorded market in the files that
``round_trips.py report`` reads, so the blind exit of section 6 of the 2026-12-10 note
is replayed on exactly the markets the maker ran on.

    PYTHONPATH=src python studies/lbtrading/window_capture.py outcomes data/exp5/rec
    PYTHONPATH=src python studies/lbtrading/exit_compare.py compare data/exp5/rec data/exp5/compare
    PYTHONPATH=src python studies/lbtrading/exit_compare.py tapes data/exp5/rec data/exp5/tapes
    python studies/lbtrading/round_trips.py report data/exp5/tapes

The cases and conditions were written down before any recording was run through the
maker. ``skew`` is the package's maker as it is: quotes around a smoothed microprice
with inventory skew, whose ask after a buy is its exit. The ``floor`` cases add the
exit floor of ADR-035 at one cent, the blind exit's threshold, never released or
released two or five cents underwater. ``join`` quotes the best bid and ask, which in a
one-cent book is a quote on both sides one threshold apart, the way rule 2 of section 6
runs the reported mechanism; its floor cases hold the exit when the touch moves away.
The 15-minute crypto series have fee type ``quadratic``, which charges makers nothing,
so the maker fee is zero (read from the series on 2026-12-11; ``tapes`` records it again).

Each capture is one market's window. Markets that close together move together, so
intervals resample clock windows, as ``round_trips.py`` does. Results are simulated
fills and settlements, not executions, and say nothing about profitability elsewhere.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
from math import fsum
from pathlib import Path
import random
from statistics import median
import sys
import time

from kalshiquant.capture import CaptureError, read_capture
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.market_data import normalize_orderbook
from kalshiquant.market_maker import QuotePolicy

ZERO = Decimal("0")
CENT = Decimal("0.01")
# name: (strategy, quote fields) -- fixed before any capture was run through the maker.
CASES = {
    "skew": ("adaptive", {}),
    "floor": ("adaptive", {"exit_floor": "0.01"}),
    "floor_release_5c": ("adaptive", {"exit_floor": "0.01", "exit_release": "0.05"}),
    "floor_release_2c": ("adaptive", {"exit_floor": "0.01", "exit_release": "0.02"}),
    "join": ("join", {}),
    "join_floor": ("join", {"exit_floor": "0.01"}),
    "join_floor_release_5c": ("join", {"exit_floor": "0.01", "exit_release": "0.05"}),
}
CONDITIONS = {
    "strict": {"queue_model": "strict"},
    "price_levels": {"queue_model": "price_levels"},
    "strict_slow": {"queue_model": "strict", "latency_seconds": "3", "queue_multiplier": "2"},
    "price_levels_slow": {"queue_model": "price_levels", "latency_seconds": "3", "queue_multiplier": "2"},
}
BASE_QUOTES = {"maker_fee_rate": "0"}
PAIRS = (("floor", "skew"), ("floor_release_5c", "skew"), ("floor_release_2c", "skew"),
         ("join_floor", "join"), ("join_floor_release_5c", "join"))
# A capture spanning less leaves the maker little time before its one-minute close buffer;
# set before any recording was run through the maker, like the cases.
MIN_SPAN_SECONDS = 300.0


class CompareError(ValueError):
    pass


def quote_policy(case: str) -> QuotePolicy:
    fields = {**BASE_QUOTES, **CASES[case][1]}
    return replace(QuotePolicy(), **{name: Decimal(value) for name, value in fields.items()})


def simulation_policy(condition: str) -> SimulationPolicy:
    fields = CONDITIONS[condition]
    return replace(SimulationPolicy(), **{name: value if name == "queue_model" else Decimal(value)
                                         for name, value in fields.items()})


def finished_captures(directory: Path) -> list[dict]:
    """Captures of the journal's windows whose files read back whole, with their market's close and span."""
    journal = Path(directory) / "windows.jsonl"
    if not journal.exists():
        raise CompareError("no windows.jsonl: record windows first")
    rows = []
    for line in journal.read_text(encoding="utf-8").splitlines():
        window = json.loads(line)
        for capture in window["captures"]:
            path = Path(capture["path"])
            frames, first, last = 0, None, None
            try:
                for event in read_capture(path):
                    if event["type"] == "market_frame":
                        frames += 1
                        first, last = first or event["recorded_at"], event["recorded_at"]
            except (CaptureError, OSError):
                continue
            span = (datetime.fromisoformat(last) - datetime.fromisoformat(first)).total_seconds() if frames else 0.0
            rows.append({"ticker": capture["ticker"], "series": capture["ticker"].split("-")[0], "path": str(path),
                         "close_time": window["close_time"], "complete": capture["complete"],
                         "planned_stop": bool(window.get("planned_stop")),
                         "user_interrupt": bool(window.get("user_interrupt")),
                         "frames": frames, "span_seconds": span})
    return rows


def screen(captures: list[dict], min_span: float = MIN_SPAN_SECONDS) -> tuple[list[dict], list[dict]]:
    """One capture per market, the one with the most frames, and none spanning less than ``min_span`` seconds."""
    best, excluded = {}, []
    for capture in captures:
        held = best.get(capture["ticker"])
        if held is not None and held["frames"] >= capture["frames"]:
            dropped = capture
        else:
            best[capture["ticker"]], dropped = capture, held
        if dropped is not None:
            excluded.append({"ticker": dropped["ticker"], "path": dropped["path"], "reason": "duplicate",
                             "frames": dropped["frames"]})
    kept = []
    for capture in best.values():
        if capture["span_seconds"] < min_span:
            excluded.append({"ticker": capture["ticker"], "path": capture["path"], "reason": "short",
                             "span_seconds": capture["span_seconds"]})
        else:
            kept.append(capture)
    return kept, excluded


def _settlement(report: dict, result: str | None):
    if result == "yes":
        return Decimal(report["settlement_pnl_if_yes"])
    if result == "no":
        return Decimal(report["settlement_pnl_if_no"])
    return None


def run_one(job: tuple) -> dict:
    """One capture under one case and condition: the figures the comparison keeps."""
    capture, case, condition, result = job
    report = backtest_maker(Path(capture["path"]), quote_policy(case), simulation_policy(condition),
                            strategy=CASES[case][0])
    trips = report["round_trips"]
    settled = _settlement(report, result)
    trip_total = fsum(float(Decimal(t["profit_per_contract"]) * Decimal(t["quantity"])) for t in trips["closed"])
    open_total = None
    if result in {"yes", "no"}:
        open_total = fsum(float(((1 if entry["side"] == result else 0) - Decimal(entry["price"])) * Decimal(entry["quantity"])
                                - _entry_fee(report, entry)) for entry in trips["open_entries"])
        # The pairing is bookkeeping: closed trips and open buys must add up to the settlement.
        if abs(trip_total + open_total - float(settled)) > 1e-6:
            raise CompareError(f"trips and open buys do not add up to the settlement for {capture['ticker']}")
    fills = report["fills"]
    return {"ticker": capture["ticker"], "series": capture["series"], "close_time": capture["close_time"],
            "case": case, "condition": condition, "result": result, "complete": capture["complete"],
            "frames": report["frames"], "failed_frames": report["failed_frames"], "gaps_skipped": report["gaps_skipped"],
            "public_trades": report["public_trades"], "data_gap_trades": report["trade_filters"]["data_gap"],
            "fills": report["fill_count"], "contracts": float(Decimal(report["contracts_filled"])),
            "settlement_pnl": float(settled) if settled is not None else None,
            "midpoint_pnl": float(Decimal(report["simulated_midpoint_pnl"])) if report["simulated_midpoint_pnl"] is not None else None,
            "closed_contracts": float(Decimal(trips["contracts"])), "open_contracts": float(Decimal(trips["contracts_open"])),
            "trip_total": trip_total, "open_total": open_total,
            "exit_legs": report["exit_floor"]["exit_rounds_by_basis"],
            "by_basis": {basis: {"contracts": float(Decimal(row["contracts"])),
                                 "total": fsum(float(Decimal(t["profit_per_contract"]) * Decimal(t["quantity"]))
                                               for t in trips["closed"] if t["exit_basis"] == basis)}
                         for basis, row in trips["by_basis"].items()},
            "queue": [{"ahead": float(Decimal(f["queue_ahead_at_placement"])), "closing": Decimal(f["closed_quantity"]) > 0,
                       "price": float(Decimal(f["price"])), "seconds_resting": f["seconds_resting"],
                       "quantity": float(Decimal(f["quantity"]))} for f in fills]}


def _entry_fee(report: dict, entry: dict) -> Decimal:
    """The fee of the part of the fill that is still open."""
    for fill in report["fills"]:
        if fill["trade_id"] == entry["trade_id"]:
            return Decimal(fill["fee"]) / Decimal(fill["quantity"]) * Decimal(entry["quantity"])
    raise CompareError("an open buy has no fill")


def _interval(per_window: list[tuple[float, float]], resamples: int, rng: random.Random):
    """The ratio of sums and its 95% percentile interval, resampling clock windows."""
    numerator, denominator = fsum(n for n, _ in per_window), fsum(d for _, d in per_window)
    value = numerator / denominator if denominator else None
    if len(per_window) < 10 or not denominator:
        return {"value": value, "low": None, "high": None, "windows": len(per_window)}
    draws = []
    for _ in range(resamples):
        sample = [per_window[rng.randrange(len(per_window))] for _ in per_window]
        total = fsum(d for _, d in sample)
        if total:
            draws.append(fsum(n for n, _ in sample) / total)
    draws.sort()
    return {"value": value, "low": draws[int(0.025 * len(draws))], "high": draws[int(0.975 * len(draws)) - 1],
            "windows": len(per_window)}


def _quantiles(values: list[float]) -> dict:
    if not values:
        return {"fills": 0}
    ordered = sorted(values)
    pick = lambda share: ordered[min(len(ordered) - 1, int(share * len(ordered)))]  # noqa: E731
    return {"fills": len(ordered), "at_front": sum(value == 0 for value in ordered) / len(ordered),
            "median": median(ordered), "p75": pick(0.75), "p90": pick(0.90), "max": ordered[-1]}


def summarise(rows: list[dict], resamples: int = 2000, seed: int = 0) -> dict:
    """Totals per case and condition, per series, paired differences and queue places."""
    rng = random.Random(seed)
    groups = defaultdict(list)
    for row in rows:
        for series in ("all", row["series"]):
            groups[(row["case"], row["condition"], series)].append(row)
    table = []
    for (case, condition, series), members in sorted(groups.items()):
        settled = [row for row in members if row["settlement_pnl"] is not None]
        windows = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0])
        for row in settled:
            cell = windows[row["close_time"]]
            cell[0] += row["settlement_pnl"]
            cell[1] += row["contracts"]
            cell[2] += row["trip_total"]
            cell[3] += row["closed_contracts"]
            cell[4] += row["open_contracts"]
        cells = [windows[close] for close in sorted(windows)]
        table.append({"case": case, "condition": condition, "series": series, "markets": len(members),
                      "settled_markets": len(settled), "fills": sum(row["fills"] for row in members),
                      "contracts": fsum(row["contracts"] for row in members),
                      "settlement_pnl_dollars": fsum(row["settlement_pnl"] for row in settled),
                      "cents_per_contract": _scaled(_interval([(c[0], c[1]) for c in cells], resamples, rng)),
                      # A trip fills an entry and an exit; the replay of section 6 counts entries.
                      "cents_per_entry_contract": _scaled(_interval([(c[0], c[3] + c[4]) for c in cells], resamples, rng)),
                      "trip_cents_per_closed_contract": _scaled(_interval([(c[2], c[3]) for c in cells], resamples, rng)),
                      "completion": _interval([(c[3], c[3] + c[4]) for c in cells], resamples, rng),
                      "open_contracts_at_end": fsum(row["open_contracts"] for row in members),
                      "exit_legs": {basis: sum(row["exit_legs"][basis] for row in members)
                                    for basis in ("quote", "floor", "released", "held")},
                      "trips_by_basis": {basis: {"contracts": fsum(row["by_basis"][basis]["contracts"] for row in members),
                                                 "dollars": fsum(row["by_basis"][basis]["total"] for row in members)}
                                         for basis in ("quote", "floor", "released", "unchecked")},
                      "queue_ahead_opening": _quantiles([f["ahead"] for row in members for f in row["queue"] if not f["closing"]]),
                      "queue_ahead_closing": _quantiles([f["ahead"] for row in members for f in row["queue"] if f["closing"]])})
    paired = []
    index = {(row["case"], row["condition"], row["ticker"]): row for row in rows}
    for treated, control in PAIRS:
        for condition in CONDITIONS:
            for series in ("all", *sorted({row["series"] for row in rows})):
                windows = defaultdict(lambda: [0.0, 0.0])
                for (case, cond, ticker), row in index.items():
                    if case != treated or cond != condition or row["settlement_pnl"] is None:
                        continue
                    if series != "all" and row["series"] != series:
                        continue
                    base = index.get((control, condition, ticker))
                    if base is None or base["settlement_pnl"] is None:
                        continue
                    windows[row["close_time"]][0] += row["settlement_pnl"] - base["settlement_pnl"]
                    windows[row["close_time"]][1] += 1
                cells = [windows[close] for close in sorted(windows)]
                difference = _interval([(c[0], c[1]) for c in cells], resamples, rng)
                paired.append({"treated": treated, "control": control, "condition": condition, "series": series,
                               "markets": int(fsum(c[1] for c in cells)),
                               "dollars_per_market": difference})
    return {"rows": table, "paired": paired}


def _scaled(interval: dict) -> dict:
    return {key: (value * 100 if isinstance(value, float) and key != "windows" else value) for key, value in interval.items()}


def book_depth(captures: list[dict]) -> dict:
    """Contracts resting at the best YES bid and best YES ask in recorded books, by series, entries 10 to 90 cents."""
    sizes = defaultdict(list)
    for capture in captures:
        for event in read_capture(Path(capture["path"])):
            if event["type"] != "market_frame":
                continue
            book = event["snapshot"]["orderbook_response"]
            top = normalize_orderbook(book)
            if top["yes_bid"] is None or top["yes_ask"] is None:
                continue
            bid, ask = Decimal(top["yes_bid"]), Decimal(top["yes_ask"])
            levels = book["orderbook_fp"]
            if Decimal("0.10") <= bid and ask <= Decimal("0.90"):
                at_bid = fsum(float(q) for p, q in levels["yes_dollars"] if Decimal(p) == bid)
                at_ask = fsum(float(q) for p, q in levels["no_dollars"] if Decimal(p) == 1 - ask)
                sizes[capture["series"]].extend((at_bid, at_ask))
                sizes["all"].extend((at_bid, at_ask))
    return {series: {"sides": len(values), "median": median(values), "p25": sorted(values)[len(values) // 4],
                     "p75": sorted(values)[3 * len(values) // 4]} for series, values in sizes.items() if values}


def compare(directory: Path, output: Path, *, workers: int = 4, resamples: int = 2000,
            min_span: float = MIN_SPAN_SECONDS) -> dict:
    output = Path(output)
    captures, excluded = screen(finished_captures(directory), min_span)
    if not captures:
        raise CompareError("no finished capture to compare")
    output.mkdir(parents=True, exist_ok=False)
    settled_path = Path(directory) / "outcomes.json"
    outcomes = json.loads(settled_path.read_text(encoding="utf-8"))["markets"] if settled_path.exists() else {}
    results = {capture["ticker"]: (outcomes.get(capture["ticker"]) or {}).get("result") for capture in captures}
    jobs = [(capture, case, condition, results[capture["ticker"]])
            for capture in captures for case in CASES for condition in CONDITIONS]
    started = time.monotonic()
    if workers <= 1:
        rows = [run_one(job) for job in jobs]
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(run_one, jobs, chunksize=4))
    summary = {"captures": len(captures), "settled": sum(result in {"yes", "no"} for result in results.values()),
               "cases": {name: {"strategy": strategy, "quotes": {**BASE_QUOTES, **fields}}
                         for name, (strategy, fields) in CASES.items()},
               "conditions": CONDITIONS, "seconds": round(time.monotonic() - started, 1),
               "data_quality": {"failed_frames": sum(r["failed_frames"] for r in rows if r["case"] == "skew" and r["condition"] == "strict"),
                                "gaps_skipped": sum(r["gaps_skipped"] for r in rows if r["case"] == "skew" and r["condition"] == "strict"),
                                "public_trades": sum(r["public_trades"] for r in rows if r["case"] == "skew" and r["condition"] == "strict"),
                                "data_gap_trades": sum(r["data_gap_trades"] for r in rows if r["case"] == "skew" and r["condition"] == "strict"),
                                "complete_captures": sum(c["complete"] for c in captures),
                                "planned_stops": sum(c["planned_stop"] for c in captures),
                                "user_interrupts": sum(c["user_interrupt"] for c in captures),
                                "span_seconds": {"min": min(c["span_seconds"] for c in captures),
                                                 "median": median(c["span_seconds"] for c in captures),
                                                 "max": max(c["span_seconds"] for c in captures)},
                                "excluded": excluded},
               "book_depth_10_to_90c": book_depth(captures),
               **summarise(rows, resamples=resamples)}
    (output / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    with open(output / "rows.csv", "w", newline="", encoding="utf-8") as handle:
        fields = [name for name in rows[0] if name not in {"queue", "exit_legs", "by_basis"}]
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    with open(output / "fills.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("ticker", "case", "condition", "price", "quantity", "closing", "ahead", "seconds_resting"))
        for row in rows:
            for fill in row["queue"]:
                writer.writerow((row["ticker"], row["case"], row["condition"], fill["price"], fill["quantity"],
                                 int(fill["closing"]), fill["ahead"], fill["seconds_resting"]))
    return {"output": str(output), "captures": summary["captures"], "settled": summary["settled"],
            "excluded": len(excluded), "runs": len(rows), "seconds": summary["seconds"]}


# ---------------------------------------------------------------- tapes for the blind exit

def save_tapes(reader, directory: Path, recording: Path) -> dict:
    """Every print of each recorded, settled market, in the files ``round_trips.py report`` reads."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from round_trips import _TRADE_FIELDS, _WINDOW_FIELDS, _saved_print, _writable  # noqa: E402

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    tickers = sorted(capture["ticker"] for capture in screen(finished_captures(recording))[0])
    skipped, saved, fees = [], 0, {}
    with open(directory / "trades.csv", "x", newline="", encoding="utf-8") as trades_file, \
            open(directory / "windows.csv", "x", newline="", encoding="utf-8") as windows_file:
        trades, listing = csv.writer(trades_file), csv.writer(windows_file)
        trades.writerow(_TRADE_FIELDS)
        listing.writerow(_WINDOW_FIELDS)
        for ticker in tickers:
            series = ticker.split("-")[0]
            try:
                if series not in fees:
                    record = reader.get(f"/series/{series}").get("series", {})
                    fees[series] = {"fee_type": record.get("fee_type"), "fee_multiplier": record.get("fee_multiplier")}
                market = reader.get(f"/markets/{ticker}")["market"]
                value = market.get("settlement_value_dollars")
                if value in (None, "") or market.get("result") not in {"yes", "no"}:
                    skipped.append({"ticker": ticker, "reason": "not settled"})
                    continue
                close = int(datetime.fromisoformat(market["close_time"].replace("Z", "+00:00")).timestamp())
                rows, seen, cursor, pages = [], set(), None, 0
                while True:
                    payload = reader.get("/markets/trades", {"ticker": ticker, "limit": 1000, "cursor": cursor})
                    pages += 1
                    for trade in payload.get("trades", []):
                        if trade["trade_id"] not in seen:
                            seen.add(trade["trade_id"])
                            rows.append(_saved_print(close, ticker, trade))
                    cursor = payload.get("cursor")
                    if not cursor or not payload.get("trades"):
                        break
                    if pages >= 400:
                        raise CompareError("tape longer than 400 pages")
                entry = _writable((ticker, series, close, market.get("open_time", ""), market["close_time"],
                                   market["result"], value, len(rows), pages))
            except (CompareError, KeyError, TypeError, ValueError) as exc:
                skipped.append({"ticker": ticker, "reason": str(exc) or type(exc).__name__})
                continue
            trades.writerows(reversed(rows))        # the venue lists newest first; save oldest first
            listing.writerow(entry)
            saved += 1
    meta = {"markets_saved": saved, "skipped": skipped, "fees": fees, "recording": str(recording)}
    (directory / "fetch_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the exit floor with the maker's own exit on recorded books.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("compare", help="run the offline maker on every finished capture")
    run.add_argument("recording", type=Path)
    run.add_argument("output", type=Path)
    run.add_argument("--workers", type=int, default=4)
    run.add_argument("--resamples", type=int, default=2000)
    tape = commands.add_parser("tapes", help="save complete tapes of the recorded markets for round_trips.py")
    tape.add_argument("recording", type=Path)
    tape.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "compare":
            print(json.dumps(compare(args.recording, args.output, workers=args.workers, resamples=args.resamples)))
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from taker_flow import PublicReader  # noqa: E402
            print(json.dumps(save_tapes(PublicReader(), args.output, args.recording)))
    except (CompareError, CaptureError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
