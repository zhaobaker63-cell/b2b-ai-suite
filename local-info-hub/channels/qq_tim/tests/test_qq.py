"""QQ / TIM channel self-test (non-intrusive)."""
from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from channels.qq_tim import QQProvider
from channels.qq_tim.crypto import xxtea_decrypt_page
from channels.qq_tim.parser import decode_qq_msg_content


def _build_msg_blob(text: str) -> bytes:
    """Builds a minimal TIM Msg3.0 blob with one plain-text TLV segment."""
    font = b"ab"
    out = b"MSG" + b"\x00" * 21  # 24-byte header
    out += struct.pack("<H", len(font)) + font + b"\x00\x00"
    payload = text.encode("utf-8")
    out += bytes([0x01]) + struct.pack("<H", len(payload)) + payload
    return out


class TestQQChannel(unittest.TestCase):
    def test_platform_name(self):
        self.assertEqual(QQProvider().platform_name, "qq")

    def test_is_running_returns_bool(self):
        self.assertIsInstance(QQProvider().is_running(), bool)

    def test_list_accounts_is_list(self):
        self.assertIsInstance(QQProvider().list_accounts(), list)

    def test_decode_text_message(self):
        self.assertEqual(decode_qq_msg_content(_build_msg_blob("报价已发")), "报价已发")

    def test_decode_rejects_garbage(self):
        self.assertEqual(decode_qq_msg_content(b"not-a-msg"), "")

    def test_xxtea_short_page_passthrough(self):
        data = b"\x01\x02\x03\x04"
        self.assertEqual(xxtea_decrypt_page(data, (0, 0, 0, 0)), data)

    def test_xxtea_keeps_length(self):
        data = bytes(range(256)) * 32  # 8192 bytes
        out = xxtea_decrypt_page(data, (1, 2, 3, 4))
        self.assertEqual(len(out), len(data))


if __name__ == "__main__":
    unittest.main(verbosity=2)
