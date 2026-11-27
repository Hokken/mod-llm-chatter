"""The bridge keeps the SDKs' per-request HTTP logging out of its log."""

import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import llm_chatter_bridge  # noqa: E402,F401 - configures logging on import


class SdkLogSuppressionTests(unittest.TestCase):
    def test_sdk_loggers_only_pass_warnings(self):
        for name in ("httpx", "httpx2", "openai", "anthropic"):
            with self.subTest(logger=name):
                sdk_logger = logging.getLogger(name)
                self.assertEqual(sdk_logger.level, logging.WARNING)
                self.assertFalse(sdk_logger.isEnabledFor(logging.INFO))
                self.assertTrue(sdk_logger.isEnabledFor(logging.WARNING))


if __name__ == '__main__':
    unittest.main()
