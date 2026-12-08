import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from kalshiquant.config import ConfigError, load_env_file
from kalshiquant.logging import JsonFormatter


class EnvironmentFileTests(TestCase):
    def test_quotes_comments_precedence_and_literal_commands(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"KQ_ENV": "production"}, clear=True):
            path = Path(directory) / ".env"
            path.write_text('KQ_ENV=sandbox\nKQ_DATA_DIR="./market data" # comment\nEMPTY=\nLITERAL=\'$(touch nope)\'\n')
            load_env_file(path)
            self.assertEqual(os.environ["KQ_ENV"], "production")
            self.assertEqual(os.environ["KQ_DATA_DIR"], "./market data")
            self.assertEqual(os.environ["EMPTY"], "")
            self.assertEqual(os.environ["LITERAL"], "$(touch nope)")

    def test_malformed_file_does_not_partially_load_or_expose_values(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / ".env"
            path.write_text('FIRST=value\nSECRET="sensitive\n')
            with self.assertRaises(ConfigError) as caught:
                load_env_file(path)
            self.assertNotIn("sensitive", str(caught.exception))
            self.assertNotIn("FIRST", os.environ)

    def test_missing_file_is_optional(self):
        with TemporaryDirectory() as directory:
            load_env_file(Path(directory) / "missing")


class LoggingTests(TestCase):
    def test_structured_context_survives_formatting(self):
        record = logging.LogRecord("research", logging.INFO, "", 0, "loaded", (), None)
        record.context = {"env": "sandbox", "data_dir": "data"}
        payload = json.loads(JsonFormatter().format(record))
        self.assertEqual(payload["context"], record.context)
