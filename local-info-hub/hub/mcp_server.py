"""
Local Info Hub — unified MCP server.

One endpoint for every local information channel:
  - mail_*   : enterprise mailbox (IMAP read-only, 收件箱 + 已发送)
  - im_*     : WeChat / DingTalk / QQ-TIM local warehouse (SQLite + FTS5)
  - wechat_* : backward-compatible aliases for WeChat-only callers

Transport: stdio (default), sse, streamable-http.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.mcpserver import MCPServer

from hub.paths import DB_PATH, ensure_runtime_dirs
from hub.storage.database import HubDatabase
from hub.sync_engine import MultiIMSyncEngine
from channels.email import EmailChannel

ensure_runtime_dirs()

mcp = MCPServer("local-info-hub")
storage = HubDatabase(str(DB_PATH))
sync_engine = MultiIMSyncEngine(str(DB_PATH))
email_channel = EmailChannel()


def _mail_call(name: str, args: dict) -> str:
    """Invokes the email channel and always returns a JSON string."""
    try:
        return json.dumps(email_channel.call(name, args), ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


# ==========================================
# 0. 本地信息源体检（自动发现 + 未适配指引）
# ==========================================


@mcp.tool()
def hub_get_status() -> str:
    """
    本地信息源体检：自动发现微信 / 钉钉 / QQ-TIM 的本地数据目录与客户端状态，
    返回邮箱只读授权状态，并在任一渠道未就绪时给出可执行的下一步操作指引。
    """
    from hub.doctor import collect_diagnostics

    return json.dumps(collect_diagnostics(), ensure_ascii=False)


# ==========================================
# 1. 邮箱通道工具 (Email, IMAP read-only)
# ==========================================


@mcp.tool()
def mail_list_folders() -> str:
    """列出企业邮箱中已授权的只读文件夹（如 INBOX、已发送）。"""
    return _mail_call("mail_list_folders", {})


@mcp.tool()
def mail_search(folder: str, query: str = "", limit: int = 30, cursor: Optional[int] = None) -> str:
    """
    搜索指定文件夹内的邮件，仅返回元数据列表（UID、主题、发件人、收件人、时间、大小），不含正文。
    参数:
      folder: 文件夹名称，如 'INBOX' 或 '已发送'。
      query: 可选，主题或正文关键词。
      limit: 返回条数，默认 30，最大 200。
      cursor: 可选，上一页返回的 next_cursor。
    """
    args: dict = {"folder": folder, "limit": limit}
    if query:
        args["query"] = query
    if cursor:
        args["cursor"] = int(cursor)
    return _mail_call("mail_search", args)


@mcp.tool()
def mail_get_message(folder: str, uid: int, max_chars: int = 8000) -> str:
    """
    读取单封邮件详情：标头、纯文本正文（超长自动截断）与附件元数据清单。
    参数:
      folder: 邮件所在文件夹，如 'INBOX' 或 '已发送'。
      uid: 邮件 IMAP UID。
      max_chars: 正文最大字符数，默认 8000。
    """
    return _mail_call("mail_get_message", {"folder": folder, "uid": uid, "max_chars": max_chars})


@mcp.tool()
def mail_get_attachment(folder: str, uid: int, part: int, as_base64: bool = False) -> str:
    """
    下载指定邮件的附件：默认落盘到本地临时文件并返回路径；as_base64=True 时直接返回 base64。
    参数:
      folder: 邮件所在文件夹。
      uid: 邮件 IMAP UID。
      part: 附件部件编号（来自 mail_get_message 的 attachments 列表）。
      as_base64: 是否以 base64 返回，默认 False。
    """
    return _mail_call(
        "mail_get_attachment",
        {"folder": folder, "uid": uid, "part": part, "as_base64": as_base64},
    )


@mcp.tool()
def mail_get_thread(folder: str, message_id: str, max_messages: int = 20) -> str:
    """
    按 Message-ID 聚合整条往返邮件线程，按时间升序返回。
    参数:
      folder: 起始文件夹名称。
      message_id: 目标邮件的 Message-ID，如 '<xxx@mail.com>'。
      max_messages: 最多返回消息数，默认 20。
    """
    return _mail_call(
        "mail_get_thread",
        {"folder": folder, "message_id": message_id, "max_messages": max_messages},
    )


# ==========================================
# 2. 即时通讯通道工具 (WeChat / DingTalk / QQ-TIM)
# ==========================================


@mcp.tool()
def im_search_messages(
    query: str,
    platform: str = "all",
    talker: str = "",
    limit: int = 30,
) -> str:
    """
    跨平台全局关键词全文检索（微信、钉钉、QQ/TIM）。
    参数:
      query: 必填，搜索关键词 (如 '报价', '发票', '合同', '开会')。
      platform: 可选，'all' (全部), 'wechat' (微信), 'dingtalk' (钉钉), 'qq' (QQ/TIM)。默认 'all'。
      talker: 可选，限定某个联系人或群聊。
      limit: 最大命中数量 (默认 30，最大 100)。
    """
    limit = min(max(1, limit), 100)
    res = storage.search_messages(
        query=query,
        platform=platform,
        talker=talker if talker else None,
        limit=limit,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def im_find_media(
    query: str = "",
    platform: str = "all",
    kind: str = "file",
    limit: int = 20,
) -> str:
    """
    跨平台查找聊天中收发的真实本地文件 (PDF/发票、Excel、Word 或视频)，返回绝对路径。
    参数:
      query: 可选，文件名关键词 (如 '报价单', '发票', 'spec')。
      platform: 可选，'all', 'wechat', 'dingtalk', 'qq'。
      kind: 'file' (文档表格), 'video', 'image', 'all'。
      limit: 最大返回数量 (默认 20)。
    """
    limit = min(max(1, limit), 100)
    files = storage.find_media(
        query=query,
        platform=platform,
        kind=kind,
        limit=limit,
    )
    return json.dumps({"total": len(files), "media_files": files}, ensure_ascii=False)


@mcp.tool()
def im_list_sessions(platform: str = "all", limit: int = 30) -> str:
    """
    获取最近会话与群聊列表。
    参数:
      platform: 可选，'all', 'wechat', 'dingtalk', 'qq'。
      limit: 最大会话数量 (默认 30，最大 100)。
    """
    limit = min(max(1, limit), 100)
    where_parts = []
    params: List[Any] = []
    if platform and platform != "all":
        where_parts.append("platform = ?")
        params.append(platform)

    where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    params.append(limit)

    sql = f"""
    SELECT platform, session_id, display_name, last_message_time, summary
    FROM sessions
    {where_sql}
    ORDER BY last_message_time DESC
    LIMIT ?;
    """
    with storage.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
        result = [dict(r) for r in rows]
    return json.dumps({"total": len(result), "sessions": result}, ensure_ascii=False)


@mcp.tool()
def im_list_contacts(query: str = "", platform: str = "all", limit: int = 50) -> str:
    """
    获取通讯录联系人列表 (微信好友/群聊、钉钉组织架构成员、QQ 联系人)。
    参数:
      query: 可选，按姓名、备注或工号模糊搜索。
      platform: 可选，'all', 'wechat', 'dingtalk', 'qq'。
      limit: 最大返回数量 (默认 50)。
    """
    limit = min(max(1, limit), 200)
    where_parts = []
    params: List[Any] = []
    if platform and platform != "all":
        where_parts.append("platform = ?")
        params.append(platform)
    if query:
        where_parts.append("(display_name LIKE ? OR username LIKE ? OR remark LIKE ?)")
        p = f"%{query}%"
        params.extend([p, p, p])

    where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    params.append(limit)

    sql = f"""
    SELECT platform, username, nickname, remark, display_name, contact_type
    FROM contacts
    {where_sql}
    ORDER BY display_name ASC
    LIMIT ?;
    """
    with storage.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
        result = [dict(r) for r in rows]
    return json.dumps({"total": len(result), "contacts": result}, ensure_ascii=False)


@mcp.tool()
def im_get_chat_history(
    talker: str,
    platform: str = "all",
    limit: int = 50,
    from_time: int = 0,
    to_time: int = 0,
) -> str:
    """
    查询指定联系人或群聊的历史聊天记录。
    参数:
      talker: 必填，会话 ID (微信 wxid/群号，钉钉 cid，QQ号)。
      platform: 可选，'all', 'wechat', 'dingtalk', 'qq'。
      limit: 最大消息条数 (默认 50，最大 500)。
      from_time: 可选起始时间戳 (秒)。
      to_time: 可选截止时间戳 (秒)。
    """
    limit = min(max(1, limit), 500)
    messages = storage.get_chat_history(
        talker=talker,
        platform=platform if platform != "all" else None,
        limit=limit,
        from_time=from_time if from_time > 0 else None,
        to_time=to_time if to_time > 0 else None,
    )
    return json.dumps({"talker": talker, "total": len(messages), "messages": messages}, ensure_ascii=False)


@mcp.tool()
def im_trigger_sync(platform: str = "all", force: bool = True) -> str:
    """
    立刻执行一次增量数据同步（当感觉信息不全或需要刷新最新消息时调用）。
    参数:
      platform: 'all', 'wechat', 'dingtalk', 'qq'。默认 'all'。
      force: 是否强制同步 (默认 True)。
    """
    if platform == "all":
        res = sync_engine.sync_all(force=force, trigger_type="manual")
    else:
        res = sync_engine.sync_single_platform(platform=platform, force=force, trigger_type="manual")
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def im_get_sync_status(platform: str = "all") -> str:
    """查询各渠道客户端在线状态、最后同步时间与仓库数据规模。"""
    stats = storage.get_statistics()
    running_states = {
        p: sync_engine.is_running(p) for p in ["wechat", "dingtalk", "qq"]
    }
    return json.dumps({
        "client_processes": running_states,
        "warehouse_statistics": stats,
    }, ensure_ascii=False)


# ==========================================
# 3. 向后兼容别名 (WeChat legacy callers)
# ==========================================


@mcp.tool()
def wechat_search_messages(query: str, talker: str = "", limit: int = 30) -> str:
    """[兼容接口] 检索微信聊天记录。"""
    return im_search_messages(query=query, platform="wechat", talker=talker, limit=limit)


@mcp.tool()
def wechat_find_media(query: str = "", kind: str = "file", limit: int = 20) -> str:
    """[兼容接口] 检索微信本地文件。"""
    return im_find_media(query=query, platform="wechat", kind=kind, limit=limit)


@mcp.tool()
def wechat_list_sessions(limit: int = 30) -> str:
    """[兼容接口] 获取微信最近会话。"""
    return im_list_sessions(platform="wechat", limit=limit)


@mcp.tool()
def wechat_list_contacts(query: str = "", limit: int = 50) -> str:
    """[兼容接口] 获取微信通讯录。"""
    return im_list_contacts(query=query, platform="wechat", limit=limit)


@mcp.tool()
def wechat_get_chat_history(talker: str, limit: int = 50, from_time: int = 0, to_time: int = 0) -> str:
    """[兼容接口] 查询微信历史记录。"""
    return im_get_chat_history(talker=talker, platform="wechat", limit=limit, from_time=from_time, to_time=to_time)


@mcp.tool()
def wechat_trigger_sync(force: bool = True) -> str:
    """[兼容接口] 触发微信增量更新。"""
    return im_trigger_sync(platform="wechat", force=force)


@mcp.tool()
def wechat_get_sync_status() -> str:
    """[兼容接口] 查询微信同步状态。"""
    return im_get_sync_status(platform="wechat")


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Local Info Hub MCP Server")
    parser.add_argument("--transport", choices=["stdio", "sse", "streamable-http"], default="stdio")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport=args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
