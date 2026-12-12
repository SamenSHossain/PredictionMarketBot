from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from kalshiquant.cli import main
from kalshiquant.maker_backtest import SimulationPolicy, backtest_maker
from kalshiquant.models import ForecastSeries, ModelError
from test_capture_backtest import events_for, snapshot, stamp, trade


class MakerForecastTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.capture = self.root / "capture.jsonl"
        self.forecasts = self.root / "forecasts.json"

    def write(self, frames, forecasts, ticker="TEST"):
        self.capture.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
        rows = [{"as_of": stamp(second), "source": "synthetic probability", "model": {"type": "probability", "probability_yes": probability}}
                for second, probability in forecasts]
        self.forecasts.write_text(json.dumps({"schema_version": 1, "ticker": ticker, "forecasts": rows}))

    def test_future_forecast_cannot_generate_an_earlier_fill(self):
        frames = [(snapshot(1), []), (snapshot(5), [trade("early", 3, price=".54")]),
                  (snapshot(9), [trade("before_quote", 7, price=".54")]),
                  (snapshot(13), [trade("valid", 11, price=".54")])]
        self.write(frames, [(6, ".6")])
        report = backtest_maker(self.capture, forecast_path=self.forecasts)
        self.assertEqual([f["trade_id"] for f in report["fills"]], ["valid"])
        self.assertEqual(report["decisions"]["no_available_fresh_forecast"], 2)
        self.assertEqual(report["reference_mode"], "external_forecast")
        self.assertIsNone(report["forecast_observations"][0]["as_of"])

    def test_forecast_expiry_applies_between_observations(self):
        frames = [(snapshot(1), []), (snapshot(7), [trade("expired", 5, price=".54")]),
                  (snapshot(11), [trade("fresh", 9, price=".54")])]
        self.write(frames, [(0, ".6"), (6, ".6")])
        report = backtest_maker(self.capture, policy=SimulationPolicy(max_forecast_age_seconds=4), forecast_path=self.forecasts)
        self.assertEqual([f["trade_id"] for f in report["fills"]], ["fresh"])
        self.assertGreater(report["trade_filters"]["expired"], 0)

    def test_later_prediction_changes_hash_but_not_earlier_decisions(self):
        frames = [(snapshot(1), []), (snapshot(5), [trade("fill", 3, price=".54")])]
        self.write(frames, [(0, ".6"), (100, ".2")])
        first = backtest_maker(self.capture, forecast_path=self.forecasts)
        self.write(frames, [(0, ".6"), (100, ".9")])
        changed = backtest_maker(self.capture, forecast_path=self.forecasts)
        self.assertNotEqual(first["forecast_sha256"], changed["forecast_sha256"])
        self.assertEqual(first["fills"], changed["fills"])
        self.assertEqual(first["forecast_observations"], changed["forecast_observations"])

    def test_wrong_market_and_unused_control_forecasts_fail_explicitly(self):
        self.write([(snapshot(1), [])], [(0, ".6")], ticker="OTHER")
        with self.assertRaisesRegex(ModelError, "ticker"):
            backtest_maker(self.capture, forecast_path=self.forecasts)
        with self.assertRaisesRegex(ModelError, "only to the adaptive"):
            backtest_maker(self.capture, strategy="join", forecast_path=self.forecasts)

    def test_forecast_hash_covers_loaded_bytes_and_size_is_bounded(self):
        self.write([(snapshot(1), [])], [(0, ".6")])
        self.assertEqual(ForecastSeries.load(self.forecasts).sha256, hashlib.sha256(self.forecasts.read_bytes()).hexdigest())
        self.forecasts.write_bytes(b"x" * 5_000_001)
        with self.assertRaisesRegex(ModelError, "5 MB"):
            ForecastSeries.load(self.forecasts)

    def test_offline_forecast_cli_never_loads_keys_or_uses_network(self):
        self.write([(snapshot(1), []), (snapshot(5), [trade("fill", 3, price=".54")])], [(0, ".6")])
        argv = ["kalshiquant", "backtest-maker", str(self.capture), "--forecasts", str(self.forecasts)]
        with patch.dict(os.environ, {"KQ_ENV": "invalid"}, clear=True), patch("sys.argv", argv), redirect_stdout(StringIO()):
            with patch("kalshiquant.cli.load_env_file") as env, patch("kalshiquant.market_data.urlopen") as network:
                self.assertEqual(main(), 0)
        env.assert_not_called()
        network.assert_not_called()
