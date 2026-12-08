from __future__ import annotations

import os
from unittest import TestCase, main
from unittest.mock import patch

from kalshiquant.config import ConfigError, Settings


CONFIG_ENV_KEYS = (
    "KQ_ENV",
    "KQ_LOG_LEVEL",
    "KQ_DATA_DIR",
    "KALSHI_REST_BASE_URL",
    "KALSHI_WS_BASE_URL",
    "KALSHI_API_KEY_ID",
    "KALSHI_PRIVATE_KEY_PATH",
)


class SettingsTests(TestCase):
    def test_defaults_to_sandbox(self) -> None:
        env = {key: value for key, value in os.environ.items() if key not in CONFIG_ENV_KEYS}
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env()

        self.assertEqual(settings.env, "sandbox")
        self.assertEqual(settings.log_level, "INFO")
        self.assertIn("external-api.demo.kalshi.co", settings.kalshi_rest_base_url)
        self.assertIn("external-api-ws.demo.kalshi.co", settings.kalshi_ws_base_url)

    def test_rejects_invalid_environment(self) -> None:
        with patch.dict(os.environ, {"KQ_ENV": "paper"}, clear=True):
            with self.assertRaises(ConfigError):
                Settings.from_env()

    def test_rejects_half_configured_auth(self) -> None:
        with patch.dict(os.environ, {"KALSHI_API_KEY_ID": "example-key-id"}, clear=True):
            with self.assertRaises(ConfigError):
                Settings.from_env()

    def test_rejects_demo_url_in_production(self) -> None:
        env = {
            "KQ_ENV": "production",
            "KALSHI_REST_BASE_URL": "https://external-api.demo.kalshi.co/trade-api/v2",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ConfigError):
                Settings.from_env()


if __name__ == "__main__":
    main()
