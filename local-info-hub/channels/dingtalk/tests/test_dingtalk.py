"""DingTalk channel self-test (non-intrusive)."""
from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from channels.dingtalk import DingTalkProvider
from channels.dingtalk.crypto import PAGE_SIZE, DingTalkDecryptor
from channels.dingtalk.parser import parse_dingtalk_content


class TestDingTalkChannel(unittest.TestCase):
    def test_platform_name(self):
        self.assertEqual(DingTalkProvider().platform_name, "dingtalk")

    def test_derive_v2_key(self):
        uid = "557223185"
        expected = hashlib.md5(uid.encode()).hexdigest()[:16].encode("ascii")
        self.assertEqual(DingTalkDecryptor.derive_v2_key(uid), expected)
        self.assertEqual(len(expected), 16)

    def test_decrypt_roundtrip(self):
        uid = "123456"
        key = DingTalkDecryptor.derive_v2_key(uid)
        plain = (b"SQLite format 3\x00" + bytes(range(256)) * 32)[: PAGE_SIZE * 2]
        cipher = Cipher(algorithms.AES(key), modes.ECB())
        enc = cipher.encryptor()
        encrypted = enc.update(plain) + enc.finalize()
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "dingtalk.db"
            src.write_bytes(encrypted)
            out = DingTalkDecryptor.decrypt_database(src, uid)
            try:
                self.assertEqual(out.read_bytes(), plain)
            finally:
                out.unlink(missing_ok=True)

    def test_parser_text_json(self):
        mtype, text, media = parse_dingtalk_content(1, '{"text": "你好"}')
        self.assertEqual((mtype, text, media), ("text", "你好", None))

    def test_parser_file_attachment(self):
        payload = '{"attachments": [{"fileName": "合同.docx"}]}'
        mtype, text, media = parse_dingtalk_content(1, payload)
        self.assertEqual(mtype, "file")
        self.assertEqual(media, "合同.docx")
        self.assertIn("合同.docx", text)

    def test_parser_content_types(self):
        self.assertEqual(parse_dingtalk_content(3, "")[0], "image")
        self.assertEqual(parse_dingtalk_content(4, "")[0], "video")
        self.assertEqual(parse_dingtalk_content(5, "")[0], "file")


if __name__ == "__main__":
    unittest.main(verbosity=2)
