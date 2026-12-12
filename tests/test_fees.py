from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kalshiquant.experiments import compare_captures, run_experiment
from kalshiquant.fees import FeeError, load_fee_records, parse_fee_record, select_fee_record
from kalshiquant.market_data import MarketDataClient, MarketDataError
from test_capture_backtest import BASE, PRODUCTION_URL, events_for, snapshot, stamp, trade
from test_experiments import config


def fee_record(fee_type="quadratic", **event_override):
    return {"ticker": "TEST", "source_url": PRODUCTION_URL, "observed_at": stamp(0),
            "market": {"ticker": "TEST", "event_ticker": "EVENT"},
            "event_response": {"event": {"event_ticker": "EVENT", "series_ticker": "SERIES", **event_override}},
            "series_response": {"series": {"ticker": "SERIES", "fee_type": fee_type, "fee_multiplier": 1}}}


class FeeRecordTests(TestCase):
    def test_fee_types_and_event_override_are_explicit(self):
        for kind, rate in (("quadratic", "0"), ("quadratic_with_maker_fees", ".0175"),
                           ("quadratic_with_combo_maker_fees", ".035")):
            self.assertEqual(parse_fee_record(fee_record(kind)).rate, D(rate))
        override = parse_fee_record(fee_record("quadratic", fee_type_override="quadratic_with_maker_fees", fee_multiplier_override=2))
        self.assertEqual(override.rate * override.multiplier, D(".035"))
        self.assertTrue(override.event_override)

    def test_unknown_flat_partial_overrides_and_bad_identity_are_rejected(self):
        for mode in ("flat", "unknown", "partial", "identity", "multiplier", "source", "time"):
            row = fee_record()
            if mode in {"flat", "unknown"}: row["series_response"]["series"]["fee_type"] = mode
            elif mode == "partial": row["event_response"]["event"]["fee_type_override"] = "quadratic"
            elif mode == "identity": row["event_response"]["event"]["event_ticker"] = "OTHER"
            elif mode == "multiplier": row["series_response"]["series"]["fee_multiplier"] = True
            elif mode == "source": row["source_url"] = "https://untrusted.test"
            else: row["observed_at"] = "2026-12-08T12:00:00"
            with self.subTest(mode=mode), self.assertRaises(FeeError): parse_fee_record(row)

    def test_future_and_stale_metadata_cannot_price_an_earlier_period(self):
        records = {"TEST": parse_fee_record(fee_record())}
        self.assertEqual(select_fee_record(records, "TEST", BASE, BASE + timedelta(seconds=10), 10), records["TEST"])
        for ticker, first, last, age in (("OTHER", BASE, BASE, 10),
                                        ("TEST", BASE - timedelta(seconds=1), BASE, 10),
                                        ("TEST", BASE, BASE + timedelta(seconds=11), 10)):
            with self.assertRaises(FeeError): select_fee_record(records, ticker, first, last, age)

    def test_file_hash_and_duplicate_size_limits(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fees.json"
            path.write_text(json.dumps({"schema_version": 1, "records": [fee_record()]}))
            records, digest = load_fee_records(path)
            self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertIn("TEST", records)
            path.write_text(json.dumps({"schema_version": 1, "records": [fee_record(), fee_record()]}))
            with self.assertRaises(FeeError): load_fee_records(path)
            path.write_bytes(b"x" * 5_000_001)
            with self.assertRaisesRegex(FeeError, "5 MB"): load_fee_records(path)


class FeeClientTests(TestCase):
    def test_public_relationship_lookup_does_not_infer_series_from_ticker(self):
        client = MarketDataClient(PRODUCTION_URL)
        row = fee_record()
        with patch.object(client, "_get", side_effect=[{"market": row["market"]}, row["event_response"], row["series_response"]]) as get:
            record = client.fee_metadata("TEST")
        self.assertEqual(get.call_args_list[1].args, ("/events/EVENT", {"exclude_markets": "true"}))
        self.assertEqual(get.call_args_list[2].args[0], "/series/SERIES")
        self.assertEqual(parse_fee_record(record).ticker, "TEST")

    def test_mismatched_event_prevents_series_lookup(self):
        client = MarketDataClient(PRODUCTION_URL)
        row = fee_record()
        with patch.object(client, "_get", side_effect=[{"market": row["market"]}, {"event": {"event_ticker": "OTHER"}}]) as get:
            with self.assertRaises(MarketDataError): client.fee_metadata("TEST")
        self.assertEqual(get.call_count, 2)


class RecordedFeeExperimentTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.capture = self.root / "capture.jsonl"
        self.fees = self.root / "fees.json"
        frames = [(snapshot(1), []), (snapshot(5), [trade("a", 3)]),
                  (snapshot(9), []), (snapshot(13), [trade("b", 11)])]
        self.capture.write_text("".join(json.dumps(e) + "\n" for e in events_for(frames)))
        self.fees.write_text(json.dumps({"schema_version": 1, "records": [fee_record()]}))
        self.config = config()
        self.config["fees"] = {"mode": "recorded", "max_age_seconds": 86400}

    def test_comparison_uses_recorded_fees_and_preserves_provenance_offline(self):
        with patch("kalshiquant.market_data.urlopen") as network:
            result = compare_captures([self.capture], self.config, self.root / "reports", fee_records=self.fees)
        network.assert_not_called()
        summary = json.loads(Path(result["summary"]).read_text())
        for row in summary["comparisons"]:
            report = json.loads((self.root / "reports" / row["report"]).read_text())
            self.assertEqual(report["quote_policy"]["maker_fee_rate"], "0")
            self.assertEqual(report["fee_source"]["fee_type"], "quadratic")
            self.assertEqual(report["fee_source"]["records_sha256"], summary["fee_records_sha256"])

    def test_fee_mode_mismatch_rejects_before_creating_reports(self):
        with self.assertRaisesRegex(ValueError, "requires --fees"):
            compare_captures([self.capture], self.config, self.root / "missing")
        with self.assertRaisesRegex(ValueError, "assumed mode"):
            compare_captures([self.capture], config(), self.root / "ignored", fee_records=self.fees)
        self.assertFalse((self.root / "missing").exists())
        self.assertFalse((self.root / "ignored").exists())

    def test_fee_stress_can_charge_a_market_whose_recorded_maker_rate_is_zero(self):
        self.config["stresses"][2]["maker_fee_rate_floor"] = "0.0175"
        result = compare_captures([self.capture], self.config, self.root / "stressed", fee_records=self.fees)
        summary = json.loads(Path(result["summary"]).read_text())
        row = next(r for r in summary["comparisons"] if r["stress"] == "higher_fees" and r["profile"] == "adaptive")
        report = json.loads((self.root / "stressed" / row["report"]).read_text())
        self.assertEqual(report["quote_policy"]["maker_fee_rate"], "0.0175")
        self.assertEqual(report["quote_policy"]["fee_multiplier"], "2")
        self.assertEqual(report["fee_source"]["recorded_maker_rate"], "0")
        self.assertEqual(report["fee_source"]["stress_rate_floor"], "0.0175")

    def test_future_metadata_prevents_success_summary(self):
        row = fee_record()
        row["observed_at"] = stamp(20)
        self.fees.write_text(json.dumps({"schema_version": 1, "records": [row]}))
        with self.assertRaisesRegex(FeeError, "after the evaluated"):
            compare_captures([self.capture], self.config, self.root / "future", fee_records=self.fees)
        self.assertFalse((self.root / "future/summary.json").exists())

    def test_online_run_saves_fee_records_before_collection(self):
        client = Mock(base_url=PRODUCTION_URL)
        client.fee_metadata.return_value = fee_record()
        def collect(tickers, directory, **kwargs):
            self.assertTrue((directory / "fee-records.json").is_file())
            return {"captures": [{"path": str(self.capture), "failed": 0, "complete": True}], "interrupted": False}
        with patch("kalshiquant.experiments.discover_markets", return_value={"selected": [{"ticker": "TEST"}]}):
            with patch("kalshiquant.experiments.collect_markets", side_effect=collect):
                result = run_experiment(self.config, self.root, client=client)
        self.assertTrue(result["complete"])
        self.assertTrue((Path(result["run_dir"]) / "fee-records.json").is_file())
