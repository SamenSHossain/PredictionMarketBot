"""Serialized, journaled demo order lifecycle and conservative risk controls."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import fcntl
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from uuid import uuid4

from kalshiquant.demo_api import DemoClient, ExecutionError, RequestSigner, identifier, validate_demo_url
from kalshiquant.models import ModelError, timestamp


def number(value, *, signed=False) -> Decimal:
    try:
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError
        result = Decimal(value)
        if not result.is_finite() or abs(result) > Decimal("1000000000000") or (not signed and result < 0):
            raise ValueError
        return result
    except (ValueError, InvalidOperation):
        raise ExecutionError("Missing or invalid numeric exchange state; refusing to trade") from None


def private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ExecutionError("Demo state directory must be owned, non-symlinked, and private (0700)")


def stop_execution(state_dir: Path) -> dict:
    private_directory(state_dir)
    descriptor = os.open(state_dir / "STOP", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    os.close(descriptor)
    return {"stopped": True, "state_dir": str(state_dir), "resting_orders_canceled": False}


@dataclass(frozen=True)
class DemoLimits:
    max_order_contracts: int = 1
    max_open_orders: int = 2
    max_market_contracts: int = 5
    max_total_risk_dollars: Decimal = Decimal("10")
    max_cumulative_cost_dollars: Decimal = Decimal("20")
    order_ttl_seconds: int = 30
    min_order_interval_seconds: int = 2

    def __post_init__(self):
        for value in (self.max_order_contracts, self.max_open_orders, self.max_market_contracts):
            if type(value) is not int or not 1 <= value <= 1000:
                raise ExecutionError("Demo count limits must be integers between 1 and 1000")
        for value in (self.max_total_risk_dollars, self.max_cumulative_cost_dollars):
            if not isinstance(value, Decimal) or not value.is_finite() or not 0 < value <= 10000:
                raise ExecutionError("Demo monetary limits must be finite, positive, and at most $10000")
        if type(self.order_ttl_seconds) is not int or not 5 <= self.order_ttl_seconds <= 120:
            raise ExecutionError("Demo order TTL must be between 5 and 120 seconds")
        if type(self.min_order_interval_seconds) is not int or not 1 <= self.min_order_interval_seconds <= 3600:
            raise ExecutionError("Demo order interval must be between 1 and 3600 seconds")


class DemoExecutor:
    def __init__(self, client: DemoClient, state_dir: Path, limits: DemoLimits | None = None):
        validate_demo_url(client.base_url)
        self.client = client
        self.state_dir = state_dir
        self.limits = limits or DemoLimits()
        self._session_connection = None
        self._session_thread = None

    @classmethod
    def from_settings(cls, settings, *, state_dir: Path | None = None) -> "DemoExecutor":
        # Validate the environment and destination before opening a private key.
        if settings.env != "sandbox":
            raise ExecutionError("Demo execution requires KQ_ENV=sandbox")
        validate_demo_url(settings.kalshi_rest_base_url)
        if not settings.kalshi_api_key_id or not settings.kalshi_private_key_path:
            raise ExecutionError("Set demo KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH locally")
        signer = RequestSigner.from_file(settings.kalshi_api_key_id, settings.kalshi_private_key_path)
        return cls(DemoClient(settings.kalshi_rest_base_url, signer), state_dir or settings.data_dir / "demo")

    @contextmanager
    def _locked(self):
        if self._session_connection is not None:
            if self._session_thread != threading.get_ident():
                raise ExecutionError("The demo session is owned by another thread")
            yield self._session_connection
            return
        private_directory(self.state_dir)
        descriptor = os.open(self.state_dir / "execution.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ExecutionError("Unsafe demo lock file")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ExecutionError("Another demo command is using this journal") from None
            path = self.state_dir / "orders.sqlite3"
            db_fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                info = os.fstat(db_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ExecutionError("Unsafe demo journal permissions")
            finally:
                os.close(db_fd)
            connection = sqlite3.connect(path, isolation_level=None)
            try:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS identity (value TEXT PRIMARY KEY);
                    CREATE TABLE IF NOT EXISTS orders (
                        client_id TEXT PRIMARY KEY, ticker TEXT NOT NULL, side TEXT NOT NULL,
                        quantity INTEGER NOT NULL, price TEXT NOT NULL, reserved TEXT NOT NULL,
                        created REAL NOT NULL, order_id TEXT, state TEXT NOT NULL,
                        filled TEXT NOT NULL DEFAULT '0', remaining TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS fills (
                        fill_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, quantity TEXT NOT NULL,
                        fee TEXT NOT NULL, yes_price TEXT NOT NULL);
                """)
                identity = connection.execute("SELECT value FROM identity").fetchone()
                if identity and identity["value"] != self.client.identity:
                    raise ExecutionError("Journal belongs to a different demo key or endpoint")
                if not identity:
                    connection.execute("INSERT INTO identity VALUES (?)", (self.client.identity,))
                self._session_connection = connection
                self._session_thread = threading.get_ident()
                yield connection
            finally:
                self._session_connection = None
                self._session_thread = None
                connection.close()
        finally:
            os.close(descriptor)

    @staticmethod
    def _rows(db):
        return [dict(row) for row in db.execute("SELECT * FROM orders ORDER BY created")]

    def _reconcile(self, db) -> dict:
        rows = self._rows(db)
        unknown = [row for row in rows if not row["order_id"] and row["state"] != "rejected"]
        candidates = self.client.orders() if unknown else []
        for local in rows:
            if local["state"] == "rejected":
                continue
            if local["state"] in {"canceled", "executed"}:
                stored = db.execute("SELECT quantity FROM fills WHERE order_id=?", (local["order_id"],)).fetchall()
                if sum((number(row["quantity"]) for row in stored), Decimal("0")) == number(local["filled"]):
                    continue  # Terminal order and complete fill ledger are already confirmed.
            order_id = local["order_id"]
            if not order_id:
                matches = [order for order in candidates if order.get("client_order_id") == local["client_id"]]
                if len(matches) > 1:
                    raise ExecutionError("Duplicate broker orders for a client ID; trading remains blocked")
                if not matches:
                    continue  # Absence from an asynchronous read is not rejection.
                order_id = identifier(matches[0]["order_id"])
                db.execute("UPDATE orders SET order_id=? WHERE client_id=?", (order_id, local["client_id"]))
            try:
                order = self.client.order(order_id)
            except ExecutionError as exc:
                if exc.status == 404:
                    continue  # A recent order can be temporarily invisible.
                raise
            if (order.get("client_order_id") != local["client_id"] or order.get("ticker") != local["ticker"]
                    or order.get("order_id") != order_id):
                raise ExecutionError("Broker order identity mismatch; trading remains blocked")
            expected_side = "bid" if local["side"] == "yes" else "ask"
            expected_price = number(local["price"]) if local["side"] == "yes" else 1 - number(local["price"])
            if order.get("book_side") != expected_side or number(order.get("yes_price_dollars")) != expected_price:
                raise ExecutionError("Broker order direction or price differs from the journal")
            filled, remaining = number(order.get("fill_count_fp")), number(order.get("remaining_count_fp"))
            if number(order.get("initial_count_fp")) != local["quantity"] or filled + remaining > local["quantity"]:
                raise ExecutionError("Broker order quantity differs from the journal")
            status = order.get("status")
            if status not in {"resting", "canceled", "executed"} or (status != "resting" and remaining != 0):
                raise ExecutionError("Invalid broker order status")
            if filled >= number(local["filled"]) and remaining <= number(local["remaining"]):
                state = "open" if status == "resting" else status
                if local["state"] == "cancel_pending" and status == "resting":
                    state = "cancel_pending"
                db.execute("UPDATE orders SET state=?,filled=?,remaining=? WHERE client_id=?",
                           (state, str(filled), str(remaining), local["client_id"]))
            for fill in self.client.fills(order_id):
                if fill.get("order_id") != order_id or fill.get("ticker") != local["ticker"]:
                    raise ExecutionError("Broker fill identity mismatch")
                fill_id = identifier(fill.get("fill_id"))
                values = (fill_id, order_id, str(number(fill.get("count_fp"))),
                          str(number(fill.get("fee_cost"))), str(number(fill.get("yes_price_dollars"))))
                prior = db.execute("SELECT * FROM fills WHERE fill_id=?", (fill_id,)).fetchone()
                if prior and tuple(prior) != values:
                    raise ExecutionError("Previously recorded fill changed")
                db.execute("INSERT OR IGNORE INTO fills VALUES (?,?,?,?,?)", values)
        return {"orders": self._rows(db), "fills_recorded": db.execute("SELECT COUNT(*) FROM fills").fetchone()[0],
                "stopped": (self.state_dir / "STOP").exists()}

    def reconcile(self) -> dict:
        with self._locked() as db:
            result = self._reconcile(db)
            result["positions"] = self.client.positions()
            return result

    @contextmanager
    def session(self):
        """Keep one writer lease across a bounded strategy run and its cleanup."""
        with self._locked():
            yield self

    def local_orders(self) -> list[dict]:
        """Read persistent intents without depending on exchange availability."""
        with self._locked() as db:
            return self._rows(db)

    def local_fills(self) -> list[dict]:
        with self._locked() as db:
            return [dict(row) for row in db.execute("SELECT * FROM fills ORDER BY fill_id")]

    def _check_risk(self, db, ticker: str, quantity: int, price: Decimal) -> None:
        limits = self.limits
        rows = self._rows(db)
        if (self.state_dir / "STOP").exists():
            raise ExecutionError("Demo emergency stop is active")
        if any(row["state"] in {"submit_pending", "unknown", "cancel_pending"} for row in rows):
            raise ExecutionError("An order outcome is unresolved; reconcile before placing another order")
        if rows and time.time() - max(row["created"] for row in rows) < limits.min_order_interval_seconds:
            raise ExecutionError("Demo order placement rate limit reached")
        reserve = Decimal(quantity) * Decimal("1.10")
        cumulative = sum((number(row["reserved"]) for row in rows if row["state"] != "rejected"), Decimal("0"))
        if cumulative + reserve > limits.max_cumulative_cost_dollars:
            raise ExecutionError("Demo cumulative order budget exceeded")
        balance = self.client.balance()
        cash = number(balance.get("balance_dollars"))
        if price * quantity + Decimal("0.10") * quantity > cash:
            raise ExecutionError("Insufficient demo cash including the fee reserve")
        positions = self.client.positions()
        resting = self.client.orders(status="resting")
        local_open = {row["order_id"] for row in rows if row["state"] == "open"}
        remote_open = {identifier(order.get("order_id")) for order in resting}
        if len(local_open | remote_open) >= limits.max_open_orders:
            raise ExecutionError("Demo open-order limit reached")
        local_qty: dict[str, Decimal] = {}
        remote_qty: dict[str, Decimal] = {}
        local_remaining: dict[str, tuple[str, Decimal]] = {}
        for row in rows:
            if row["state"] != "rejected":
                local_qty[row["ticker"]] = local_qty.get(row["ticker"], Decimal("0")) + number(row["filled"])
                if row["order_id"]:
                    local_remaining[row["order_id"]] = (row["ticker"], number(row["remaining"]))
        for position in positions:
            market = identifier(position.get("ticker"))
            remote_qty[market] = remote_qty.get(market, Decimal("0")) + abs(number(position.get("position_fp"), signed=True))
        for order in resting:
            market = identifier(order.get("ticker"))
            order_id = identifier(order.get("order_id"))
            prior_market, prior_qty = local_remaining.get(order_id, (market, Decimal("0")))
            if prior_market != market:
                raise ExecutionError("Resting order identity differs from the journal")
            local_remaining[order_id] = (market, max(prior_qty, number(order.get("remaining_count_fp"))))
        for market, qty in local_remaining.values():
            local_qty[market] = local_qty.get(market, Decimal("0")) + qty
        markets = local_qty.keys() | remote_qty.keys()
        # Deliberately double-count known fills that may already appear in the
        # asynchronous position snapshot, rather than assuming those reads agree.
        conservative = {market: local_qty.get(market, Decimal("0")) + remote_qty.get(market, Decimal("0")) for market in markets}
        if conservative.get(ticker, Decimal("0")) + quantity > limits.max_market_contracts:
            raise ExecutionError("Demo market contract limit exceeded")
        if (sum(conservative.values(), Decimal("0")) + quantity) * Decimal("1.10") > limits.max_total_risk_dollars:
            raise ExecutionError("Demo total risk limit exceeded")

    def place(self, ticker: str, side: str, quantity: int, price: Decimal, *, post_only: bool = True,
              valid_until: float | None = None) -> dict:
        ticker = identifier(ticker)
        if side not in {"yes", "no"} or type(quantity) is not int or not 1 <= quantity <= self.limits.max_order_contracts:
            raise ExecutionError("Invalid demo side or quantity; default order size is capped at one contract")
        if not isinstance(price, Decimal) or not price.is_finite() or not 0 < price < 1 or price * 10000 != (price * 10000).to_integral_value():
            raise ExecutionError("Demo price must be between 0 and 1 with at most four decimal places")
        if type(post_only) is not bool:
            raise ExecutionError("Invalid post-only setting")
        if valid_until is not None and (not isinstance(valid_until, (int, float)) or not math.isfinite(valid_until)):
            raise ExecutionError("Invalid signal expiry")
        with self._locked() as db:
            if (self.state_dir / "STOP").exists():
                raise ExecutionError("Demo emergency stop is active")
            had_uncertain_submission = any(row["state"] in {"submit_pending", "unknown", "cancel_pending"}
                                           for row in self._rows(db))
            self._reconcile(db)
            if had_uncertain_submission:
                raise ExecutionError("A prior order needed reconciliation; inspect demo-status before submitting a new intent")
            self._check_risk(db, ticker, quantity, price)
            market = self.client.market(ticker)
            if market.get("ticker") != ticker or market.get("status") not in {"active", "open"}:
                raise ExecutionError("Demo market is not active")
            if number(market.get("notional_value_dollars")) != 1:
                raise ExecutionError("Only standard $1 demo contracts are supported")
            try:
                close = timestamp(market.get("close_time")).timestamp()
            except ModelError:
                raise ExecutionError("Missing or invalid demo market close time") from None
            now = time.time()
            if close - now <= 5:
                raise ExecutionError("Demo market is closed or too close to closing")
            yes_price = price if side == "yes" else 1 - price
            ranges = market.get("price_ranges")
            if ranges:
                on_grid = any(number(r.get("start")) <= yes_price <= number(r.get("end"))
                              and number(r.get("step")) > 0
                              and (yes_price - number(r.get("start"))) % number(r.get("step")) == 0 for r in ranges)
            else:
                on_grid = yes_price % Decimal("0.01") == 0
            if not on_grid:
                raise ExecutionError("Demo price does not match the market tick grid")
            client_id = "kq-" + uuid4().hex
            payload = {"ticker": ticker, "client_order_id": client_id,
                       "side": "bid" if side == "yes" else "ask", "count": f"{quantity}.00",
                       "price": format(yes_price, ".4f"), "subaccount": 0, "exchange_index": -1,
                       "time_in_force": "good_till_canceled" if post_only else "immediate_or_cancel",
                       "self_trade_prevention_type": "taker_at_cross", "cancel_order_on_pause": True,
                       "post_only": post_only}
            if post_only:
                payload["expiration_time"] = min(int(now) + self.limits.order_ttl_seconds, int(close) - 1)
            db.execute("INSERT INTO orders (client_id,ticker,side,quantity,price,reserved,created,state,remaining) VALUES (?,?,?,?,?,?,?,?,?)",
                       (client_id, ticker, side, quantity, str(price), str(Decimal(quantity) * Decimal("1.10")), now, "submit_pending", str(quantity)))
            if (self.state_dir / "STOP").exists() or (valid_until is not None and time.time() >= valid_until):
                db.execute("UPDATE orders SET state='rejected',remaining='0' WHERE client_id=?", (client_id,))
                raise ExecutionError("Demo stop is active or the signal expired during preflight")
            try:
                response = self.client.create(payload)
                order_id = identifier(response.get("order_id"))
                filled, remaining = number(response.get("fill_count")), number(response.get("remaining_count"))
                if response.get("client_order_id", client_id) != client_id or filled + remaining > quantity:
                    raise ExecutionError("Invalid demo create acknowledgement", uncertain=True)
                if not post_only and remaining:
                    raise ExecutionError("IOC acknowledgement unexpectedly has remaining quantity", uncertain=True)
                if post_only and filled:
                    raise ExecutionError("Post-only acknowledgement unexpectedly reports an immediate fill", uncertain=True)
            except ExecutionError as exc:
                # Any invalid success acknowledgement is uncertain, even if the
                # parser itself raised a non-network validation exception.
                uncertain = exc.uncertain or "response" in locals()
                state = "unknown" if uncertain else "rejected"
                db.execute("UPDATE orders SET state=?,remaining=? WHERE client_id=?",
                           (state, str(quantity) if uncertain else "0", client_id))
                raise ExecutionError(f"Demo submit {state}; client order ID {client_id}. Reconcile before retrying.", uncertain=uncertain) from None
            state = "open" if remaining else ("executed" if filled else "canceled")
            db.execute("UPDATE orders SET order_id=?,state=?,filled=?,remaining=? WHERE client_id=?",
                       (order_id, state, str(filled), str(remaining), client_id))
            return {"client_order_id": client_id, "order_id": order_id, "state": state,
                    "filled": str(filled), "remaining": str(remaining), "demo": True}

    def _cancel(self, db, local: dict) -> dict:
        if not local["order_id"]:
            raise ExecutionError("Unknown broker order ID; reconcile the uncertain submission first")
        db.execute("UPDATE orders SET state='cancel_pending' WHERE client_id=?", (local["client_id"],))
        response = self.client.cancel(local["order_id"], local["ticker"])
        if response.get("order_id") != local["order_id"] or number(response.get("reduced_by")) > local["quantity"]:
            raise ExecutionError("Invalid cancel acknowledgement; reconciliation is required", uncertain=True)
        # Cancel acknowledgement does not reveal fills during the cancel race.
        return {"order_id": local["order_id"], "state": "cancel_pending", "reduced_by": response["reduced_by"]}

    def cancel(self, order_id: str) -> dict:
        identifier(order_id)
        with self._locked() as db:
            local = db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if not local:
                raise ExecutionError("Refusing to cancel an order not owned by this journal")
            if local["state"] in {"canceled", "executed", "rejected"}:
                return {"order_id": order_id, "state": local["state"], "already_terminal": True}
            return self._cancel(db, dict(local))

    def cancel_all(self) -> dict:
        with self._locked() as db:
            # Cancellation must remain usable when fill/position reads fail.
            rows = self._rows(db)
            canceled, failed = [], []
            for row in rows:
                if row["state"] in {"open", "cancel_pending", "unknown", "submit_pending"} and row["order_id"]:
                    try:
                        canceled.append(self._cancel(db, row))
                    except ExecutionError:
                        failed.append(row["order_id"])
            return {"cancellations": canceled, "failed_order_ids": failed,
                    "unresolved_submissions": sum(row["state"] in {"unknown", "submit_pending"} and not row["order_id"] for row in rows)}
