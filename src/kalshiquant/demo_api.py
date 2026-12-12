"""Demo-only authenticated transport. Never follows redirects or retries writes."""

from __future__ import annotations

import base64
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import ssl
import stat
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener


DEMO_URLS = frozenset({
    "https://external-api.demo.kalshi.co/trade-api/v2",
    "https://demo-api.kalshi.co/trade-api/v2",
})
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


class ExecutionError(ValueError):
    """Sanitized execution failure, with explicit uncertainty after a write."""

    def __init__(self, message: str, *, uncertain: bool = False, status: int | None = None):
        super().__init__(message)
        self.uncertain = uncertain
        self.status = status


def identifier(value: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ExecutionError("Invalid ticker, key ID, or order identifier")
    return value


def validate_demo_url(base_url: str) -> str:
    if base_url not in DEMO_URLS:
        raise ExecutionError("Authenticated execution requires an exact approved HTTPS demo endpoint")
    return base_url


class RequestSigner:
    def __init__(self, key_id: str, private_key):
        self._key_id = identifier(key_id)
        self._private_key = private_key

    @property
    def identity(self) -> str:
        return hashlib.sha256(self._key_id.encode()).hexdigest()

    @classmethod
    def from_file(cls, key_id: str, path: Path) -> "RequestSigner":
        try:
            from cryptography.exceptions import UnsupportedAlgorithm
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
        except ImportError:
            raise ExecutionError("Install the execution extra: python -m pip install -e '.[execution]'") from None
        identifier(key_id)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ExecutionError("Private key must be an owned regular file with permissions 0600 or stricter")
                pem = handle.read(65_537)
                if len(pem) > 65_536:
                    raise ExecutionError("Private key file is too large")
            key = serialization.load_pem_private_key(pem, password=None)
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm) as exc:
            if isinstance(exc, ExecutionError):
                raise
            raise ExecutionError("Cannot load the private key; check its path, permissions, and unencrypted PEM format") from None
        if not isinstance(key, (Ed25519PrivateKey, RSAPrivateKey)):
            raise ExecutionError("Only RSA and Ed25519 API keys are supported")
        if isinstance(key, RSAPrivateKey) and key.key_size < 2048:
            raise ExecutionError("RSA API keys must contain at least 2048 bits")
        return cls(key_id, key)

    def headers(self, method: str, path: str) -> dict[str, str]:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        stamp = str(time.time_ns() // 1_000_000)
        message = (stamp + method.upper() + path.split("?", 1)[0]).encode()
        if isinstance(self._private_key, Ed25519PrivateKey):
            signature = self._private_key.sign(message)
        else:
            signature = self._private_key.sign(message, padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self._key_id, "KALSHI-ACCESS-TIMESTAMP": stamp,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii")}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DemoClient:
    def __init__(self, base_url: str, signer: RequestSigner):
        self.base_url = validate_demo_url(base_url)
        self.identity = hashlib.sha256((base_url + signer.identity).encode()).hexdigest()
        self._signer = signer
        # Signed requests bypass environment proxies and cannot forward auth headers
        # to a redirect target. The standard verified TLS context remains enabled.
        self._opener = build_opener(ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=ssl.create_default_context()))

    def _request(self, method: str, path: str, *, params: dict | None = None, payload: dict | None = None) -> dict:
        allowed = (
            method == "GET" and re.fullmatch(r"/portfolio/(balance|positions|fills|orders(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)?)", path)
            or method == "GET" and re.fullmatch(r"/markets/[A-Za-z0-9][A-Za-z0-9_.-]*", path)
            or method == "POST" and path == "/portfolio/events/orders"
            or method == "DELETE" and re.fullmatch(r"/portfolio/events/orders/[A-Za-z0-9][A-Za-z0-9_.-]*", path)
        )
        if not allowed:
            raise ExecutionError("Authenticated route is outside the demo adapter allowlist")
        validate_demo_url(self.base_url)
        full_path = "/trade-api/v2" + path
        url = self.base_url + path + ("?" + urlencode(params) if params else "")
        data = json.dumps(payload, allow_nan=False).encode() if payload is not None else None
        headers = {"Accept": "application/json", "Content-Type": "application/json", **self._signer.headers(method, full_path)}
        request = Request(url, headers=headers, data=data, method=method)
        mutation = method != "GET"
        try:
            with self._opener.open(request, timeout=10) as response:
                raw = response.read(1_000_001)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            uncertain = mutation and status not in {400, 401, 403, 404, 422}
            raise ExecutionError(f"Demo API returned HTTP {status}; no automatic retry was made", uncertain=uncertain, status=status) from None
        except (URLError, TimeoutError, OSError, HTTPException):
            raise ExecutionError("Demo API connection failed; check TLS trust and connectivity", uncertain=mutation) from None
        try:
            if len(raw) > 1_000_000:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise ExecutionError("Invalid demo API response", uncertain=mutation) from None
        return result

    def _pages(self, path: str, field: str, **filters) -> list[dict]:
        rows = []
        seen = set()
        cursor = ""
        for _ in range(50):
            result = self._request("GET", path, params={"subaccount": 0, "limit": 200, **filters, **({"cursor": cursor} if cursor else {})})
            page = result.get(field)
            cursor = result.get("cursor")
            if not isinstance(page, list) or not all(isinstance(row, dict) for row in page) or not isinstance(cursor, str):
                raise ExecutionError("Invalid paginated demo response; refusing partial account state")
            rows.extend(page)
            if not cursor:
                return rows
            if cursor in seen:
                raise ExecutionError("Repeated demo pagination cursor; refusing partial account state")
            seen.add(cursor)
        raise ExecutionError("Demo pagination limit exceeded; refusing partial account state")

    def balance(self) -> dict:
        return self._request("GET", "/portfolio/balance", params={"subaccount": 0})

    def positions(self) -> list[dict]:
        return self._pages("/portfolio/positions", "market_positions", count_filter="position")

    def orders(self, *, status: str | None = None) -> list[dict]:
        return self._pages("/portfolio/orders", "orders", **({"status": status} if status else {}))

    def fills(self, order_id: str) -> list[dict]:
        return self._pages("/portfolio/fills", "fills", order_id=identifier(order_id))

    def order(self, order_id: str) -> dict:
        result = self._request("GET", "/portfolio/orders/" + identifier(order_id))
        if not isinstance(result.get("order"), dict):
            raise ExecutionError("Invalid demo order response")
        return result["order"]

    def market(self, ticker: str) -> dict:
        result = self._request("GET", "/markets/" + identifier(ticker))
        if not isinstance(result.get("market"), dict):
            raise ExecutionError("Invalid demo market response")
        return result["market"]

    def create(self, payload: dict) -> dict:
        return self._request("POST", "/portfolio/events/orders", payload=payload)

    def cancel(self, order_id: str, ticker: str) -> dict:
        return self._request("DELETE", "/portfolio/events/orders/" + identifier(order_id),
                             params={"subaccount": 0, "market_ticker": identifier(ticker), "exchange_index": -1})
