from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from kalshiquant.evaluation_windows import frame_partitions, summarize_windows
from kalshiquant.experiments import compare_captures
from kalshiquant.maker_backtest import backtest_maker
from kalshiquant.models import ModelError
from test_capture_backtest import events_for, snapshot, trade
from test_experiments import config


class PartitionTests(TestCase):
    def test_windows_cover_frames_once_and_never_overlap(self):
        for count in range(2, 50):
            for fraction in (D(".2"), D(".5"), D(".8")):
                for windows in range(1, 11):
                    partitions = frame_partitions(count, fraction, windows)
                    if not partitions:
                        continue
                    covered = [frame for _, first, last in partitions for frame in range(first, last)]
                    self.assertEqual(covered, list(range(count)))
                    self.assertEqual(len(partitions), windows + 1)
                    self.assertEqual(len({name for name, _, _ in partitions}), windows + 1)

    def test_insufficient_and_invalid_windows_are_distinct(self):
        self.assertEqual(frame_partitions(2, D(".5"), 3), [])
        self.assertEqual(frame_partitions(0, D(".5")), [])
        for args in ((10, D(".5"), 0), (10, D(".5"), True), (10, D("NaN"), 1), (-1, D(".5"), 1)):
            with self.assertRaises(ModelError): frame_partitions(*args)

    def test_no_fill_windows_do_not_become_winning_or_losing_windows(self):
        def row(index, fills, pnl):
            return {"dataset": 0, "ticker": "TEST", "profile": "adaptive", "stress": "base",
                    "partition": "evaluation_" + str(index), "fill_count": fills,
                    "simulated_midpoint_pnl": pnl, "evidence": "insufficient"}
        summary = summarize_windows([row(1, 2, ".1"), row(2, 2, "-.2"), row(3, 0, "0"), row(4, 1, None)])[0]
        self.assertEqual(summary["evaluation_windows"], 4)
        self.assertEqual(summary["windows_with_fills"], 3)
        self.assertEqual(summary["winning_windows"], 1)
        self.assertEqual(summary["losing_windows"], 1)
        self.assertEqual(summary["windows_with_missing_value"], 1)
        self.assertEqual(D(summary["median_traded_window_pnl"]), D("-.05"))


class WindowExperimentTests(TestCase):
    def test_reports_reset_state_and_keep_evaluation_windows_disjoint(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "capture.jsonl"
            frames = [(snapshot(index * 4 + 1), [] if not index else [trade(str(index), index * 4,
                      price=".47" if index % 2 else ".53", direction="no" if index % 2 else "yes")]) for index in range(24)]
            path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
            cfg = config()
            cfg["evaluation_windows"] = 3
            cfg["profiles"] = [cfg["profiles"][3]]
            cfg["stresses"] = [cfg["stresses"][0]]
            result = compare_captures([path], cfg, root / "reports")
            self.assertEqual(result["cases"], 4)
            summary = json.loads(Path(result["summary"]).read_text())
            ranges = summary["datasets"][0]["partitions"]
            self.assertEqual([(row["start"], row["end"]) for row in ranges], [(0, 12), (12, 16), (16, 20), (20, 24)])
            self.assertEqual(summary["window_consistency"][0]["evaluation_windows"], 3)
            first = json.loads((root / "reports/00-evaluation_01-adaptive-base.json").read_text())
            # The very first print in each window precedes its first new quote.
            self.assertNotIn("12", [f["trade_id"] for f in first["fills"]])
            self.assertTrue((root / "reports/window-consistency.json").is_file())

    def test_later_books_cannot_change_an_earlier_window_result(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            frames = [(snapshot(1), []), (snapshot(5), [trade("earlier", 3)]),
                      (snapshot(9), []), (snapshot(13), [])]
            def save(): path.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
            save()
            first = backtest_maker(path, end_frame=2)
            frames[3] = (snapshot(13, ".10", ".20"), [])
            save()
            changed = backtest_maker(path, end_frame=2)
            self.assertNotEqual(first["input_sha256"], changed["input_sha256"])
            self.assertEqual(first["fills"], changed["fills"])
            self.assertEqual(first["simulated_midpoint_pnl"], changed["simulated_midpoint_pnl"])
