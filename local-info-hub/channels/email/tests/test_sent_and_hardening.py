"""Tests for dynamic \\Sent discovery, universal IMAP host validation, and hardening."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mailbox_mcp.config import ConfigError, load_config
from mailbox_mcp.imap_reader import MailError, MailReader, _decode_imap_utf7, _encode_imap_utf7
from mailbox_mcp.setup_gui import guess_imap_host


class TestSentAndHardening(unittest.TestCase):
    def _write_cfg(self, path: Path, **overrides):
        data = {
            "mailbox": "user@example.com",
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "allowed_folders": ["INBOX", "已发送"],
        }
        data.update(overrides)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_universal_imap_hosts_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            for host in ("imap.gmail.com", "outlook.office365.com", "imap.exmail.qq.com", "imap.qiye.163.com", "mail.company.com"):
                self._write_cfg(cfg, imap_host=host)
                self.assertEqual(load_config(cfg)["imap_host"], host)

    def test_malformed_imap_host_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            for bad in ("https://imap.gmail.com", "imap.gmail.com/path", "bad host", "singlelabel"):
                self._write_cfg(cfg, imap_host=bad)
                with self.assertRaises(ConfigError):
                    load_config(cfg)

    def test_modified_utf7_roundtrip(self):
        for name in ("已发送", "INBOX", "客户&合作", "Sent Items"):
            self.assertEqual(_decode_imap_utf7(_encode_imap_utf7(name)), name)

    def test_dynamic_sent_folder_non_163(self):
        cases = [
            (b'(\\HasNoChildren \\Sent) "/" "Sent Items"', "Sent Items", '"Sent Items"'),
            (b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"', "[Gmail]/Sent Mail", '"[Gmail]/Sent Mail"'),
            (b'(\\HasNoChildren \\Sent) "/" "Sent"', "Sent", "Sent"),
            (b'(\\HasNoChildren) "/" "Sent Messages"', "Sent Messages", '"Sent Messages"'),
            (b'(\\HasNoChildren \\Sent) "/" "&XfJT0ZAB-"', "&XfJT0ZAB-", "&XfJT0ZAB-"),
        ]
        for list_entry, expected_real, expected_arg in cases:
            reader = MailReader({
                "mailbox": "user@example.com",
                "imap_host": "outlook.office365.com",
                "imap_port": 993,
                "allowed_folders": ["INBOX", "已发送"],
                "max_message_bytes": 1024,
                "max_body_chars": 8000,
                "date_window_months": 24,
            }, lambda: "secret")
            conn = MagicMock()
            conn.list.return_value = ("OK", [b'(\\HasNoChildren) "/" "INBOX"', list_entry])
            conn.select.return_value = ("OK", [b"5"])
            conn.is_readonly = True
            self.assertEqual(reader._select_readonly(conn, "已发送"), expected_real)
            conn.select.assert_called_once_with(expected_arg, readonly=True)

    def test_guess_imap_host_universal(self):
        self.assertEqual(guess_imap_host("a@gmail.com"), "imap.gmail.com")
        self.assertEqual(guess_imap_host("a@outlook.com"), "outlook.office365.com")
        self.assertEqual(guess_imap_host("a@exmail.qq.com"), "imap.exmail.qq.com")
        self.assertEqual(guess_imap_host("a@customcorp.co"), "imap.customcorp.co")

    def test_non_ascii_query_fails_explicitly(self):
        reader = MailReader({
            "mailbox": "user@example.com",
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "allowed_folders": ["INBOX"],
            "max_message_bytes": 1024,
            "max_body_chars": 8000,
            "date_window_months": 24,
        }, lambda: "secret")
        with self.assertRaises(MailError):
            reader.search_messages("INBOX", query="客户报价")


if __name__ == "__main__":
    unittest.main(verbosity=2)
