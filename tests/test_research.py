from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.cli import main
from kalshiquant.market_data import MarketDataError, normalize_orderbook
from kalshiquant.research import RecordingError, record_market, replay_recording


def observation(second=0, *, empty=False):
    book = {"orderbook_fp": {"yes_dollars": [] if empty else [["0.4201", "0.50"]], "no_dollars": [["0.5602", "3.00"]]}}
    return {"schema_version": 1, "source": "kalshi", "ticker": "TEST",
            "observed_at": f"2026-12-08T12:00:{second:02d}+00:00",
            "orderbook_response": book, "normalized": normalize_orderbook(book)}


def client_with(*responses):
    client = Mock(base_url="https://example.test/v2")
    client.snapshot.side_effect = responses
    return client


class RecordingTests(TestCase):
    def test_record_replay_round_trip_preserves_errors_and_exact_quotes(self):
        client = client_with(observation(0), MarketDataError("HTTP 429"), observation(10, empty=True))
        wait = Mock()
        with TemporaryDirectory() as directory:
            result = record_market(client, "TEST", Path(directory), samples=3, interval=2, wait=wait)
            events = [json.loads(line) for line in Path(result["path"]).read_text().splitlines()]
            replay = replay_recording(Path(result["path"]))
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(wait.call_count, 2)
        wait.assert_called_with(2)
        self.assertEqual([e["type"] for e in events], ["run_start", "snapshot", "sample_error", "snapshot", "run_end"])
        self.assertEqual(events[1]["snapshot"], observation(0))
        self.assertEqual(replay["observations"][0]["yes_spread"], "0.0197")
        self.assertEqual(replay["warnings"], {"missing_quote_side": 1})
        self.assertEqual(replay["max_observation_gap_seconds"], 10)
        self.assertTrue(replay["complete"])

    def test_interrupt_preserves_completed_samples(self):
        with TemporaryDirectory() as directory:
            result = record_market(client_with(observation()), "TEST", Path(directory), samples=3,
                                   wait=Mock(side_effect=KeyboardInterrupt))
            replay = replay_recording(Path(result["path"]))
        self.assertTrue(result["interrupted"])
        self.assertEqual(replay["succeeded"], 1)
        self.assertFalse(replay["complete"])

    def test_all_failed_run_does_not_invent_prices(self):
        with TemporaryDirectory() as directory:
            result = record_market(client_with(MarketDataError("offline")), "TEST", Path(directory), samples=1)
            replay = replay_recording(Path(result["path"]))
        self.assertEqual(replay["succeeded"], 0)
        self.assertEqual(replay["failed"], 1)
        self.assertIsNone(replay["mean_observed_spread"])

    def test_invalid_settings_do_not_create_files_or_call_api(self):
        client = client_with()
        with TemporaryDirectory() as directory:
            for settings in [{"samples": 0}, {"samples": 10001}, {"samples": 1.5}, {"interval": float("nan")}, {"interval": float("inf")}, {"interval": 0}]:
                with self.subTest(settings=settings), self.assertRaises(RecordingError):
                    record_market(client, "TEST", Path(directory), **settings)
            self.assertEqual(list(Path(directory).iterdir()), [])
        client.snapshot.assert_not_called()

    def test_oversized_observation_is_an_error_in_a_replayable_run(self):
        snapshot = observation()
        snapshot["large_metadata"] = "x" * 4000
        with TemporaryDirectory() as directory, patch("kalshiquant.research.MAX_LINE_BYTES", 2000):
            result = record_market(client_with(snapshot), "TEST", Path(directory), samples=1)
            replay = replay_recording(Path(result["path"]))
        self.assertEqual(result["failed"], 1)
        self.assertTrue(replay["complete"])
        self.assertEqual(replay["failed"], 1)


class ReplayTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        result = record_market(client_with(observation()), "TEST", Path(self.directory.name), samples=1)
        self.path = Path(result["path"])
        self.events = [json.loads(line) for line in self.path.read_text().splitlines()]

    def write(self, events):
        self.path.write_text("".join(json.dumps(event) + "\n" for event in events))

    def test_replay_recomputes_from_raw_book_and_flags_changed_stored_quotes(self):
        self.events[1]["snapshot"]["normalized"]["yes_bid"] = "0.99"
        self.write(self.events)
        result = replay_recording(self.path)
        self.assertEqual(result["observations"][0]["yes_bid"], "0.4201")
        self.assertEqual(result["warnings"]["stored_quotes_differ_from_recomputed"], 1)

    def test_missing_footer_preserves_data_but_marks_run_incomplete(self):
        self.write(self.events[:-1])
        result = replay_recording(self.path)
        self.assertFalse(result["complete"])
        self.assertIsNone(result["interrupted"])
        self.assertEqual(result["succeeded"], 1)

    def test_backwards_timestamps_are_rejected_and_crossed_books_are_flagged(self):
        with TemporaryDirectory() as directory:
            result = record_market(client_with(observation(10), observation(0)), "TEST", Path(directory),
                                   samples=2, wait=Mock())
            with self.assertRaises(RecordingError):
                replay_recording(Path(result["path"]))
        self.events[1]["snapshot"]["orderbook_response"]["orderbook_fp"]["yes_dollars"] = [["0.8", "1"]]
        self.write(self.events)
        replay = replay_recording(self.path)
        self.assertEqual(replay["warnings"]["crossed_book"], 1)

    def test_corrupt_identity_sequence_schema_and_footer_are_rejected(self):
        for change in ["ticker", "sequence", "schema", "footer", "extra"]:
            events = deepcopy(self.events)
            if change == "ticker":
                events[1]["snapshot"]["ticker"] = "OTHER"
            elif change == "sequence":
                events[1]["sequence"] = 2
            elif change == "schema":
                events[0]["schema_version"] = 99
            elif change == "footer":
                events[-1]["succeeded"] = 0
            else:
                events.append(events[1])
            self.write(events)
            with self.subTest(change=change), self.assertRaises(RecordingError):
                replay_recording(self.path)

    def test_truncated_json_and_empty_files_fail_clearly(self):
        self.path.write_text('{"secret": "do not print')
        with self.assertRaises(RecordingError) as caught:
            replay_recording(self.path)
        self.assertIn("line 1", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))
        self.path.write_text("")
        with self.assertRaises(RecordingError):
            replay_recording(self.path)

    def test_offline_cli_ignores_invalid_credentials_and_never_uses_network(self):
        output = StringIO()
        with patch.dict(os.environ, {"KQ_ENV": "invalid", "KALSHI_API_KEY_ID": "incomplete"}, clear=True):
            with patch("sys.argv", ["kalshiquant", "replay", str(self.path)]), redirect_stdout(output):
                with patch("kalshiquant.cli.load_env_file") as env, patch("kalshiquant.market_data.urlopen") as network:
                    self.assertEqual(main(), 0)
        env.assert_not_called()
        network.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["succeeded"], 1)
