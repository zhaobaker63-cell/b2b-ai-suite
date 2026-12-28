"""
QQ / TIM Message Content Decoder.
Unpacks TLV binary records in Msg3.0.db into clean human-readable text.
"""
from __future__ import annotations

import struct
from typing import Tuple, List, Dict, Any


def decode_qq_msg_content(msg_bytes: bytes) -> str:
    """Decodes raw binary msgContent blob from TIM Msg3.0.db into plain text."""
    if not msg_bytes or len(msg_bytes) < 24:
        return ""

    try:
        # Check MSG header
        if not msg_bytes.startswith(b"MSG"):
            return ""

        # Skip header (24 bytes: 8 bytes MSG prefix + 16 bytes font metadata)
        offset = 24
        if offset + 2 > len(msg_bytes):
            return ""

        # Font name length (2 bytes little-endian)
        font_len = struct.unpack("<H", msg_bytes[offset:offset+2])[0]
        offset += 2 + font_len + 2  # skip font name and separator

        text_parts = []
        while offset + 3 <= len(msg_bytes):
            tag = msg_bytes[offset]
            length = struct.unpack("<H", msg_bytes[offset+1:offset+3])[0]
            offset += 3

            if offset + length > len(msg_bytes):
                break

            payload = msg_bytes[offset:offset+length]
            offset += length

            if tag == 0x01:  # Plain text segment
                try:
                    # Usually UTF-8 or GBK encoded
                    text = payload.decode("utf-8", errors="replace")
                except Exception:
                    text = payload.decode("gbk", errors="replace")
                text_parts.append(text)
            elif tag == 0x03:  # Image segment
                text_parts.append("[图片]")
            elif tag == 0x06:  # File / Link
                text_parts.append("[文件/链接]")

        return "".join(text_parts).strip()
    except Exception:
        return ""
