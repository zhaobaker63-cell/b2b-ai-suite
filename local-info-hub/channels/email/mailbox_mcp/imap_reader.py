"""Strict read-only IMAP reader. Bounded, safe, zero-write capability."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.header import decode_header
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
import imaplib
import re
import ssl


class MailError(RuntimeError):
    pass


_ALLOWED_COMMANDS = {
    "CAPABILITY", "NOOP", "LOGOUT", "AUTHENTICATE", "LOGIN", "EXAMINE",
    "LIST", "SEARCH", "FETCH", "ID", "UID"
}

_ALLOWED_UID_SUBCOMMANDS = {"SEARCH", "FETCH"}

_SAFE_ATOM_PATTERN = re.compile(r"^[A-Za-z0-9_.\-+/=]+$")

_SENT_ALIASES = {"已发送", "Sent", "Sent Messages", "Sent Items", "&XfJT0ZAB-"}
_INBOX_ALIASES = {"收件箱", "INBOX", "inbox"}
_LIST_LINE_PATTERN = re.compile(r'\((?P<flags>.*?)\)\s+(?P<delim>".*?"|NIL|[^\s]+)\s+(?P<name>.*)$')


def _parse_list_entry(item: bytes) -> tuple[list[str], str] | None:
    line = item.decode("latin1", errors="replace")
    m = _LIST_LINE_PATTERN.search(line)
    if not m:
        return None
    raw_name = m.group("name").strip()
    if raw_name.startswith('"') and raw_name.endswith('"') and len(raw_name) >= 2:
        raw_name = raw_name[1:-1]
    flags = m.group("flags").split()
    return flags, raw_name


def _quote_imap_mailbox(name: str) -> str:
    if name.startswith('"') and name.endswith('"'):
        return name
    if any(ch.isspace() for ch in name) or '"' in name or "\\" in name:
        escaped = name.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return name


def _is_safe_atom(val: str) -> bool:
    return bool(_SAFE_ATOM_PATTERN.match(val))


def _encode_imap_utf7(value: str) -> str:
    """Encode a mailbox name using IMAP modified UTF-7 (RFC 3501)."""
    import base64

    result: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if not pending:
            return
        raw = "".join(pending).encode("utf-16-be")
        encoded = base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
        result.append(f"&{encoded}-")
        pending.clear()

    for char in value:
        code = ord(char)
        if 0x20 <= code <= 0x7E:
            flush()
            result.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(result)


def _decode_imap_utf7(value: str) -> str:
    """Decode an IMAP modified UTF-7 mailbox name."""
    import base64

    result: list[str] = []
    index = 0
    while index < len(value):
        if value[index] != "&":
            result.append(value[index])
            index += 1
            continue
        end = value.find("-", index)
        if end < 0:
            raise MailError("服务器返回了无效的 IMAP UTF-7 文件夹名称")
        token = value[index + 1:end]
        if not token:
            result.append("&")
        else:
            standard = token.replace(",", "/")
            standard += "=" * ((4 - len(standard) % 4) % 4)
            try:
                result.append(base64.b64decode(standard).decode("utf-16-be"))
            except Exception as exc:
                raise MailError("服务器返回了无法解码的 IMAP 文件夹名称") from exc
        index = end + 1
    return "".join(result)


def _clean_str(val: str) -> str:
    return "".join(c for c in val if c >= " " or c in "\t\r\n")


def _decode_hdr(header_val: str | None) -> str:
    if not header_val:
        return ""
    try:
        parts = decode_header(header_val)
        res = []
        for text, enc in parts:
            if isinstance(text, bytes):
                res.append(text.decode(enc or "utf-8", errors="replace"))
            else:
                res.append(str(text))
        return " ".join(res).strip()
    except Exception:
        return str(header_val).strip()


class ReadOnlyIMAP4_SSL(imaplib.IMAP4_SSL):
    """拦截一切非白名单 IMAP 命令，严禁执行 STORE/EXPUNGE/COPY/MOVE/APPEND 等写操作。"""

    def _command(self, name, *args):
        upper_name = name.upper()
        if upper_name not in _ALLOWED_COMMANDS:
            raise MailError(f"安全违规：只读模式严禁执行写命令 '{upper_name}'")
        if upper_name == "UID" and args:
            sub = str(args[0]).upper()
            if sub not in _ALLOWED_UID_SUBCOMMANDS:
                raise MailError(f"安全违规：只读模式严禁执行 UID 写命令 '{sub}'")
        return super()._command(name, *args)


class MailReader:
    def __init__(self, config: dict, secret_loader):
        self._config = config
        self._secret_loader = secret_loader
        self._mailbox = config["mailbox"]
        self._host = config["imap_host"]
        self._port = config["imap_port"]
        self._allowed_folders = set(config["allowed_folders"])
        self._max_bytes = config["max_message_bytes"]
        self._max_body_chars = config["max_body_chars"]
        self._window_months = config["date_window_months"]

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _date_window(self) -> tuple[datetime, datetime]:
        upper = self._now()
        # 约等于 window_months * 30.5 天
        lower = upper - timedelta(days=int(self._window_months * 30.5))
        return lower, upper

    @contextmanager
    def _connection(self):
        ctx = ssl.create_default_context()
        conn = None
        try:
            conn = ReadOnlyIMAP4_SSL(self._host, self._port, ssl_context=ctx, timeout=30)
            conn.debug = 0
            secret = self._secret_loader()
            if not secret or len(secret) > 1024:
                raise MailError("无效的授权码")
            status, _ = conn.login(self._mailbox, secret)
            if status != "OK":
                raise MailError("企业邮箱认证失败，请检查邮箱地址或授权码")
            yield conn
        except MailError:
            raise
        except (imaplib.IMAP4.error, OSError, ssl.SSLError) as exc:
            raise MailError(f"企业邮箱连接或认证失败: {exc}") from exc
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    def _is_sent_alias(self, folder: str) -> bool:
        return folder in _SENT_ALIASES

    def _discover_sent_folder(self, conn) -> str | None:
        """从 IMAP LIST 响应中按 \\Sent 标志或常见名称动态识别真实已发送文件夹。"""
        try:
            status, data = conn.list()
        except Exception:
            return None
        if status != "OK" or not data:
            return None

        fallback_name = None
        for item in data:
            if not isinstance(item, bytes):
                continue
            parsed = _parse_list_entry(item)
            if not parsed:
                continue
            flags, raw_name = parsed
            flags_lower = {fl.lower() for fl in flags}
            if "\\sent" in flags_lower:
                return raw_name
            if fallback_name is None:
                decoded_name = raw_name
                if "&" in raw_name:
                    try:
                        decoded_name = _decode_imap_utf7(raw_name)
                    except MailError:
                        decoded_name = raw_name
                if raw_name in _SENT_ALIASES or decoded_name in _SENT_ALIASES:
                    fallback_name = raw_name
        return fallback_name

    def _resolve_folder(self, folder: str, sent_folder: str | None = None) -> str:
        """解析文件夹别名并进行白名单校验；已发送优先使用动态探测到的服务端真实名称。"""
        default_sent = sent_folder or "&XfJT0ZAB-"
        mapping = {name: default_sent for name in _SENT_ALIASES}
        mapping.update({name: "INBOX" for name in _INBOX_ALIASES})
        target = mapping.get(folder, folder)
        allowed_set = set(self._allowed_folders)
        for f in list(self._allowed_folders):
            if f in mapping:
                allowed_set.add(mapping[f])
                for k, v in mapping.items():
                    if v == mapping[f]:
                        allowed_set.add(k)
        if folder not in allowed_set and target not in allowed_set:
            raise MailError(f"拒绝访问未授权文件夹: '{folder}'")
        return target

    def _select_readonly(self, conn, folder: str) -> str:
        # 先做白名单快速校验，未授权文件夹直接拒绝
        real_folder = self._resolve_folder(folder)
        if self._is_sent_alias(folder):
            discovered = self._discover_sent_folder(conn)
            if discovered:
                real_folder = discovered
        if any(ord(c) > 127 for c in real_folder):
            real_folder = _encode_imap_utf7(real_folder)
        select_target = _quote_imap_mailbox(real_folder)
        # 严格使用 EXAMINE 只读模式（imaplib 中通过 select(folder, readonly=True) 发送 EXAMINE 命令）
        status, data = conn.select(select_target, readonly=True)
        if status != "OK" or conn.is_readonly is not True:
            raise MailError(f"无法以只读 (EXAMINE) 模式打开文件夹: {folder}")
        return real_folder

    def list_folders(self) -> list[dict]:
        """只列出白名单中允许的安全只读文件夹，对外暴露易懂的规范别名。"""
        with self._connection() as conn:
            status, data = conn.list()
            if status != "OK" or not data:
                return [{"name": f, "flags": []} for f in self._allowed_folders]

            results = []
            seen = set()
            for item in data:
                if not isinstance(item, bytes):
                    continue
                parsed = _parse_list_entry(item)
                if parsed:
                    flags, raw_name = parsed
                    flags_lower = {fl.lower() for fl in flags}
                    decoded_name = raw_name
                    if "&" in raw_name:
                        try:
                            decoded_name = _decode_imap_utf7(raw_name)
                        except MailError:
                            decoded_name = raw_name
                    display_name = None
                    if raw_name == "&XfJT0ZAB-" or "\\sent" in flags_lower or decoded_name in _SENT_ALIASES:
                        display_name = "已发送"
                    elif raw_name == "INBOX":
                        display_name = "INBOX"
                    elif raw_name in self._allowed_folders:
                        display_name = raw_name

                    if display_name and display_name not in seen:
                        try:
                            self._resolve_folder(display_name)
                            seen.add(display_name)
                            results.append({"name": display_name, "flags": flags})
                        except MailError:
                            pass
            if not results:
                for f in self._allowed_folders:
                    results.append({"name": f, "flags": []})
            return results

    def search_messages(self, folder: str, since: str | None = None, before: str | None = None,
                        query: str | None = None, limit: int = 50, cursor: int | None = None) -> dict:
        """轻量搜索：仅返回元数据分页，默认不带邮件正文，强力控制 Token 消耗。"""
        limit = min(max(1, limit), 200)
        lower_bound, upper_bound = self._date_window()

        with self._connection() as conn:
            self._select_readonly(conn, folder)

            # 构造安全 IMAP 查询
            criteria = ["CHARSET", "UTF-8"]
            # 默认带上时间窗口约束
            criteria.extend(["SINCE", lower_bound.strftime("%d-%b-%Y")])
            if query:
                if not _is_safe_atom(query):
                    raise MailError("当前服务端搜索仅接受 ASCII 安全关键词；中文或复杂检索请先缩小日期范围，再读取候选邮件正文筛选")
                criteria.extend(["TEXT", f'"{query}"'])

            status, data = conn.uid("SEARCH", *criteria)
            if status != "OK" or not data or not data[0]:
                return {"folder": folder, "total_matched": 0, "messages": [], "has_more": False, "next_cursor": None}

            all_uids = sorted({int(u) for u in data[0].split()}, reverse=True)
            if cursor:
                all_uids = [u for u in all_uids if u < cursor]

            page_uids = all_uids[:limit]
            has_more = len(all_uids) > limit
            next_cursor = page_uids[-1] if has_more else None

            if not page_uids:
                return {"folder": folder, "total_matched": len(all_uids), "messages": [], "has_more": False, "next_cursor": None}

            # 批量获取轻量头部信息 (UID, RFC822.SIZE, INTERNALDATE, BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE MESSAGE-ID)])
            uid_set = ",".join(str(u) for u in page_uids)
            fetch_fields = "(UID RFC822.SIZE INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE MESSAGE-ID IN-REPLY-TO REFERENCES)])"
            status, fetch_data = conn.uid("FETCH", uid_set, fetch_fields)
            if status != "OK":
                raise MailError("获取邮件摘要失败")

            messages = []
            for item in fetch_data:
                if isinstance(item, tuple) and len(item) == 2:
                    header_line, raw_header = item
                    hdr_str = header_line.decode("ascii", errors="replace")
                    uid_match = re.search(r"UID\s+(\d+)", hdr_str)
                    size_match = re.search(r"RFC822\.SIZE\s+(\d+)", hdr_str)
                    date_match = re.search(r'INTERNALDATE\s+"([^"]+)"', hdr_str)

                    uid = int(uid_match.group(1)) if uid_match else 0
                    size = int(size_match.group(1)) if size_match else 0
                    internal_date = date_match.group(1) if date_match else ""

                    msg_obj = BytesParser(policy=policy.default).parsebytes(raw_header)
                    messages.append({
                        "uid": uid,
                        "size": size,
                        "date": internal_date or str(msg_obj.get("Date", "")),
                        "subject": _decode_hdr(msg_obj.get("Subject", "")),
                        "from": _clean_str(str(msg_obj.get("From", ""))),
                        "to": _clean_str(str(msg_obj.get("To", ""))),
                        "message_id": _clean_str(str(msg_obj.get("Message-ID", ""))),
                    })

            # 按 UID 降序排序
            messages.sort(key=lambda m: m["uid"], reverse=True)
            return {
                "folder": folder,
                "total_matched": len(all_uids),
                "messages": messages,
                "has_more": has_more,
                "next_cursor": next_cursor,
            }

    def read_message(self, folder: str, uid: int, max_chars: int | None = None) -> dict:
        """读取单封邮件详情（含正文与截断保护，附件仅列出元数据）。"""
        requested_chars = self._max_body_chars if max_chars is None else int(max_chars)
        limit_chars = min(max(500, requested_chars), self._max_body_chars)
        with self._connection() as conn:
            self._select_readonly(conn, folder)

            fields = f"(UID INTERNALDATE RFC822.SIZE BODY.PEEK[]<0.{self._max_bytes + 1}>)"
            status, data = conn.uid("FETCH", str(uid), fields)
            if status != "OK" or not data or not data[0]:
                raise MailError(f"未找到邮件 UID: {uid}")

            raw = None
            for item in data:
                if isinstance(item, tuple) and len(item) == 2:
                    raw = item[1]
                    break

            if not raw or not isinstance(raw, bytes):
                raise MailError("读取邮件正文失败")
            if len(raw) > self._max_bytes:
                raise MailError(f"邮件超过安全读取上限 {self._max_bytes} bytes；未返回可能残缺的正文或附件")

            msg = BytesParser(policy=policy.default).parsebytes(raw)

            # 提取纯文本正文与附件元数据
            body_text_parts = []
            attachments = []
            part_index = 0

            for part in msg.walk():
                if part.is_multipart():
                    continue
                fn = part.get_filename()
                cd = part.get("Content-Disposition", "")
                ct = part.get_content_type()

                if fn or "attachment" in cd:
                    filename = _decode_hdr(fn or f"attachment_{part_index}")
                    payload = part.get_payload(decode=True) or b""
                    attachments.append({
                        "part": part_index,
                        "filename": filename,
                        "content_type": ct,
                        "size": len(payload),
                    })
                elif ct == "text/plain":
                    body_text_parts.append(part.get_content(errors="replace"))
                elif ct == "text/html" and not body_text_parts:
                    # 如果只有 HTML，进行简单文本剥离
                    html = part.get_content(errors="replace")
                    text = re.sub(r"<style.*?</style>", "", html, flags=re.DOTALL | re.IGNORECASE)
                    text = re.sub(r"<script.*?</script>", "", text, flags=re.DOTALL | re.IGNORECASE)
                    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
                    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
                    text = re.sub(r"<.*?>", "", text)
                    body_text_parts.append(text.strip())

                part_index += 1

            full_body = "\n\n".join(p.strip() for p in body_text_parts if p.strip())
            is_truncated = len(full_body) > limit_chars
            body_content = full_body[:limit_chars] if is_truncated else full_body

            return {
                "folder": folder,
                "uid": uid,
                "subject": _decode_hdr(msg.get("Subject", "")),
                "from": _clean_str(str(msg.get("From", ""))),
                "to": _clean_str(str(msg.get("To", ""))),
                "cc": _clean_str(str(msg.get("Cc", ""))),
                "date": _clean_str(str(msg.get("Date", ""))),
                "message_id": _clean_str(str(msg.get("Message-ID", ""))),
                "in_reply_to": _clean_str(str(msg.get("In-Reply-To", ""))),
                "references": _clean_str(str(msg.get("References", ""))),
                "body_text": body_content,
                "body_truncated": is_truncated,
                "total_body_chars": len(full_body),
                "attachments": attachments,
            }

    def fetch_attachment_bytes(self, folder: str, uid: int, part_id: int) -> tuple[str, str, bytes]:
        """读取附件原始字节。"""
        with self._connection() as conn:
            self._select_readonly(conn, folder)
            status, data = conn.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{self._max_bytes + 1}>)")
            if status != "OK" or not data:
                raise MailError("读取邮件失败")
            raw = None
            for item in data:
                if isinstance(item, tuple) and len(item) == 2:
                    raw = item[1]
                    break
            if not raw:
                raise MailError("邮件正文为空")
            if len(raw) > self._max_bytes:
                raise MailError(f"邮件超过安全读取上限 {self._max_bytes} bytes；拒绝返回可能残缺的附件")

            msg = BytesParser(policy=policy.default).parsebytes(raw)
            current_index = 0
            for part in msg.walk():
                if part.is_multipart():
                    continue
                if current_index == part_id:
                    fn = _decode_hdr(part.get_filename() or f"attachment_{part_id}")
                    ct = part.get_content_type()
                    payload = part.get_payload(decode=True) or b""
                    return fn, ct, payload
                current_index += 1

            raise MailError(f"未找到指定的附件部件编号 part={part_id}")

    def get_thread_by_message_id(self, folder: str, message_id: str, max_messages: int = 30) -> list[dict]:
        """按 Message-ID / References 精确追溯上下文对话链（时间升序排列）。"""
        target_id = message_id.strip("<> \t\r\n")
        if not target_id:
            raise MailError("message_id 不能为空")
        max_messages = min(max(1, int(max_messages)), 50)

        # 搜索包含此 message_id 的邮件
        with self._connection() as conn:
            self._select_readonly(conn, folder)
            status, data = conn.uid("SEARCH", "CHARSET", "UTF-8", "HEADER", "MESSAGE-ID", f'"{target_id}"')
            matched_uids = set()
            if status == "OK" and data and data[0]:
                matched_uids.update(int(u) for u in data[0].split())

            # 搜索以此为引用回复的邮件
            status, data = conn.uid("SEARCH", "CHARSET", "UTF-8", "HEADER", "REFERENCES", f'"{target_id}"')
            if status == "OK" and data and data[0]:
                matched_uids.update(int(u) for u in data[0].split())

        thread_msgs = []
        for u in sorted(matched_uids)[:max_messages]:
            try:
                # 线程中每封邮件默认给予 4000 字符轻量截断
                thread_msgs.append(self.read_message(folder, u, max_chars=4000))
            except Exception:
                continue

        # 按 UID 升序作为时间顺序
        thread_msgs.sort(key=lambda m: m["uid"])
        return thread_msgs
