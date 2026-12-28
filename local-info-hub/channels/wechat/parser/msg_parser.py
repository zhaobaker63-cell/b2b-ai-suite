"""
Message parsing and normalization engine.
Transforms raw WeChat 4.x rows and XML payloads into structured, human-readable records.
"""
from __future__ import annotations

import re
import html
from typing import Optional, Dict, Any, Tuple

try:
    import zstandard as zstd
    _zstd_dc = zstd.ZstdDecompressor()
except ImportError:
    _zstd_dc = None

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def decode_content(raw: Any) -> str:
    """Decodes raw message content (handling text, binary bytes, and zstd frames)."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw

    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        if data.startswith(ZSTD_MAGIC):
            if _zstd_dc:
                try:
                    return _zstd_dc.decompress(data, max_output_size=1024 * 1024).decode("utf-8", "replace")
                except Exception:
                    pass
        return data.decode("utf-8", "replace")

    return str(raw)


def decode_xml_entities(s: str) -> str:
    return html.unescape(s)


def tag_text(xml: str, tag: str) -> Optional[str]:
    """Extracts text from an XML tag, handling CDATA and escaped entities."""
    pattern = rf"<{tag}(?:\s[^>/]*)?>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?</{tag}>"
    m = re.search(pattern, xml)
    if m:
        val = decode_xml_entities(m.group(1).strip())
        return val if val else None
    return None


def parse_appmsg_xml(xml_content: str) -> Dict[str, Any]:
    """Parses Type=49 AppMsg XML payload into structured fields."""
    result = {
        "app_type": None,
        "title": None,
        "description": None,
        "url": None,
        "quoted_text": None,
        "file_name": None,
        "file_size": 0,
        "file_ext": None,
        "md5": None,
    }
    if not xml_content or "<appmsg" not in xml_content:
        return result

    # 1. Quoted message in <refermsg>
    refer_block = re.search(r"<refermsg>([\s\S]*?)</refermsg>", xml_content)
    if refer_block:
        raw_quoted = tag_text(refer_block.group(1), "content")
        if raw_quoted and raw_quoted.lower() not in ("null", "undefined", "0"):
            result["quoted_text"] = raw_quoted
        scope = xml_content.replace(refer_block.group(0), "")
    else:
        scope = xml_content

    result["app_type"] = tag_text(scope, "type")
    result["title"] = tag_text(scope, "title")
    result["description"] = tag_text(scope, "des")
    result["url"] = tag_text(scope, "url")
    result["md5"] = tag_text(scope, "md5")

    # File attributes for type 6
    if result["app_type"] == "6":
        result["file_name"] = result["title"]
        result["file_ext"] = tag_text(scope, "fileext")
        totallen = tag_text(scope, "totallen")
        if totallen and totallen.isdigit():
            result["file_size"] = int(totallen)

    return result


def format_message(local_type: int, raw_content: str, is_group: bool = False) -> Tuple[str, str, Dict[str, Any]]:
    """
    Classifies message type and produces human-readable parsed content.
    Returns: (message_type, parsed_content, extra_metadata)
    """
    content = decode_content(raw_content).strip()
    extra_info: Dict[str, Any] = {}

    # Extract group chat sender prefix (e.g. "wxid_xxx:\nMessage...")
    if is_group and "\n" in content:
        first_line, rest = content.split("\n", 1)
        if re.match(r"^[\w\-@]+:$", first_line.strip()):
            extra_info["prefix_sender"] = first_line.strip()[:-1]
            content = rest.strip()

    base_type = int(local_type or 0) & 0xFFFFFFFF
    sub_type = int(local_type or 0) >> 32

    # 1. Plain text
    if base_type == 1:
        return "text", content, extra_info

    # 2. Image
    if base_type == 3:
        return "image", "[图片]", extra_info

    # 3. Voice
    if base_type == 34:
        return "voice", "[语音]", extra_info

    # 4. Contact Card
    if base_type == 42:
        card_nick = tag_text(content, "nickname") or "[个人名片]"
        return "card", f"[名片] {card_nick}", extra_info

    # 5. Video
    if base_type == 43:
        return "video", "[视频]", extra_info

    # 6. Emoji / Sticker
    if base_type == 47:
        return "emoji", "[表情]", extra_info

    # 7. Location
    if base_type == 48:
        loc_label = tag_text(content, "location") or "[位置]"
        return "location", f"[位置] {loc_label}", extra_info

    # 8. AppMsg (Base Type 49)
    if base_type == 49:
        app_info = parse_appmsg_xml(content)
        app_type = app_info.get("app_type") or (str(sub_type) if sub_type > 0 else None)
        extra_info.update(app_info)

        title = app_info.get("title") or ""
        des = app_info.get("description") or ""

        if app_type == "5":  # Link / Article
            parsed = f"[链接] {title}" if title else "[链接]"
            if des:
                parsed += f"\n{des}"
            return "link", parsed, extra_info

        if app_type == "6":  # File attachment
            file_name = app_info.get("file_name") or title or "未命名文件"
            return "file", f"[文件] {file_name}", extra_info

        if app_type == "19":  # Forwarded chat history
            return "card", f"[合并转发的聊天记录] {title}", extra_info

        if app_type == "57":  # Quoted reply
            quoted = app_info.get("quoted_text") or ""
            if title and quoted:
                return "quote", f"[引用] {title} ｜ 引：{quoted[:120]}", extra_info
            elif title:
                return "quote", f"[引用] {title}", extra_info
            return "quote", f"[引用] {quoted[:120]}", extra_info

        if app_type in ("2000", "2001"):  # Transfer / Red packet
            label = "转账" if app_type == "2000" else "红包"
            return "card", f"[{label}] {title or des}", extra_info

        # Other AppMsg
        parsed = f"[卡片] {title}" if title else "[卡片/应用消息]"
        if des:
            parsed += f" - {des}"
        return "card", parsed, extra_info

    # 9. System notifications
    if base_type in (10000, 10002):
        clean_sys = re.sub(r"<[^>]+>", "", content)
        return "system", f"[系统通知] {clean_sys}", extra_info

    # Fallback
    preview = content[:100] if content else f"[其他消息 类型={local_type}]"
    return "other", preview, extra_info
