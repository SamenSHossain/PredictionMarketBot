"""Recompute LB Trading's published per-venue figures from the files behind their Stats tab.

Every venue page on lbtrading.com loads ``<venue>_stats.json`` (lifetime totals) and
``<venue>_stats.csv`` (one row per day). The functions here read local copies of those
files; ``python studies/lbtrading/stats_gauge.py DIR --fetch`` downloads them first with
keyless GETs. The figures are the firm's own, unaudited, and say nothing about how the
profit was made.

Definitions checked against the published numbers on 2026-12-10:

* profit = revenue - fees + interest + rebate (+ bonus_rebate) + incentive;
* Sharpe = mean / sample standard deviation of daily NAV-index returns, times sqrt(365);
* return = last NAV index / first non-zero NAV index - 1.
"""

from __future__ import annotations

import argparse
import csv
import json
from math import fsum, isfinite, sqrt
from pathlib import Path
from statistics import median, stdev
import sys
from typing import Callable
from urllib.request import Request, urlopen


VENUES = ("kalshi", "polymarket", "polymarket_us", "prophetx", "novig")
SITE = "https://lbtrading.com/stats"
EXTRA_INCOME = ("interest", "rebate", "bonus_rebate", "incentive")
_REQUIRED = ("date", "revenue_usd", "fees_usd", "profit_usd", "cash_usd", "portfolio_usd", "volume_contracts",
             "volume_usd", "net_asset_value", "trades")
_MAX_BYTES = 5_000_000


class StatsError(ValueError):
    pass


def read_history(path: Path) -> list[dict]:
    """Daily rows in date order. Missing or NaN cells become ``None`` rather than zero."""
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None or any(name not in reader.fieldnames for name in _REQUIRED):
            raise StatsError("history file lacks the expected columns")
        rows = []
        for raw in reader:
            row: dict = {"date": (raw["date"] or "").strip()}
            if len(row["date"]) != 10:
                raise StatsError("history row lacks an ISO date")
            for name, text in raw.items():
                if name != "date":
                    row[name] = _number(text)
            rows.append(row)
    rows.sort(key=lambda row: row["date"])
    if len({row["date"] for row in rows}) != len(rows):
        raise StatsError("history has duplicate dates")
    return rows


def read_summary(path: Path) -> dict[str, float]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        summary = {name: float(value) for name, value in payload.items()}
    except (ValueError, TypeError, AttributeError) as exc:
        raise StatsError("summary file is not a flat object of numbers") from exc
    if any(name not in summary for name in ("revenue", "fees", "profit")) or not all(isfinite(v) for v in summary.values()):
        raise StatsError("summary file lacks finite revenue, fees and profit")
    return summary


def identity_gap(summary: dict[str, float]) -> float:
    """Published profit minus the sum of its published parts. Zero when the identity holds."""
    parts = summary["revenue"] - summary["fees"] + fsum(summary.get(name, 0.0) for name in EXTRA_INCOME)
    return summary["profit"] - parts


def published_income(summary: dict[str, float]) -> dict:
    """Use lifetime totals throughout. Daily residual income has no component split."""
    contracts = summary.get("volume_contracts")
    trading = summary["revenue"] - summary["fees"]
    rebate = summary.get("rebate")
    after = None if rebate is None else trading + rebate
    amounts = {
        "trading_after_fees": trading,
        **{name: summary.get(name) for name in EXTRA_INCOME},
        "after_rebate_only": after,
        "after_rebate_and_bonus": None if after is None or "bonus_rebate" not in summary
        else after + summary["bonus_rebate"],
        "profit": summary["profit"],
    }
    return {
        "volume_contracts": contracts,
        "usd": amounts,
        "cents_per_contract": {
            name: 100 * value / contracts if contracts and contracts > 0 and value is not None else None
            for name, value in amounts.items()
        },
    }


def gauge(history: list[dict]) -> dict:
    """Totals, unit economics, daily risk and NAV-index figures for one venue."""
    active = [row for row in history if (row["volume_contracts"] or 0) > 0 and row["profit_usd"] is not None]
    if not active:
        raise StatsError("history has no active days")
    total = {name: fsum(row[name] or 0.0 for row in history)
             for name in ("revenue_usd", "fees_usd", "profit_usd", "volume_contracts", "volume_usd", "trades")}
    contracts = total["volume_contracts"]   # unit economics use every row: payments can land on days without volume
    profits = [row["profit_usd"] for row in active]
    revenues = [row["revenue_usd"] for row in active if row["revenue_usd"] is not None]

    running = peak = drawdown = 0.0
    trough = active[0]["date"]
    for row in active:
        running += row["profit_usd"]
        peak = max(peak, running)
        if running - peak < drawdown:
            drawdown, trough = running - peak, row["date"]

    nav = [(row["date"], row["net_asset_value"]) for row in history if row["net_asset_value"]]
    returns = [after / before - 1.0 for (_, before), (_, after) in zip(nav, nav[1:])]
    nav_peak, nav_drawdown = 0.0, 0.0
    for _, value in nav:
        nav_peak = max(nav_peak, value)
        nav_drawdown = min(nav_drawdown, value / nav_peak - 1.0)

    capital = [(row["portfolio_usd"], row["cash_usd"]) for row in history if (row["portfolio_usd"] or 0) > 0]
    in_positions = [1.0 - cash / portfolio for portfolio, cash in capital if cash is not None]
    best = max(active, key=lambda row: row["profit_usd"])
    worst = min(active, key=lambda row: row["profit_usd"])
    return {
        "days_listed": len(history),
        "active_days": len(active),
        "first_active": active[0]["date"],
        "last_active": active[-1]["date"],
        "revenue": total["revenue_usd"],
        "fees": total["fees_usd"],
        "profit": total["profit_usd"],
        "other_income": total["profit_usd"] - total["revenue_usd"] + total["fees_usd"],
        "contracts": total["volume_contracts"],
        "notional": total["volume_usd"],
        "trades": total["trades"],
        "revenue_cents_per_contract": 100 * total["revenue_usd"] / contracts,
        "fees_cents_per_contract": 100 * total["fees_usd"] / contracts,
        "other_cents_per_contract": 100 * (total["profit_usd"] - total["revenue_usd"] + total["fees_usd"]) / contracts,
        "profit_cents_per_contract": 100 * total["profit_usd"] / contracts,
        "profit_bps_of_notional": 1e4 * total["profit_usd"] / total["volume_usd"] if total["volume_usd"] else None,
        "average_price": total["volume_usd"] / total["volume_contracts"] if total["volume_contracts"] else None,
        "contracts_per_trade": total["volume_contracts"] / total["trades"] if total["trades"] else None,
        "daily_profit_mean": fsum(profits) / len(profits),
        "daily_profit_sd": stdev(profits) if len(profits) > 1 else None,
        "winning_day_share": sum(profit > 0 for profit in profits) / len(profits),
        "revenue_winning_day_share": sum(value > 0 for value in revenues) / len(revenues) if revenues else None,
        "best_day": (best["date"], best["profit_usd"]),
        "worst_day": (worst["date"], worst["profit_usd"]),
        "max_dollar_drawdown": (trough, drawdown),
        "nav_first": nav[0] if nav else None,
        "nav_last": nav[-1] if nav else None,
        "nav_return": nav[-1][1] / nav[0][1] - 1.0 if nav else None,
        "nav_max_drawdown": nav_drawdown if nav else None,
        "sharpe": _sharpe(returns),
        "capital_first": capital[0][0] if capital else None,
        "capital_last": capital[-1][0] if capital else None,
        "capital_max": max(portfolio for portfolio, _ in capital) if capital else None,
        "implied_net_withdrawals": capital[0][0] + total["profit_usd"] - capital[-1][0] if capital else None,
        "median_share_in_positions": median(in_positions) if in_positions else None,
    }


def monthly(history: list[dict]) -> list[dict]:
    """Per-month sums and cents per contract, for seeing how the unit economics moved."""
    months: dict[str, dict[str, list[float]]] = {}
    for row in history:
        if (row["volume_contracts"] or 0) <= 0 or row["profit_usd"] is None:
            continue
        bucket = months.setdefault(row["date"][:7], {name: [] for name in ("revenue_usd", "fees_usd", "profit_usd", "volume_contracts")})
        for name, values in bucket.items():
            values.append(row[name] or 0.0)
    result = []
    for month in sorted(months):
        sums = {name: fsum(values) for name, values in months[month].items()}
        contracts = sums["volume_contracts"]
        other = sums["profit_usd"] - sums["revenue_usd"] + sums["fees_usd"]
        result.append({"month": month, "days": len(months[month]["profit_usd"]), "contracts": contracts,
                       "revenue": sums["revenue_usd"], "fees": sums["fees_usd"], "other_income": other, "profit": sums["profit_usd"],
                       "revenue_cents": 100 * sums["revenue_usd"] / contracts, "fees_cents": 100 * sums["fees_usd"] / contracts,
                       "other_cents": 100 * other / contracts, "profit_cents": 100 * sums["profit_usd"] / contracts})
    return result


def combined(histories: dict[str, list[dict]]) -> dict:
    """Daily profit summed across venues, on days when at least one venue was active."""
    daily: dict[str, float] = {}
    for history in histories.values():
        for row in history:
            if (row["volume_contracts"] or 0) > 0 and row["profit_usd"] is not None:
                daily[row["date"]] = daily.get(row["date"], 0.0) + row["profit_usd"]
    if not daily:
        raise StatsError("no active days in any venue")
    profits = [daily[day] for day in sorted(daily)]
    running = peak = drawdown = 0.0
    for profit in profits:
        running += profit
        peak = max(peak, running)
        drawdown = min(drawdown, running - peak)
    return {"days": len(profits), "profit": fsum(profits), "daily_profit_mean": fsum(profits) / len(profits),
            "daily_profit_sd": stdev(profits) if len(profits) > 1 else None,
            "winning_day_share": sum(profit > 0 for profit in profits) / len(profits), "max_dollar_drawdown": drawdown}


def fetch(directory: Path, venues: tuple[str, ...] = VENUES, opener: Callable = urlopen) -> list[Path]:
    """Download the public summary and history files unchanged. No credentials are sent."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for venue in venues:
        if venue not in VENUES:
            raise StatsError("unknown venue")
        for suffix in ("json", "csv"):
            name = f"{venue}_stats.{suffix}"
            request = Request(f"{SITE}/{name}", headers={"Accept": "*/*", "User-Agent": "stats-reader/1"})
            with opener(request, timeout=30) as response:
                body = response.read(_MAX_BYTES + 1)
            if len(body) > _MAX_BYTES:
                raise StatsError("stats file is larger than expected")
            (directory / name).write_bytes(body)
            written.append(directory / name)
    return written


def _sharpe(returns: list[float]) -> float | None:
    if len(returns) < 2:
        return None
    spread = stdev(returns)
    return fsum(returns) / len(returns) / spread * sqrt(365) if spread > 0 else None


def _number(text: str | None) -> float | None:
    text = (text or "").strip()
    if not text or text.lower() == "nan":
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise StatsError("history cell is not a number") from exc
    return value if isfinite(value) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute LB Trading's published metrics from their public stats files.")
    parser.add_argument("directory", type=Path, help="folder holding <venue>_stats.json and <venue>_stats.csv")
    parser.add_argument("--venue", action="append", choices=VENUES, help="limit to this venue (repeatable)")
    parser.add_argument("--fetch", action="store_true", help="download the public files into the folder first")
    parser.add_argument("--monthly", action="store_true", help="also print per-month unit economics")
    args = parser.parse_args(argv)
    venues = tuple(dict.fromkeys(args.venue or VENUES))
    if args.fetch:
        fetch(args.directory, venues)
    histories = {}
    for venue in venues:
        history = read_history(args.directory / f"{venue}_stats.csv")
        summary = read_summary(args.directory / f"{venue}_stats.json")
        histories[venue] = history
        report = gauge(history)
        report["published_sharpe"] = summary.get("sharpe_ratio")
        report["published_profit"] = summary["profit"]
        report["identity_gap"] = identity_gap(summary)
        report["published_income"] = published_income(summary)
        report["published_minus_daily_profit"] = summary["profit"] - report["profit"]
        if args.monthly:
            report["monthly"] = monthly(history)
        print(json.dumps({"venue": venue, **report}, indent=1))
    if len(histories) > 1:
        print(json.dumps({"venue": "combined", **combined(histories)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
