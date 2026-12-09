"""Unauthenticated GET-only market research; no trading or account access."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import ssl
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import uuid4


class MarketDataError(ValueError):
    """An unavailable endpoint or invalid market-data response."""


class MarketDataClient:
    def __init__(self, base_url: str, timeout: float = 10):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urlencode(params)
        request = Request(url, headers={"Accept": "application/json", "User-Agent": "kalshiquant-research/0.1"}, method="GET")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read(10_000_001)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raise MarketDataError(f"Market-data request returned HTTP {status}") from None
        except URLError as exc:
            if isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise MarketDataError(
                    "TLS certificate verification failed; configure SSL_CERT_FILE with a trusted CA bundle"
                ) from None
            raise MarketDataError("Market-data request failed; check connectivity and endpoint configuration") from None
        except (TimeoutError, OSError):
            raise MarketDataError("Market-data request failed; check connectivity and endpoint configuration") from None
        if len(raw) > 10_000_000:
            raise MarketDataError("Market-data response exceeded the 10 MB limit")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise MarketDataError("Market-data response was not valid JSON") from None
        if not isinstance(payload, dict):
            raise MarketDataError("Expected a JSON object from the market-data endpoint")
        return payload

    def list_markets(self, *, series: str | None = None, limit: int = 10, cursor: str | None = None) -> dict:
        """Read one bounded page; return the cursor so pagination is explicit."""
        if not 1 <= limit <= 1000:
            raise MarketDataError("Market listing limit must be between 1 and 1000")
        params: dict[str, Any] = {"status": "open", "limit": limit, "mve_filter": "exclude"}
        if series:
            params["series_ticker"] = series
        if cursor:
            params["cursor"] = cursor
        payload = self._get("/markets", params)
        if not isinstance(payload.get("markets"), list) or not all(isinstance(m, dict) for m in payload["markets"]):
            raise MarketDataError("Market listing is missing a valid markets array")
        if not isinstance(payload.get("cursor"), str):
            raise MarketDataError("Market listing is missing a pagination cursor")
        return payload

    def snapshot(self, ticker: str) -> dict:
        ticker = ticker.strip()
        if not ticker:
            raise MarketDataError("A nonempty market ticker is required")
        path = "/markets/" + quote(ticker, safe="")
        request_started_at = datetime.now(timezone.utc).isoformat()
        metadata = self._get(path)
        market = metadata.get("market")
        if not isinstance(market, dict) or market.get("ticker") != ticker:
            raise MarketDataError("Market metadata does not match the requested ticker")
        # Metadata is checked first: the book endpoint can return an empty book
        # for an unknown ticker as well as a real market with no resting orders.
        book_requested_at = datetime.now(timezone.utc).isoformat()
        book = self._get(path + "/orderbook")
        return {
            "schema_version": 1,
            "source": "kalshi",
            "rest_base_url": self.base_url,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "request_started_at": request_started_at,
            "book_requested_at": book_requested_at,
            "ticker": ticker,
            "market": market,
            "orderbook_response": book,
            "normalized": normalize_orderbook(book),
        }

    def trades(self, ticker: str, *, min_ts: int, max_ts: int) -> list[dict]:
        """Read a complete bounded public-trade window; never return partial pages."""
        if not ticker or any(type(value) is not int or not 0 <= value <= 10_000_000_000 for value in (min_ts, max_ts)) or min_ts > max_ts:
            raise MarketDataError("Trade windows require a ticker and ordered Unix timestamps in seconds")
        rows, cursor, cursors, pages = [], "", set(), set()
        for _ in range(10):
            params = {"ticker": ticker, "min_ts": min_ts, "max_ts": max_ts, "limit": 1000, "is_block_trade": "false"}
            if cursor:
                params["cursor"] = cursor
            payload = self._get("/markets/trades", params)
            page, cursor = payload.get("trades"), payload.get("cursor")
            if not isinstance(page, list) or not all(isinstance(row, dict) for row in page) or not isinstance(cursor, str):
                raise MarketDataError("Invalid public trade page")
            fingerprint = json.dumps(page, sort_keys=True)
            if page and fingerprint in pages:
                raise MarketDataError("Repeated public trade page; window coverage is uncertain")
            pages.add(fingerprint)
            rows.extend(page)
            if not cursor:
                return rows
            if cursor in cursors:
                raise MarketDataError("Repeated trade cursor; window coverage is uncertain")
            cursors.add(cursor)
        raise MarketDataError("Trade pagination limit reached; window coverage is incomplete")

    def recent_trades(self, *, limit: int = 1000) -> list[dict]:
        """One public page for activity discovery, not a complete trade history."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise MarketDataError("Recent trade limit must be between 1 and 1000")
        payload = self._get("/markets/trades", {"limit": limit, "is_block_trade": "false"})
        rows = payload.get("trades")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise MarketDataError("Invalid recent trade page")
        return rows

    def fee_metadata(self, ticker: str) -> dict:
        """Read current market/event/series relationships and fee overrides."""
        market = self._get("/markets/" + quote(ticker, safe="")).get("market")
        if not isinstance(market, dict) or market.get("ticker") != ticker:
            raise MarketDataError("Fee metadata market does not match its requested ticker")
        event_ticker = market.get("event_ticker")
        if not isinstance(event_ticker, str) or not event_ticker:
            raise MarketDataError("Fee metadata requires an event ticker")
        event_response = self._get("/events/" + quote(event_ticker, safe=""), {"exclude_markets": "true"})
        event = event_response.get("event")
        if not isinstance(event, dict) or event.get("event_ticker") != event_ticker:
            raise MarketDataError("Fee metadata event identity does not match")
        series_ticker = event.get("series_ticker")
        if not isinstance(series_ticker, str) or not series_ticker:
            raise MarketDataError("Fee metadata requires a series ticker")
        series_response = self._get("/series/" + quote(series_ticker, safe=""))
        series = series_response.get("series")
        if not isinstance(series, dict) or series.get("ticker") != series_ticker:
            raise MarketDataError("Fee metadata series identity does not match")
        return {"ticker": ticker, "source_url": self.base_url,
                "observed_at": datetime.now(timezone.utc).isoformat(), "market": market,
                "event_response": event_response, "series_response": series_response}


def normalize_orderbook(payload: dict) -> dict[str, str | None]:
    """Derive YES prices using exact decimals; missing sides stay unknown."""
    book = payload.get("orderbook_fp")
    if not isinstance(book, dict):
        raise MarketDataError("Expected the documented orderbook_fp response format")

    def best_bid(side: str) -> Decimal | None:
        levels = book.get(side)
        if not isinstance(levels, list):
            raise MarketDataError(f"Missing order-book side: {side}")
        prices = []
        for level in levels:
            if not isinstance(level, list) or len(level) != 2 or not all(isinstance(v, str) for v in level):
                raise MarketDataError("Expected string price/quantity pairs in the order book")
            try:
                price, quantity = (Decimal(value) for value in level)
            except InvalidOperation:
                raise MarketDataError("Invalid numeric order-book value") from None
            if not price.is_finite() or not quantity.is_finite() or not 0 <= price <= 1 or quantity < 0:
                raise MarketDataError("Order-book price or quantity is outside its valid range")
            if quantity > 0:
                prices.append(price)
        return max(prices) if prices else None

    yes_bid = best_bid("yes_dollars")
    no_bid = best_bid("no_dollars")
    yes_ask = Decimal("1") - no_bid if no_bid is not None else None
    spread = yes_ask - yes_bid if yes_ask is not None and yes_bid is not None else None
    values = {"yes_bid": yes_bid, "yes_ask": yes_ask, "yes_spread": spread}
    # A negative spread is preserved as an observation, not called profit.
    return {key: format(value, "f") if value is not None else None for key, value in values.items()}


def save_snapshot(snapshot: dict, data_dir: Path) -> Path:
    directory = data_dir / "snapshots"
    directory.mkdir(parents=True, exist_ok=True)
    # Filenames never contain the user-supplied ticker.
    path = directory / f"{uuid4().hex}.json"
    with path.open("x", encoding="utf-8") as handle:
        json.dump(snapshot, handle, indent=2, allow_nan=False)
        handle.write("\n")
    return path
