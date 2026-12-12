"""Experiment 5: the per-fill exit floor against the maker's inventory-skew exit, on recorded books.

``compare`` runs the package's offline maker (``backtest_maker``) under each case and
condition below on one finished capture per market that ``window_capture.py record``
wrote: the one with the most frames, if it spans at least ``MIN_SPAN_SECONDS``. It sets
each result against the market's settlement from ``outcomes.json``. ``tapes`` saves the
complete public tape of every settled market that ``compare`` keeps (settlement is read
again when the tapes are saved) in the files that ``round_trips.py report`` reads, so the
blind exit of section 6 of the 2026-12-10 note is replayed on the markets the maker ran
on; its ``fetch_meta.json`` lists the markets it did not save and why.

    PYTHONPATH=src python studies/lbtrading/window_capture.py outcomes data/exp5/rec
    PYTHONPATH=src python studies/lbtrading/exit_compare.py compare data/exp5/rec data/exp5/compare
    PYTHONPATH=src python studies/lbtrading/exit_compare.py tapes data/exp5/rec data/exp5/tapes
    python studies/lbtrading/round_trips.py report data/exp5/tapes > data/exp5/blind_lot100.json
    python studies/lbtrading/round_trips.py report data/exp5/tapes --lot 1 > data/exp5/blind_lot1.json

``report`` prints its result. By default it takes each maker print as an entry of up to
100 contracts, as section 6 did, while the maker here quotes one contract: the first
report is the one to set beside the note, the second the one to set beside the maker's
one-contract fills.

The cases and conditions were written down before any recording was run through the
maker. ``skew`` is the package's maker as it is: quotes around a smoothed microprice
with inventory skew, whose ask after a buy is its exit. The ``floor`` cases add the
exit floor of ADR-035 at one cent, the blind exit's threshold, never released or
released two or five cents underwater; its price is rounded down to the cent, so for a
join entry at a sub-penny price, which the recorded books show only below 10 and above
90 cents, the exit stands 1 to 1.9 cents away. ``join`` quotes the best bid and ask,
which in a one-cent book is a quote on both sides one threshold apart, the way rule 2
of section 6 runs the reported mechanism; its floor cases hold the exit when the touch
moves away.
The 15-minute crypto series have fee type ``quadratic``, which charges makers nothing,
so the maker fee is zero (read from the series on 2026-12-11; ``tapes`` records it again).

``BASE_SIMULATION`` gives every condition a gross cap and a bankroll that cannot bind.
It was changed after the cases and conditions were fixed: a reviewer's run on the
recordings showed that the default cap of 10 gross contracts (both legs of a closed trip
count) stopped the join cases within minutes, so the comparison would have measured when
each case hit the cap, not the exit rule. That run, and an earlier check run under the
old limits, reported counts and results for some of the first markets; ADR-035 lists
them. Each row counts the quotes a gross or cash limit refused and ``data_quality`` sums
them, so a limit that binds would show.

``summary.json`` gives per case, condition and series the settlement result per contract
traded and per entry contract (a closed trip fills an entry and an exit; section 6
counts entries), the trips' cents per closed contract and completion. Each has a twin
ending ``_10_to_90c`` for the entries in round_trips' middle band, 10 to 90 cents: as
there, an entry's band is set by the YES price of its own fill (a NO bought at q is a
YES sale at 1 - q), and a trip belongs to the band of its entry. ``paired`` gives, for
each case with the floor against the case without it, the difference in settlement
result per market, summed per window over the markets both settled, and its twin: the
same difference for what the entries between 10 and 90 cents settled for. The
``displayed_ahead`` figures are the contracts the book displayed at or better than an
order's price when it was placed, not the modelled queue (that size times the queue
multiplier, rounded up, level by level under the price-level model), which ``fills.csv``
gives as ``modelled_ahead``; ``seconds_resting`` runs from the order's activation
(placement plus latency) to the fill. ``exit_rounds`` count planning rounds in which the
exit leg had each basis, not orders, and ``exit_rounds_capped`` the rounds in which its
quantity was cut. A trip closed by an order the floor never priced, every trip of a case
without the floor, is ``unchecked``. ``data_quality`` lists the captures left out
(missing, unreadable, duplicate or short) and counts the journal's windows without a
market.

Each capture is one market's window. Markets that close together move together, so
intervals resample clock windows, as ``round_trips.py`` does, on the same draws for
every figure that covers the same number of windows. Results are simulated fills and
settlements, not executions, and say nothing about profitability elsewhere.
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
from kalshiquant.models import ModelError
from round_trips import (LEAST_WINDOWS, MIDDLE, PRICE_UNITS, _TRADE_FIELDS, _WINDOW_FIELDS, _group, _read_back,
                         _require, _saved_print, _units, _writable)
from taker_flow import PublicReader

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
# Limits that cannot bind, so that the cases differ in how they quote and exit only. Changed
# after the cases and conditions were fixed: a reviewer's run on the recordings showed that the
# default cap of 10 gross contracts (both legs of a closed trip count) stopped the join cases
# within minutes, so the comparison would have measured when each case hit the cap, not the
# exit rule. That run, and an earlier check run under the old limits, reported counts and
# results for some of the first markets; ADR-035 lists them.
BASE_SIMULATION = {"max_gross_contracts": "10000", "bankroll": "10000"}
PAIRS = (("floor", "skew"), ("floor_release_5c", "skew"), ("floor_release_2c", "skew"),
         ("join_floor", "join"), ("join_floor_release_5c", "join"))
# A capture spanning less leaves the maker little time before its one-minute close buffer.
# Added after a first compare run on the three one-minute captures of the 22:00 UTC window,
# which gave no fill in any case; the cases and conditions were fixed before any run.
MIN_SPAN_SECONDS = 300.0
BAND = "_10_to_90c"         # suffix of the figures for entries in round_trips' middle band
FIGURES = ("cents_per_contract", "cents_per_entry_contract", "trip_cents_per_closed_contract", "completion")


class CompareError(ValueError):
    pass


def quote_policy(case: str) -> QuotePolicy:
    fields = {**BASE_QUOTES, **CASES[case][1]}
    return replace(QuotePolicy(), **{name: Decimal(value) for name, value in fields.items()})


def simulation_policy(condition: str) -> SimulationPolicy:
    fields = {**BASE_SIMULATION, **CONDITIONS[condition]}
    return replace(SimulationPolicy(), **{name: value if name == "queue_model" else Decimal(value)
                                         for name, value in fields.items()})


def finished_captures(directory: Path) -> tuple[list[dict], list[dict], int]:
    """The journal's captures, with their market's close and span, and what could not be read.

    The journal stores each path as typed on the recorder's command line, so a file is looked
    for by its name in the recording's own ``production`` folder. Returns the captures that
    read back whole, those that are missing or fail to read (with the error), and the number
    of journal lines marked skipped: windows with no market to record, including those that
    went by before a lookup.
    """
    directory = Path(directory)
    journal = directory / "windows.jsonl"
    if not journal.exists():
        raise CompareError("no windows.jsonl: record windows first")
    rows, failed, skipped = [], [], 0
    for line in journal.read_text(encoding="utf-8").splitlines():
        window = json.loads(line)
        skipped += bool(window.get("skipped"))
        for capture in window["captures"]:
            path = directory / "production" / Path(capture["path"]).name
            try:
                frames, span = _frames(path)
            except (CaptureError, OSError) as exc:
                failed.append({"ticker": capture["ticker"], "path": str(path),
                               "reason": "missing" if isinstance(exc, FileNotFoundError) else "unreadable", "error": str(exc)})
                continue
            rows.append({"ticker": capture["ticker"], "series": capture["ticker"].split("-")[0], "path": str(path),
                         "close_time": window["close_time"], "complete": capture["complete"],
                         "planned_stop": bool(window.get("planned_stop")),
                         "user_interrupt": bool(window.get("user_interrupt")),
                         "frames": frames, "span_seconds": span})
    return rows, failed, skipped


def _frames(path: Path) -> tuple[int, float]:
    """A capture's market frames and the seconds from the first to the last; raises unless it reads back whole."""
    frames, first, last = 0, None, None
    for event in read_capture(path):
        if event["type"] == "market_frame":
            frames += 1
            first, last = first or event["recorded_at"], event["recorded_at"]
    return frames, (datetime.fromisoformat(last) - datetime.fromisoformat(first)).total_seconds() if frames else 0.0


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
    try:
        report = backtest_maker(Path(capture["path"]), quote_policy(case), simulation_policy(condition),
                                strategy=CASES[case][0])
    except (CaptureError, ModelError) as exc:
        # The backtester's messages name no market: say which run failed.
        raise CompareError(f"{capture['ticker']} ({Path(capture['path']).name}), {case} under {condition}: {exc}") from exc
    trips = report["round_trips"]
    settled = _settlement(report, result)
    # (in the middle band, contracts, dollars) of each closed trip and, once the result is known, each open buy.
    closed = [(_middle(trip["entry_side"], trip["entry_price"]), float(Decimal(trip["quantity"])),
               float(Decimal(trip["profit_per_contract"]) * Decimal(trip["quantity"]))) for trip in trips["closed"]]
    held = [(_middle(entry["side"], entry["price"]), float(Decimal(entry["quantity"])),
             _open_value(report, entry, result) if settled is not None else None) for entry in trips["open_entries"]]
    trip_total = fsum(value for _, _, value in closed)
    open_total = fsum(value for _, _, value in held) if settled is not None else None
    # The pairing is bookkeeping: closed trips and open buys must add up to the settlement.
    if settled is not None and abs(trip_total + open_total - float(settled)) > 1e-6:
        raise CompareError(f"trips and open buys do not add up to the settlement for {capture['ticker']}")
    fills, decisions = report["fills"], report["decisions"]
    return {"ticker": capture["ticker"], "series": capture["series"], "close_time": capture["close_time"],
            "case": case, "condition": condition, "result": result, "complete": capture["complete"],
            "frames": report["frames"], "failed_frames": report["failed_frames"], "gaps_skipped": report["gaps_skipped"],
            "public_trades": report["public_trades"], "data_gap_trades": report["trade_filters"]["data_gap"],
            # Quote legs a simulation limit refused; BASE_SIMULATION is meant to keep both at zero.
            "gross_limit_refusals": decisions.get("gross_limit", 0), "cash_limit_refusals": decisions.get("cash_limit", 0),
            "fills": report["fill_count"], "contracts": float(Decimal(report["contracts_filled"])),
            "settlement_pnl": float(settled) if settled is not None else None,
            "midpoint_pnl": float(Decimal(report["simulated_midpoint_pnl"])) if report["simulated_midpoint_pnl"] is not None else None,
            "closed_contracts": float(Decimal(trips["contracts"])), "open_contracts": float(Decimal(trips["contracts_open"])),
            "trip_total": trip_total, "open_total": open_total,
            "closed_contracts" + BAND: fsum(quantity for middle, quantity, _ in closed if middle),
            "open_contracts" + BAND: fsum(quantity for middle, quantity, _ in held if middle),
            "trip_total" + BAND: fsum(value for middle, _, value in closed if middle),
            "open_total" + BAND: fsum(value for middle, _, value in held if middle) if settled is not None else None,
            "exit_rounds": report["exit_floor"]["exit_rounds_by_basis"],
            "exit_rounds_capped": report["exit_floor"]["exit_rounds_capped"],
            "by_basis": {basis: {"contracts": float(Decimal(row["contracts"])),
                                 "total": fsum(float(Decimal(t["profit_per_contract"]) * Decimal(t["quantity"]))
                                               for t in trips["closed"] if t["exit_basis"] == basis)}
                         for basis, row in trips["by_basis"].items()},
            "queue": [{"displayed_ahead": float(Decimal(f["displayed_ahead_at_placement"])),
                       "modelled_ahead": float(Decimal(f["queue_ahead_at_placement"])),
                       "closing": Decimal(f["closed_quantity"]) > 0, "price": float(Decimal(f["price"])),
                       "seconds_resting": f["seconds_resting"], "quantity": float(Decimal(f["quantity"]))} for f in fills]}


def _middle(side: str, price: str) -> bool:
    """Whether an entry lies in round_trips' middle band, which round_trips sets by the YES price of the maker's fill."""
    yes_price = Decimal(price) if side == "yes" else 1 - Decimal(price)
    return _group(int(yes_price * PRICE_UNITS), 0.0)[0] == MIDDLE       # the seconds left do not matter here


def _open_value(report: dict, entry: dict, result: str) -> float:
    """What an open buy settles for: its payout less its price and the fee of its still-open part."""
    payout = 1 if entry["side"] == result else 0
    return float((payout - Decimal(entry["price"])) * Decimal(entry["quantity"]) - _entry_fee(report, entry))


def _entry_fee(report: dict, entry: dict) -> Decimal:
    """The fee of the part of the fill that is still open."""
    for fill in report["fills"]:
        if fill["trade_id"] == entry["trade_id"]:
            return Decimal(fill["fee"]) / Decimal(fill["quantity"]) * Decimal(entry["quantity"])
    raise CompareError("an open buy has no fill")


class _Resampler:
    """Ratios of sums with 95% percentile intervals that resample whole clock windows.

    As in round_trips' ``_Resampler``, figures that cover the same number of windows share
    their draws, seeded by the seed and that number, so rows that cover the same windows
    are compared on the same resamples. There is no interval below ``LEAST_WINDOWS``
    windows, without resamples, or when no draw has a nonzero denominator.
    """

    def __init__(self, resamples: int, seed: int):
        self.resamples, self.seed, self.draws = resamples, seed, {}

    def interval(self, per_window: list[tuple[float, float]]) -> dict:
        numerator, denominator = fsum(n for n, _ in per_window), fsum(d for _, d in per_window)
        count = len(per_window)
        result = {"value": numerator / denominator if denominator else None, "low": None, "high": None, "windows": count}
        if count < LEAST_WINDOWS or not denominator:
            return result
        if count not in self.draws:         # none without resamples, and then no interval
            rng = random.Random(self.seed * 1_000_003 + count)
            self.draws[count] = [rng.choices(range(count), k=count) for _ in range(self.resamples)]
        values = []
        for draw in self.draws[count]:
            total = fsum(per_window[index][1] for index in draw)
            if total:
                values.append(fsum(per_window[index][0] for index in draw) / total)
        if values:
            values.sort()
            result["low"], result["high"] = values[round(0.025 * (len(values) - 1))], values[round(0.975 * (len(values) - 1))]
        return result


def _quantiles(values: list[float]) -> dict:
    if not values:
        return {"fills": 0}
    ordered = sorted(values)
    pick = lambda share: ordered[min(len(ordered) - 1, int(share * len(ordered)))]  # noqa: E731
    return {"fills": len(ordered), "at_front": sum(value == 0 for value in ordered) / len(ordered),
            "median": median(ordered), "p75": pick(0.75), "p90": pick(0.90), "max": ordered[-1]}


def _window_sums(row: dict) -> tuple:
    """A settled row's sums for its clock window, at all prices and then in the middle band.

    Each part is (settlement, contracts traded, trip total, closed contracts, open contracts).
    A trip trades its entry and its exit, so a band trades twice its closed contracts plus
    its open ones, as ``contracts`` does at all prices.
    """
    closed, held = row["closed_contracts" + BAND], row["open_contracts" + BAND]
    return (row["settlement_pnl"], row["contracts"], row["trip_total"], row["closed_contracts"], row["open_contracts"],
            row["trip_total" + BAND] + row["open_total" + BAND], 2 * closed + held, row["trip_total" + BAND], closed, held)


def _figures(cells: list, sampler: _Resampler) -> dict:
    """The compared figures from per-window (settlement, contracts traded, trip total, closed, open) sums."""
    return {"cents_per_contract": _scaled(sampler.interval([(c[0], c[1]) for c in cells])),
            # A trip fills an entry and an exit; the replay of section 6 counts entries.
            "cents_per_entry_contract": _scaled(sampler.interval([(c[0], c[3] + c[4]) for c in cells])),
            "trip_cents_per_closed_contract": _scaled(sampler.interval([(c[2], c[3]) for c in cells])),
            "completion": sampler.interval([(c[3], c[3] + c[4]) for c in cells])}


def summarise(rows: list[dict], resamples: int = 2000, seed: int = 0) -> dict:
    """Totals per case and condition, per series, paired differences and queue places."""
    sampler = _Resampler(resamples, seed)
    groups = defaultdict(list)
    for row in rows:
        for series in ("all", row["series"]):
            groups[(row["case"], row["condition"], series)].append(row)
    table = []
    for (case, condition, series), members in sorted(groups.items()):
        settled = [row for row in members if row["settlement_pnl"] is not None]
        windows = defaultdict(lambda: [0.0] * 10)
        for row in settled:
            for index, value in enumerate(_window_sums(row)):
                windows[row["close_time"]][index] += value
        cells = [windows[close] for close in sorted(windows)]
        whole, middle = _figures([c[:5] for c in cells], sampler), _figures([c[5:] for c in cells], sampler)
        line = {"case": case, "condition": condition, "series": series, "markets": len(members),
                "settled_markets": len(settled), "fills": sum(row["fills"] for row in members),
                "contracts": fsum(row["contracts"] for row in members),
                "entry_contracts": fsum(row["closed_contracts"] + row["open_contracts"] for row in members),
                "entry_contracts" + BAND: fsum(row["closed_contracts" + BAND] + row["open_contracts" + BAND] for row in members),
                "settlement_pnl_dollars": fsum(row["settlement_pnl"] for row in settled)}
        for name in FIGURES:
            line[name], line[name + BAND] = whole[name], middle[name]
        line.update({"open_contracts_at_end": fsum(row["open_contracts"] for row in members),
                     # Planning rounds in which the exit leg had each basis, not orders.
                     "exit_rounds": {basis: sum(row["exit_rounds"][basis] for row in members)
                                     for basis in ("quote", "floor", "released", "held")},
                     "exit_rounds_capped": sum(row["exit_rounds_capped"] for row in members),
                     "trips_by_basis": {basis: {"contracts": fsum(row["by_basis"][basis]["contracts"] for row in members),
                                                "dollars": fsum(row["by_basis"][basis]["total"] for row in members)}
                                        for basis in ("quote", "floor", "released", "unchecked")},
                     # Contracts the book displayed ahead of each fill's order when it was placed, not the modelled queue.
                     "displayed_ahead_opening": _quantiles([f["displayed_ahead"] for row in members for f in row["queue"]
                                                            if not f["closing"]]),
                     "displayed_ahead_closing": _quantiles([f["displayed_ahead"] for row in members for f in row["queue"]
                                                            if f["closing"]])})
        table.append(line)
    paired = []
    index = {(row["case"], row["condition"], row["ticker"]): row for row in rows}
    for treated, control in PAIRS:
        for condition in CONDITIONS:
            for series in ("all", *sorted({row["series"] for row in rows})):
                windows = defaultdict(lambda: [0.0, 0.0, 0.0])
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
                    windows[row["close_time"]][2] += _band_settlement(row) - _band_settlement(base)
                cells = [windows[close] for close in sorted(windows)]
                paired.append({"treated": treated, "control": control, "condition": condition, "series": series,
                               "markets": int(fsum(c[1] for c in cells)),
                               "dollars_per_market": sampler.interval([(c[0], c[1]) for c in cells]),
                               # What the entries between 10 and 90 cents settled for, per market of the pair.
                               "dollars_per_market" + BAND: sampler.interval([(c[2], c[1]) for c in cells])})
    return {"rows": table, "paired": paired}


def _band_settlement(row: dict) -> float:
    """What a settled row's entries in the middle band settled for: their closed trips and open buys."""
    return row["trip_total" + BAND] + row["open_total" + BAND]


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


def _data_quality(captures: list[dict], rows: list[dict], excluded: list[dict], skipped_windows: int) -> dict:
    once = [row for row in rows if row["case"] == "skew" and row["condition"] == "strict"]     # one row per capture
    spans = [capture["span_seconds"] for capture in captures]
    return {"failed_frames": sum(row["failed_frames"] for row in once),
            "gaps_skipped": sum(row["gaps_skipped"] for row in once),
            "public_trades": sum(row["public_trades"] for row in once),
            "data_gap_trades": sum(row["data_gap_trades"] for row in once),
            # Over every run, since a limit could bind in any case.
            "gross_limit_refusals": sum(row["gross_limit_refusals"] for row in rows),
            "cash_limit_refusals": sum(row["cash_limit_refusals"] for row in rows),
            "complete_captures": sum(c["complete"] for c in captures),
            "planned_stop_captures": sum(c["planned_stop"] for c in captures),
            "planned_stop_windows": len({c["close_time"] for c in captures if c["planned_stop"]}),
            "user_interrupt_captures": sum(c["user_interrupt"] for c in captures),
            "skipped_windows": skipped_windows,         # journal windows without a market, those that went by included
            "span_seconds": {"min": min(spans), "median": median(spans), "max": max(spans)},
            "excluded": excluded}


def compare(directory: Path, output: Path, *, workers: int = 4, resamples: int = 2000,
            min_span: float = MIN_SPAN_SECONDS) -> dict:
    """Every case and condition on the kept captures, written to ``output``.

    The folder must not exist, and it is created only once every run and the summary have
    been computed, so a run that fails leaves nothing that would block the next one.
    """
    output = Path(output)
    if output.exists():
        raise FileExistsError(f"{output} already exists")
    found, failed, skipped_windows = finished_captures(directory)
    captures, excluded = screen(found, min_span)
    excluded = failed + excluded
    if not captures:
        raise CompareError(f"no finished capture to compare ({len(excluded)} excluded)")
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
               "conditions": {name: {**BASE_SIMULATION, **fields} for name, fields in CONDITIONS.items()},
               "seconds": round(time.monotonic() - started, 1),
               "data_quality": _data_quality(captures, rows, excluded, skipped_windows),
               "book_depth_10_to_90c": book_depth(captures),
               **summarise(rows, resamples=resamples)}
    output.mkdir(parents=True)
    (output / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    with open(output / "rows.csv", "w", newline="", encoding="utf-8") as handle:
        fields = [name for name in rows[0] if name not in {"queue", "exit_rounds", "by_basis"}]
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    with open(output / "fills.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("ticker", "case", "condition", "price", "quantity", "closing", "displayed_ahead", "modelled_ahead",
                         "seconds_resting"))
        for row in rows:
            for fill in row["queue"]:
                writer.writerow((row["ticker"], row["case"], row["condition"], fill["price"], fill["quantity"],
                                 int(fill["closing"]), fill["displayed_ahead"], fill["modelled_ahead"], fill["seconds_resting"]))
    return {"output": str(output), "captures": summary["captures"], "settled": summary["settled"],
            "excluded": len(excluded), "runs": len(rows), "seconds": summary["seconds"]}


# ---------------------------------------------------------------- tapes for the blind exit

def save_tapes(reader, directory: Path, recording: Path) -> dict:
    """Every print of each settled market that ``compare`` keeps, in the files ``round_trips.py report`` reads.

    As in ``round_trips.fetch_tapes`` the files are written under temporary names and renamed
    once every market has been tried, so an interrupted run leaves nothing that ``report``
    would take for a complete download, and a run that saves no market is an error.
    ``fetch_meta.json`` lists the kept markets that were not saved and the failed captures
    of markets none of whose captures could be read (``skipped``), and the captures left out
    (``excluded``): those the screen left out and missing or unreadable captures of markets
    with a readable one.
    """
    directory = Path(directory)
    names = ("trades.csv", "windows.csv")
    if any((directory / name).exists() for name in names):
        raise FileExistsError(f"{directory} already holds a saved tape")
    found, failed, _ = finished_captures(recording)
    kept, excluded = screen(found)
    tickers = sorted(capture["ticker"] for capture in kept)
    readable = {capture["ticker"] for capture in found}
    # A market without a readable capture is skipped; a missing or unreadable capture of a market with a readable
    # one is left out like a duplicate, whether the screen kept that market or not.
    skipped = [capture for capture in failed if capture["ticker"] not in readable]
    excluded = [capture for capture in failed if capture["ticker"] in readable] + excluded
    directory.mkdir(parents=True, exist_ok=True)
    parts = [directory / f"{name}.part" for name in names]
    saved, fees = 0, {}
    with open(parts[0], "w", newline="", encoding="utf-8") as trades_file, \
            open(parts[1], "w", newline="", encoding="utf-8") as windows_file:
        trades, listing = csv.writer(trades_file), csv.writer(windows_file)
        trades.writerow(_TRADE_FIELDS)
        listing.writerow(_WINDOW_FIELDS)
        for ticker in tickers:
            series = ticker.split("-")[0]
            if series not in fees:
                fees[series] = _series_fee(reader, series)
            try:
                tape = _market_tape(reader, ticker)
            except (CompareError, KeyError, TypeError, AttributeError, ValueError) as exc:
                skipped.append({"ticker": ticker, "reason": str(exc) or type(exc).__name__})
                continue
            if tape is None:
                skipped.append({"ticker": ticker, "reason": "not settled"})
                continue
            trades.writerows(tape[0])
            listing.writerow(tape[1])
            saved += 1
    if not saved:
        for part in parts:
            part.unlink()
        first = f", the first because: {skipped[0]['reason']}" if skipped else ""
        raise CompareError(f"no market could be saved ({len(skipped)} skipped, {len(excluded)} excluded{first})")
    for part in parts:
        part.replace(part.with_suffix(""))
    meta = {"markets_saved": saved, "skipped": skipped, "excluded": excluded, "fees": fees, "recording": str(recording)}
    (directory / "fetch_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def _series_fee(reader, series: str) -> dict:
    """The series' fee type and multiplier, for the record only: a failed read is noted and costs no market."""
    try:
        record = reader.get(f"/series/{series}").get("series") or {}
        return {"fee_type": record.get("fee_type"), "fee_multiplier": record.get("fee_multiplier")}
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        return {"error": str(exc) or type(exc).__name__}


def _market_tape(reader, ticker: str) -> tuple[list, tuple] | None:
    """A settled market's prints, oldest first, and its row of ``windows.csv``; None while it has not settled."""
    market = reader.get(f"/markets/{ticker}")["market"]
    value = market.get("settlement_value_dollars")
    if value in (None, "") or market.get("result") not in {"yes", "no"}:
        return None
    # The checks round_trips fetch makes: a time without a zone would be read in the machine's zone.
    closing = datetime.fromisoformat(market["close_time"].replace("Z", "+00:00"))
    _require(closing.tzinfo is not None, "the market's close time names no zone")
    _require(0 <= _units(_read_back(value), PRICE_UNITS, "settlement") <= PRICE_UNITS, "the market lacks a usable settlement")
    close = int(closing.timestamp())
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
    entry = _writable((ticker, ticker.split("-")[0], close, market.get("open_time", ""), market["close_time"],
                       market["result"], value, len(rows), pages))
    return rows[::-1], entry        # the venue lists newest first; save oldest first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the exit floor with the maker's own exit on recorded books.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("compare", help="run the offline maker on one finished capture per market (the one with the "
                                              f"most frames) spanning at least {MIN_SPAN_SECONDS:g} seconds")
    run.add_argument("recording", type=Path)
    run.add_argument("output", type=Path)
    run.add_argument("--workers", type=int, default=4)
    run.add_argument("--resamples", type=int, default=2000)
    tape = commands.add_parser("tapes", help="save the complete tape of every settled market that compare keeps, "
                                             "for round_trips.py report")
    tape.add_argument("recording", type=Path)
    tape.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    if args.command == "compare" and args.resamples < 0:
        parser.error("--resamples must not be negative")
    try:
        if args.command == "compare":
            print(json.dumps(compare(args.recording, args.output, workers=args.workers, resamples=args.resamples)))
        else:
            # The venue's rate budget is often spent between requests; wait out its reset many times, as round_trips fetch does.
            print(json.dumps(save_tapes(PublicReader(tries=60), args.output, args.recording)))
    except (CompareError, CaptureError, ModelError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
