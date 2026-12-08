from contextlib import redirect_stdout
from decimal import Decimal
from io import BytesIO, StringIO
import json
import os
import ssl
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from kalshiquant.cli import main
from kalshiquant.market_data import MarketDataClient, MarketDataError, normalize_orderbook


def book(yes=None, no=None):
    return {"orderbook_fp": {"yes_dollars": yes or [], "no_dollars": no or []}}


class OrderbookTests(TestCase):
    def test_exact_subpenny_prices_and_fractional_sizes(self):
        result = normalize_orderbook(book([["0.4101", "0.50"], ["0.4000", "10.00"]], [["0.5602", "13.25"]]))
        self.assertEqual(Decimal(result["yes_bid"]), Decimal("0.4101"))
        self.assertEqual(Decimal(result["yes_ask"]), Decimal("0.4398"))
        self.assertEqual(Decimal(result["yes_spread"]), Decimal("0.0297"))

    def test_empty_and_one_sided_books_do_not_invent_quotes(self):
        self.assertEqual(normalize_orderbook(book()), {"yes_bid": None, "yes_ask": None, "yes_spread": None})
        result = normalize_orderbook(book(no=[["0.6", "1"]]))
        self.assertIsNone(result["yes_bid"])
        self.assertEqual(result["yes_ask"], "0.4")
        self.assertIsNone(result["yes_spread"])

    def test_invalid_data_is_rejected(self):
        for level in [["NaN", "1"], ["Infinity", "1"], ["1.1", "1"], ["0.4", "-1"], ["bad", "1"], [0.4, 1]]:
            with self.subTest(level=level), self.assertRaises(MarketDataError):
                normalize_orderbook(book([level]))
        with self.assertRaises(MarketDataError):
            normalize_orderbook({})

    def test_zero_size_levels_are_not_executable_quotes(self):
        result = normalize_orderbook(book([["0.99", "0"], ["0.4", "2"]]))
        self.assertEqual(result["yes_bid"], "0.4")


class ClientTests(TestCase):
    def test_certificate_failure_explains_verified_bundle_configuration(self):
        error = URLError(ssl.SSLCertVerificationError("untrusted certificate"))
        with patch("kalshiquant.market_data.urlopen", side_effect=error):
            with self.assertRaisesRegex(MarketDataError, "SSL_CERT_FILE"):
                MarketDataClient("https://example.test").list_markets()

    def test_invalid_listing_limit_never_makes_a_request(self):
        with patch("kalshiquant.market_data.urlopen") as opened:
            for limit in [0, -1, 1001]:
                with self.subTest(limit=limit), self.assertRaises(MarketDataError):
                    MarketDataClient("https://example.test").list_markets(limit=limit)
        opened.assert_not_called()

    def test_get_only_listing_encodes_filters_and_preserves_cursor(self):
        response = {"markets": [{"ticker": "TEST"}], "cursor": "next page"}
        with patch("kalshiquant.market_data.urlopen", return_value=BytesIO(json.dumps(response).encode())) as opened:
            result = MarketDataClient("https://example.test/v2").list_markets(series="A&B", cursor="a+b")
        request = opened.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertIn("series_ticker=A%26B", request.full_url)
        self.assertIn("cursor=a%2Bb", request.full_url)
        self.assertFalse(request.has_header("Authorization"))
        self.assertEqual(result["cursor"], "next page")

    def test_http_network_and_invalid_json_fail_clearly(self):
        for error in [HTTPError("https://example.test", 429, "rate limited", {}, None), URLError("offline")]:
            with self.subTest(error=error), patch("kalshiquant.market_data.urlopen", side_effect=error):
                with self.assertRaises(MarketDataError):
                    MarketDataClient("https://example.test").list_markets()
        for raw in [b"not json", b"[]", b'{"markets": []}']:
            with self.subTest(raw=raw), patch("kalshiquant.market_data.urlopen", return_value=BytesIO(raw)):
                with self.assertRaises(MarketDataError):
                    MarketDataClient("https://example.test").list_markets()

    def test_unknown_ticker_does_not_become_a_valid_empty_snapshot(self):
        with patch.object(MarketDataClient, "_get", return_value={"market": {"ticker": "OTHER"}}) as get:
            with self.assertRaises(MarketDataError):
                MarketDataClient("https://example.test").snapshot("TEST")
        self.assertEqual(get.call_count, 1)

    def test_cli_snapshot_round_trip_with_synthetic_responses(self):
        metadata = {"market": {"ticker": "TEST", "rules_primary": "Synthetic event"}}
        raw_book = book([["0.42", "2"]], [["0.56", "3"]])
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"KQ_DATA_DIR": directory}, clear=True):
            output = StringIO()
            with patch("kalshiquant.cli.load_env_file"), patch("sys.argv", ["kalshiquant", "snapshot", "TEST"]):
                with patch.object(MarketDataClient, "_get", side_effect=[metadata, raw_book]), redirect_stdout(output):
                    self.assertEqual(main(), 0)
            files = list((Path(directory) / "snapshots").glob("*.json"))
            self.assertEqual(len(files), 1)
            saved = json.loads(files[0].read_text())
            self.assertEqual(saved, json.loads(output.getvalue()))
            self.assertEqual(saved["market"]["rules_primary"], "Synthetic event")
            self.assertEqual(saved["orderbook_response"], raw_book)
            self.assertEqual(Decimal(saved["normalized"]["yes_spread"]), Decimal("0.02"))
