"""
DingTalk message payload parser.
Normalizes DingTalk content JSON / contentType codes into hub message types.
"""
from __future__ import annotations

import json
from typing import Optional, Tuple


def parse_dingtalk_content(content_type: int, content_str: str) -> Tuple[str, str, Optional[str]]:
    """
    Returns (message_type, parsed_text, media_name).
    content_type: DingTalk contentType code (3=image, 4=video, 5=file, ...).
    """
    parsed_text = content_str
    msg_type = "text"
    media_name = None

    if content_str.startswith("{") and content_str.endswith("}"):
        try:
            c_json = json.loads(content_str)
            if "text" in c_json:
                parsed_text = c_json["text"]
            elif "attachments" in c_json and c_json["attachments"]:
                att = c_json["attachments"][0]
                if "fileName" in att:
                    media_name = att.get("fileName")
                    parsed_text = f"[钉钉文件] {media_name}"
                    msg_type = "file"
                elif "extension" in att:
                    ext_json = json.loads(att["extension"])
                    if "markdown" in ext_json:
                        parsed_text = ext_json["markdown"].get("text", "")
        except Exception:
            pass

    if content_type == 3:
        msg_type = "image"
        parsed_text = "[钉钉图片]"
    elif content_type == 4:
        msg_type = "video"
        parsed_text = "[钉钉视频]"
    elif content_type == 5:
        msg_type = "file"
        parsed_text = f"[钉钉文件] {media_name or ''}"

    return msg_type, parsed_text, media_name
