"""Disjoint later-period checks without automatic parameter selection."""

from decimal import Decimal
from statistics import median

from kalshiquant.models import ModelError


def frame_partitions(frame_count: int, evaluation_fraction: Decimal, windows: int = 1) -> list[tuple[str, int, int]]:
    if (type(frame_count) is not int or frame_count < 0 or not isinstance(evaluation_fraction, Decimal)
            or not evaluation_fraction.is_finite() or not 0 < evaluation_fraction < 1):
        raise ModelError("Frame counts and evaluation fraction must be valid")
    if type(windows) is not int or not 1 <= windows <= 10:
        raise ModelError("Evaluation windows must be between one and ten")
    split = int(Decimal(frame_count) * (1 - evaluation_fraction))
    if not 1 <= split < frame_count or frame_count - split < windows:
        return []
    result = [("development", 0, split)]
    available = frame_count - split
    for index in range(windows):
        first = split + available * index // windows
        last = split + available * (index + 1) // windows
        name = "evaluation" if windows == 1 else f"evaluation_{index + 1:02d}"
        result.append((name, first, last))
    return result


def summarize_windows(rows: list[dict]) -> list[dict]:
    """Describe each dataset/profile/stress separately; never pool bankrolls."""
    groups = {}
    for row in rows:
        if row["partition"].startswith("evaluation"):
            key = (row["dataset"], row["ticker"], row["profile"], row["stress"])
            groups.setdefault(key, []).append(row)
    result = []
    for (dataset, ticker, profile, stress), windows in groups.items():
        traded = [row for row in windows if row["fill_count"] > 0]
        pnl = [Decimal(row["simulated_midpoint_pnl"]) for row in traded if row["simulated_midpoint_pnl"] is not None]
        result.append({"dataset": dataset, "ticker": ticker, "profile": profile, "stress": stress,
                       "evaluation_windows": len(windows), "windows_with_fills": len(traded),
                       "windows_with_missing_value": sum(row["simulated_midpoint_pnl"] is None for row in traded),
                       "winning_windows": sum(value > 0 for value in pnl),
                       "losing_windows": sum(value < 0 for value in pnl),
                       "flat_traded_windows": sum(value == 0 for value in pnl),
                       "minimum_traded_window_pnl": str(min(pnl)) if pnl else None,
                       "median_traded_window_pnl": str(median(pnl)) if pnl else None,
                       "maximum_traded_window_pnl": str(max(pnl)) if pnl else None,
                       "windows_meeting_screens": sum(row["evidence"] == "simulation_thresholds_met" for row in windows),
                       "interpretation": "Separate flat-start simulations; window counts are not independent markets or statistical confidence."})
    return result
