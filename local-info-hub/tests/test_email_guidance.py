"""Email channel guidance test: unconfigured mailbox must return operator instructions."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from channels.email.adapter import EmailChannel, setup_guidance


class TestEmailGuidance(unittest.TestCase):
    def test_missing_config_returns_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            ch = EmailChannel(config_path=Path(tmp) / "missing.json")
            res = ch.call("mail_list_folders", {})
        self.assertEqual(res.get("status"), "not_configured")
        self.assertEqual(res.get("channel"), "email")
        self.assertIn("operator_actions", res)
        self.assertTrue(any("setup" in s for s in res["operator_actions"]))

    def test_status_not_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            ch = EmailChannel(config_path=Path(tmp) / "missing.json")
            st = ch.status()
        self.assertFalse(st.get("configured"))
        self.assertEqual(st.get("status"), "not_configured")

    def test_guidance_contains_docs(self):
        g = setup_guidance("unit-test")
        self.assertEqual(g["status"], "not_configured")
        self.assertIn("docs", g)


if __name__ == "__main__":
    unittest.main(verbosity=2)
