import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.experiments import compare_captures, run_experiment
from test_capture_backtest import PRODUCTION_URL, events_for, snapshot, trade
from test_experiments import config


class ReproducibilityTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.capture = self.root / "capture.jsonl"
        frames = [(snapshot(1), []), (snapshot(5), [trade("a", 3)]), (snapshot(9), []), (snapshot(13), [])]
        self.capture.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
        self.config = config()
        self.config["profiles"] = [self.config["profiles"][3]]
        self.config["stresses"] = [self.config["stresses"][0]]

    def test_source_manifest_matches_saved_package_without_local_secrets(self):
        result = compare_captures([self.capture], self.config, self.root / "reports")
        summary = json.loads(Path(result["summary"]).read_text())
        manifest = json.loads((self.root / "reports/source-manifest.json").read_text())
        self.assertEqual(manifest["implementation_sha256"], summary["implementation_sha256"])
        package = self.root / "reports/source/kalshiquant"
        self.assertIn("cli.py", manifest["files"])
        for name, expected in manifest["files"].items():
            self.assertEqual(hashlib.sha256((package / name).read_bytes()).hexdigest(), expected)
        self.assertFalse((package / ".env").exists())
        self.assertFalse((package / "secrets").exists())

    def test_saved_source_replays_in_a_separate_offline_process(self):
        result = compare_captures([self.capture], self.config, self.root / "original")
        source = self.root / "original/source"
        completed = subprocess.run([sys.executable, "-m", "kalshiquant.cli", "research-compare", str(self.capture),
                                   "--config", str(self.root / "original/config.json"),
                                   "--output-dir", str(self.root / "replayed")],
                                  env={"PYTHONPATH": str(source), "PATH": os.defpath, "KQ_ENV": "invalid"},
                                  cwd=self.root, capture_output=True, text=True, check=True, timeout=30)
        self.assertEqual(json.loads(completed.stdout)["cases"], 2)
        original = json.loads(Path(result["summary"]).read_text())
        replayed = json.loads((self.root / "replayed/summary.json").read_text())
        self.assertEqual(original["implementation_sha256"], replayed["implementation_sha256"])
        self.assertEqual(original["comparisons"], replayed["comparisons"])

    def test_caller_config_changes_cannot_rewrite_a_running_plan(self):
        def collect(tickers, directory, **kwargs):
            self.config["profiles"][0]["quotes"]["min_half_spread"] = "0.12"
            return {"captures": [{"path": str(self.capture), "failed": 0, "complete": True}], "interrupted": False}
        with patch("kalshiquant.experiments.discover_markets", return_value={"selected": [{"ticker": "TEST"}]}):
            with patch("kalshiquant.experiments.collect_markets", side_effect=collect):
                result = run_experiment(self.config, self.root, client=Mock(base_url=PRODUCTION_URL))
        plan = json.loads((Path(result["run_dir"]) / "plan.json").read_text())
        summary = json.loads(Path(result["summary"]).read_text())
        self.assertEqual(plan["config"], summary["config"])
        self.assertNotIn("min_half_spread", plan["config"]["profiles"][0]["quotes"])
