import json
import sys
import tempfile
import unittest
from math import sqrt
from pathlib import Path
from statistics import stdev

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studies" / "lbtrading"))

import stats_gauge as sg  # noqa: E402


HEADER = "date,revenue_usd,fees_usd,profit_usd,cash_usd,portfolio_usd,volume_contracts,volume_usd,exchange_volume_contracts,net_asset_value,trades"
ROWS = [
    "2026-01-01,NaN,NaN,NaN,1000.00,1000.00,NaN,NaN,NaN,100.0000,NaN",
    "2026-01-02,10.0,2.0,9.0,900.00,1009.00,1000,500.0,NaN,100.9000,20",
    "2026-01-03,-30.0,3.0,-31.0,700.00,978.00,2000,1000.0,NaN,97.8000,40",
    "2026-01-04,NaN,NaN,NaN,700.00,978.00,NaN,NaN,NaN,97.8000,NaN",
    "2026-02-01,50.0,5.0,52.0,400.00,530.00,3000,1500.0,NaN,103.0000,60",
]


class StatsFiles(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)

    def write(self, name, text):
        (self.path / name).write_text(text, encoding="utf-8")
        return self.path / name

    def history(self, rows=ROWS, header=HEADER):
        return sg.read_history(self.write("venue_stats.csv", "\n".join([header, *rows]) + "\n"))


class GaugeTests(StatsFiles):
    def test_rebates_are_distinct_from_bonus_incentive_and_interest(self):
        summary = dict(revenue=-9, fees=1, rebate=6, bonus_rebate=2, incentive=3,
                       interest=1, profit=2, volume_contracts=2000)
        result = sg.published_income(summary)
        self.assertEqual(result["usd"]["trading_after_fees"], -10)
        self.assertEqual(result["cents_per_contract"]["after_rebate_only"], -0.2)
        self.assertEqual(result["cents_per_contract"]["after_rebate_and_bonus"], -0.1)
        self.assertEqual(result["cents_per_contract"]["profit"], 0.1)

    def test_missing_component_or_denominator_stays_unknown(self):
        summary = dict(revenue=-9, fees=1, profit=2, volume_contracts=100)
        self.assertIsNone(sg.published_income(summary)["usd"]["after_rebate_only"])
        summary["rebate"] = 12
        self.assertIsNone(sg.published_income(summary)["usd"]["after_rebate_and_bonus"])
        self.assertEqual(sg.published_income(summary)["cents_per_contract"]["after_rebate_only"], 2)
        for volume in (None, 0, -1):
            summary["volume_contracts"] = volume
            self.assertIsNone(sg.published_income(summary)["cents_per_contract"]["profit"])

    def test_missing_cells_stay_missing_and_rows_are_ordered(self):
        history = self.history(rows=list(reversed(ROWS)))
        self.assertEqual([row["date"] for row in history], sorted(row.split(",")[0] for row in ROWS))
        self.assertIsNone(history[0]["profit_usd"])
        self.assertEqual(history[1]["profit_usd"], 9.0)

    def test_totals_and_unit_economics(self):
        report = sg.gauge(self.history())
        self.assertEqual((report["days_listed"], report["active_days"]), (5, 3))
        self.assertEqual((report["first_active"], report["last_active"]), ("2026-01-02", "2026-02-01"))
        self.assertAlmostEqual(report["revenue"], 30.0)
        self.assertAlmostEqual(report["fees"], 10.0)
        self.assertAlmostEqual(report["profit"], 30.0)
        self.assertAlmostEqual(report["other_income"], 10.0)          # profit - revenue + fees
        self.assertAlmostEqual(report["revenue_cents_per_contract"], 0.5)
        self.assertAlmostEqual(report["profit_cents_per_contract"], 0.5)
        self.assertAlmostEqual(report["profit_bps_of_notional"], 100.0)
        self.assertAlmostEqual(report["average_price"], 0.5)
        self.assertAlmostEqual(report["contracts_per_trade"], 50.0)

    def test_payment_days_count_in_unit_economics_but_not_as_active_days(self):
        payment = "2026-02-02,0.0,0.0,6.0,406.00,536.00,0,0.0,NaN,104.1650,0"
        report = sg.gauge(self.history(rows=[*ROWS, payment]))
        self.assertEqual(report["active_days"], 3)
        self.assertAlmostEqual(report["profit"], 36.0)
        self.assertAlmostEqual(report["profit_cents_per_contract"], 0.6)
        self.assertAlmostEqual(report["other_cents_per_contract"], 100 * 16.0 / 6000)
        self.assertAlmostEqual(report["daily_profit_mean"], 10.0)     # daily figures describe trading days only

    def test_daily_risk_figures(self):
        report = sg.gauge(self.history())
        self.assertAlmostEqual(report["daily_profit_mean"], 10.0)
        self.assertAlmostEqual(report["daily_profit_sd"], stdev([9.0, -31.0, 52.0]))
        self.assertAlmostEqual(report["winning_day_share"], 2 / 3)
        self.assertEqual(report["best_day"], ("2026-02-01", 52.0))
        self.assertEqual(report["worst_day"], ("2026-01-03", -31.0))
        self.assertEqual(report["max_dollar_drawdown"], ("2026-01-03", -31.0))

    def test_nav_return_and_sharpe_follow_the_published_definitions(self):
        report = sg.gauge(self.history())
        returns = [100.9 / 100 - 1, 97.8 / 100.9 - 1, 0.0, 103.0 / 97.8 - 1]
        self.assertAlmostEqual(report["nav_return"], 0.03)
        self.assertAlmostEqual(report["sharpe"], sum(returns) / 4 / stdev(returns) * sqrt(365))
        self.assertAlmostEqual(report["nav_max_drawdown"], 97.8 / 100.9 - 1)

    def test_capital_and_withdrawals(self):
        report = sg.gauge(self.history())
        self.assertEqual((report["capital_first"], report["capital_last"], report["capital_max"]), (1000.0, 530.0, 1009.0))
        self.assertAlmostEqual(report["implied_net_withdrawals"], 1000.0 + 30.0 - 530.0)
        self.assertAlmostEqual(report["median_share_in_positions"], 1 - 400 / 530)   # middle of the five daily shares

    def test_monthly_unit_economics(self):
        months = sg.monthly(self.history())
        self.assertEqual([month["month"] for month in months], ["2026-01", "2026-02"])
        self.assertEqual(months[0]["days"], 2)
        self.assertAlmostEqual(months[0]["revenue_cents"], 100 * -20.0 / 3000)
        self.assertAlmostEqual(months[1]["other_cents"], 100 * 7.0 / 3000)

    def test_combined_adds_venues_by_day(self):
        second = [dict(row) for row in self.history()]
        for row in second:
            if row["profit_usd"] is not None:
                row["profit_usd"] = 40.0
        report = sg.combined({"a": self.history(), "b": second})
        self.assertEqual(report["days"], 3)
        self.assertAlmostEqual(report["profit"], 30.0 + 120.0)
        self.assertAlmostEqual(report["winning_day_share"], 1.0)
        self.assertEqual(report["max_dollar_drawdown"], 0.0)

    def test_identity_gap_uses_every_published_income_line(self):
        summary = sg.read_summary(self.write("venue_stats.json", json.dumps(
            {"revenue": "-10.5", "fees": "1.5", "interest": "0.25", "rebate": "20", "bonus_rebate": "3", "incentive": "40",
             "profit": "51.25", "sharpe_ratio": "3.4"})))
        self.assertAlmostEqual(sg.identity_gap(summary), 0.0)
        summary["profit"] += 2.0
        self.assertAlmostEqual(sg.identity_gap(summary), 2.0)

    def test_malformed_files_are_refused(self):
        with self.assertRaises(sg.StatsError):
            self.history(header="date,profit_usd")
        with self.assertRaises(sg.StatsError):
            self.history(rows=[ROWS[1], ROWS[1]])
        with self.assertRaises(sg.StatsError):
            self.history(rows=["2026-01-02,ten,2.0,9.0,900.00,1009.00,1000,500.0,NaN,100.9,20"])
        with self.assertRaises(sg.StatsError):
            sg.gauge(self.history(rows=[ROWS[0]]))
        with self.assertRaises(sg.StatsError):
            sg.read_summary(self.write("bad.json", "[1, 2]"))
        with self.assertRaises(sg.StatsError):
            sg.read_summary(self.write("partial.json", json.dumps({"revenue": "1"})))


class FetchTests(StatsFiles):
    def test_selected_venue_uses_only_its_own_published_denominator(self):
        import contextlib
        import io
        self.write("polymarket_stats.csv", "\n".join([HEADER, *ROWS]))
        self.write("polymarket_stats.json", json.dumps(dict(
            revenue=-9, fees=1, rebate=12, profit=2, volume_contracts=100)))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(sg.main([str(self.path), "--venue", "polymarket"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["published_income"]["cents_per_contract"]["rebate"], 12)
        self.assertEqual(report["published_minus_daily_profit"], -28)

    def test_fetch_saves_public_files_unchanged_without_credentials(self):
        seen = []

        class Response:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, limit):
                return self.body[:limit]

        def opener(request, timeout):
            seen.append((request.full_url, dict(request.header_items())))
            return Response(b"bytes for " + request.full_url.rsplit("/", 1)[1].encode())

        written = sg.fetch(self.path, venues=("kalshi", "novig"), opener=opener)
        self.assertEqual([path.name for path in written],
                         ["kalshi_stats.json", "kalshi_stats.csv", "novig_stats.json", "novig_stats.csv"])
        self.assertEqual((self.path / "novig_stats.csv").read_bytes(), b"bytes for novig_stats.csv")
        self.assertTrue(all(url.startswith("https://lbtrading.com/stats/") for url, _ in seen))
        self.assertFalse(any("authorization" in name.lower() or "cookie" in name.lower() for _, headers in seen for name in headers))
        with self.assertRaises(sg.StatsError):
            sg.fetch(self.path, venues=("elsewhere",), opener=opener)

    def test_command_reports_every_venue(self):
        for venue in sg.VENUES:
            self.write(f"{venue}_stats.csv", "\n".join([HEADER, *ROWS]) + "\n")
            self.write(f"{venue}_stats.json", json.dumps({"revenue": "30", "fees": "10", "rebate": "10", "profit": "30",
                                                           "sharpe_ratio": "1.0"}))
        import contextlib
        import io
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(sg.main([str(self.path), "--monthly"]), 0)
        text = output.getvalue()
        for venue in (*sg.VENUES, "combined"):
            self.assertIn(f'"venue": "{venue}"', text)


if __name__ == "__main__":
    unittest.main()
