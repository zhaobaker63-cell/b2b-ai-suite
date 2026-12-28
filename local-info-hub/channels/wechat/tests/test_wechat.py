"""WeChat channel self-test (non-intrusive; prints no private content)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from channels.wechat import WeChatProvider
from channels.wechat.parser import format_message


class TestWeChatChannel(unittest.TestCase):
    def test_platform_name(self):
        self.assertEqual(WeChatProvider().platform_name, "wechat")

    def test_is_running_returns_bool(self):
        self.assertIsInstance(WeChatProvider().is_running(), bool)

    def test_list_accounts_is_list(self):
        self.assertIsInstance(WeChatProvider().list_accounts(), list)

    def test_parse_plain_text(self):
        mtype, text, extra = format_message(1, "hello world")
        self.assertEqual((mtype, text), ("text", "hello world"))
        self.assertEqual(extra, {})

    def test_parse_image(self):
        mtype, text, _ = format_message(3, "")
        self.assertEqual((mtype, text), ("image", "[图片]"))

    def test_parse_file_appmsg(self):
        xml = (
            "<msg><appmsg><type>6</type><title>报价单.pdf</title>"
            "<fileext>pdf</fileext><totallen>2048</totallen></appmsg></msg>"
        )
        mtype, text, extra = format_message(49, xml)
        self.assertEqual(mtype, "file")
        self.assertIn("报价单.pdf", text)
        self.assertEqual(extra.get("file_name"), "报价单.pdf")
        self.assertEqual(extra.get("file_size"), 2048)


if __name__ == "__main__":
    unittest.main(verbosity=2)
