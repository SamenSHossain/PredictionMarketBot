"""Runtime configuration for local KalshiQuant processes."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shlex


class ConfigError(ValueError):
    """Raised when runtime configuration is missing or invalid."""


VALID_ENVS = {"sandbox", "production"}
VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def load_env_file(path: Path = Path(".env")) -> None:
    """Load literal KEY=value settings without overriding the process environment.

    Supports shell-style quotes and comments, but never expands variables or
    executes commands. A missing default file is fine for environment-only use.
    """
    if not path.exists():
        return
    pending: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, raw = line.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f"Invalid environment assignment on line {number}")
        try:
            values = shlex.split(raw, comments=True)
        except ValueError:
            raise ConfigError(f"Invalid environment quoting on line {number}") from None
        if len(values) > 1:
            raise ConfigError(f"Quote environment values containing spaces on line {number}")
        pending[key] = values[0] if values else ""
    for key, value in pending.items():
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Settings:
    """Validated process settings.

    Research settings can omit credentials. Authenticated demo commands validate
    the environment, destination, and local key separately before execution.
    """

    env: str
    log_level: str
    data_dir: Path
    kalshi_rest_base_url: str
    kalshi_ws_base_url: str
    kalshi_api_key_id: str | None = field(default=None, repr=False)
    kalshi_private_key_path: Path | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        env = _get("KQ_ENV", "sandbox").lower()
        if env not in VALID_ENVS:
            raise ConfigError(f"KQ_ENV must be one of {sorted(VALID_ENVS)}")

        log_level = _get("KQ_LOG_LEVEL", "INFO").upper()
        if log_level not in VALID_LOG_LEVELS:
            raise ConfigError(f"KQ_LOG_LEVEL must be one of {sorted(VALID_LOG_LEVELS)}")

        data_dir = Path(_get("KQ_DATA_DIR", "./data")).expanduser()
        rest_url = _get("KALSHI_REST_BASE_URL", _default_rest_url(env))
        ws_url = _get("KALSHI_WS_BASE_URL", _default_ws_url(env))

        api_key_id = _empty_to_none(os.environ.get("KALSHI_API_KEY_ID"))
        private_key_raw = _empty_to_none(os.environ.get("KALSHI_PRIVATE_KEY_PATH"))
        private_key_path = Path(private_key_raw).expanduser() if private_key_raw else None

        settings = cls(
            env=env,
            log_level=log_level,
            data_dir=data_dir,
            kalshi_rest_base_url=rest_url,
            kalshi_ws_base_url=ws_url,
            kalshi_api_key_id=api_key_id,
            kalshi_private_key_path=private_key_path,
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        _require_url("KALSHI_REST_BASE_URL", self.kalshi_rest_base_url, ("http://", "https://"))
        _require_url("KALSHI_WS_BASE_URL", self.kalshi_ws_base_url, ("ws://", "wss://"))

        if self.env == "production" and "demo" in self.kalshi_rest_base_url:
            raise ConfigError("production config cannot use a demo Kalshi REST URL")
        if self.env == "production" and "demo" in self.kalshi_ws_base_url:
            raise ConfigError("production config cannot use a demo Kalshi WebSocket URL")

        if self.kalshi_api_key_id and not self.kalshi_private_key_path:
            raise ConfigError("KALSHI_PRIVATE_KEY_PATH is required when KALSHI_API_KEY_ID is set")
        if self.kalshi_private_key_path and not self.kalshi_api_key_id:
            raise ConfigError("KALSHI_API_KEY_ID is required when KALSHI_PRIVATE_KEY_PATH is set")


def _default_rest_url(env: str) -> str:
    if env == "production":
        return "https://external-api.kalshi.com/trade-api/v2"
    return "https://external-api.demo.kalshi.co/trade-api/v2"


def _default_ws_url(env: str) -> str:
    if env == "production":
        return "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
    return "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"


def _get(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _empty_to_none(value: str | None) -> str | None:
    if value is None or value.strip() == "":
        return None
    return value.strip()


def _require_url(name: str, value: str, prefixes: tuple[str, ...]) -> None:
    if not value.startswith(prefixes):
        raise ConfigError(f"{name} must start with one of {prefixes}")

