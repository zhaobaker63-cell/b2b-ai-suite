"""
QQ / TIM Provider Adapter.
Implements BaseIMProvider for Windows QQ / TIM.
Supports:
  1. Active Tencent Files root discovery (preferring the newest Msg3.0.db).
  2. Real local files, attachments and received documents (FileRecv, Image, Video).
  3. XXTEA (btea, 8192B page) decryption of Msg3.0index.db (primary) and Msg3.0.db (fallback).
  4. Session and contact derivation from decrypted chat tables.
"""
from __future__ import annotations

import os
import time
import hashlib
import sqlite3
import tempfile
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Any

from hub.base import BaseChannelProvider, IMAccountInfo, IMContact, IMSession, IMMessage, IMMediaRecord
from channels.qq_tim.crypto import decrypt_tim_sqlite
from channels.qq_tim.parser import decode_qq_msg_content
from hub.dpapi import DPAPICache

class QQProvider(BaseChannelProvider):
    """QQ / TIM Windows provider adapter."""

    def __init__(self):
        from hub.paths import CACHE_DIR
        self.cache = DPAPICache(CACHE_DIR / "tim_keys.enc")

    @property
    def platform_name(self) -> str:
        return "qq"

    def is_running(self) -> bool:
        """Checks if QQ.exe or TIM.exe is currently running."""
        try:
            cmd = "Get-Process | Where-Object { $_.Name -in 'QQ', 'TIM' } | Select-Object -First 1 Id"
            out = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", cmd],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
            return bool(out)
        except Exception:
            return False

    @staticmethod
    def _candidate_roots() -> List[Path]:
        from hub.discovery import documents_dir, find_named_dirs, list_drives

        cands: List[Path] = []
        env_root = os.environ.get("QQ_DATA_ROOT")
        if env_root:
            p = Path(env_root)
            if p.is_dir():
                cands.append(p)

        user_profile = Path(os.environ.get("USERPROFILE") or str(Path.home()))

        cands.append(documents_dir() / "Tencent Files")
        cands.append(user_profile / "Documents" / "Tencent Files")
        cands.extend(find_named_dirs(["Tencent Files"]))
        for drive in list_drives():
            cands.append(Path(drive) / "Tencent Files")

        # Deduplicate while preserving order
        seen = set()
        unique: List[Path] = []
        for c in cands:
            if not c.is_dir():
                continue
            key = str(c.resolve()).lower()
            if key not in seen:
                seen.add(key)
                unique.append(c)
        return unique

    @staticmethod
    def _newest_msg_db_mtime(root: Path) -> float:
        best = 0.0
        try:
            for entry in root.iterdir():
                if entry.is_dir() and entry.name.isdigit():
                    for fname in ("Msg3.0.db", "Msg3.0index.db"):
                        f = entry / fname
                        if f.is_file():
                            best = max(best, f.stat().st_mtime)
        except OSError:
            pass
        return best

    @staticmethod
    def find_tencent_files_root() -> Optional[Path]:
        """Discovers the most recently active Tencent Files directory."""
        from hub.discovery import list_drives

        cands = QQProvider._candidate_roots()
        if cands:
            cands.sort(key=QQProvider._newest_msg_db_mtime, reverse=True)
            return cands[0]
        for drive in list_drives():
            for sub in ("Program Files/Tencent/QQ", "Program Files (x86)/Tencent/QQ"):
                p = Path(drive) / sub
                if p.is_dir():
                    return p
        return None

    def list_accounts(self) -> List[IMAccountInfo]:
        """Discovers QQ/TIM UIN account folders across candidate roots (newest active wins)."""
        root = self.find_tencent_files_root()
        if not root:
            return []

        accounts = []
        for entry in root.iterdir():
            if not entry.is_dir() or entry.name in ("All Users", "AppWebCache"):
                continue
            if entry.name.isdigit():
                msg_db = entry / "Msg3.0.db"
                idx_db = entry / "Msg3.0index.db"
                accounts.append(
                    IMAccountInfo(
                        platform="qq",
                        account_id=entry.name,
                        display_name=f"QQ/TIM ({entry.name})",
                        root_path=str(entry.resolve()),
                        db_storage_path=str(entry.resolve()),
                        is_active=False,
                        extra={
                            "uin": entry.name,
                            "msg_db": str(msg_db) if msg_db.is_file() else "",
                            "msg_index_db": str(idx_db) if idx_db.is_file() else "",
                        },
                    )
                )

        def _sort_key(a: IMAccountInfo) -> float:
            p = Path(a.root_path)
            mt = p.stat().st_mtime
            for fname in ("Msg3.0.db", "Msg3.0index.db"):
                f = p / fname
                if f.is_file():
                    mt = max(mt, f.stat().st_mtime)
            return mt

        accounts.sort(key=_sort_key, reverse=True)
        if accounts:
            accounts[0].is_active = True
        return accounts

    def resolve_account(self, target_account: Optional[str] = None) -> IMAccountInfo:
        accounts = self.list_accounts()
        if not accounts:
            raise FileNotFoundError("未能自动定位到 QQ/TIM 本地数据目录 (Tencent Files)。")

        target = target_account or os.environ.get("QQ_TARGET_ACCOUNT")
        if target:
            for acc in accounts:
                if acc.account_id == target:
                    return acc
            raise FileNotFoundError(f"未找到指定的 QQ 账号: {target}，可用: {[a.account_id for a in accounts]}")

        return accounts[0]

    def _get_page_size(self, cached_keys: Dict[str, str]) -> int:
        raw = cached_keys.get("tim_msg3_pagesize")
        try:
            ps = int(raw) if raw else DEFAULT_PAGE_SIZE
            return ps if ps in (512, 1024, 2048, 4096, 8192, 16384, 32768) else DEFAULT_PAGE_SIZE
        except ValueError:
            return DEFAULT_PAGE_SIZE

    def _open_decrypted_index(self, account: IMAccountInfo) -> tuple[Optional[Path], Optional[sqlite3.Connection]]:
        cached_keys = self.cache.load_cache()
        idx_key = cached_keys.get("tim_msg3index_key") or os.environ.get("QQ_MSG_INDEX_KEY")
        idx_path_str = account.extra.get("msg_index_db") or str(Path(account.root_path) / "Msg3.0index.db")
        idx_path = Path(idx_path_str)
        if not idx_key or not idx_path.is_file():
            return None, None
        page_size = self._get_page_size(cached_keys)
        tmp_db = Path(tempfile.gettempdir()) / f"tim_idx_{account.account_id}_{os.getpid()}.db"
        decrypt_tim_sqlite(idx_path, idx_key, tmp_db, page_size=page_size)
        return tmp_db, sqlite3.connect(tmp_db)

    def _cleanup_tmp(self, conn: Optional[sqlite3.Connection], tmp_db: Optional[Path]) -> None:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if tmp_db is not None and tmp_db.is_file():
            try:
                tmp_db.unlink(missing_ok=True)
            except Exception:
                pass

    def extract_contacts(self, account: IMAccountInfo) -> List[IMContact]:
        """Extracts known QQ/TIM buddy, group, and sender UIN contacts from Msg3.0index.db."""
        tmp_db, conn = self._open_decrypted_index(account)
        if conn is None:
            return []
        contacts: Dict[str, IMContact] = {}
        try:
            cur = conn.cursor()
            # Sessions (buddies & groups)
            for chat_type, acc_uin in cur.execute(
                "SELECT DISTINCT c2chattype, c3account FROM msgindex_content WHERE c3account IS NOT NULL;"
            ).fetchall():
                uin = str(acc_uin)
                if not uin or uin == "0":
                    continue
                is_group = int(chat_type or 0) == 1
                ctype = "chatroom" if is_group else "user"
                label = f"QQ群 {uin}" if is_group else f"QQ {uin}"
                contacts[f"{ctype}:{uin}"] = IMContact(
                    platform="qq",
                    account_id=account.account_id,
                    username=uin,
                    nickname=label,
                    remark="",
                    display_name=label,
                    contact_type=ctype,
                    extra={"is_group": is_group, "source": "Msg3.0index.db"},
                )

            # Group/individual senders not already represented as user contacts
            for (s_uin,) in cur.execute(
                "SELECT DISTINCT c4senduin FROM msgindex_content WHERE c4senduin IS NOT NULL;"
            ).fetchall():
                uin = str(s_uin)
                if not uin or uin == "0" or f"user:{uin}" in contacts:
                    continue
                label = "我" if uin == account.account_id else f"QQ {uin}"
                contacts[f"user:{uin}"] = IMContact(
                    platform="qq",
                    account_id=account.account_id,
                    username=uin,
                    nickname=label,
                    remark="",
                    display_name=label,
                    contact_type="user",
                    extra={"is_self": uin == account.account_id, "source": "Msg3.0index.db"},
                )
        finally:
            self._cleanup_tmp(conn, tmp_db)

        return list(contacts.values())

    def extract_sessions(self, account: IMAccountInfo) -> List[IMSession]:
        """Extracts active QQ/TIM sessions from Msg3.0index.db."""
        tmp_db, conn = self._open_decrypted_index(account)
        if conn is None:
            return []
        sessions: List[IMSession] = []
        try:
            cur = conn.cursor()
            groups = cur.execute(
                "SELECT c2chattype, c3account, MAX(c5time), MAX(docid) "
                "FROM msgindex_content WHERE c3account IS NOT NULL "
                "GROUP BY c2chattype, c3account ORDER BY MAX(c5time) DESC;"
            ).fetchall()
            for chat_type, acc_uin, last_ts, _ in groups:
                uin = str(acc_uin)
                if not uin or uin == "0":
                    continue
                is_group = int(chat_type or 0) == 1
                row = cur.execute(
                    "SELECT c0msgcontent FROM msgindex_content "
                    "WHERE c2chattype = ? AND c3account = ? "
                    "ORDER BY c5time DESC, docid DESC LIMIT 1;",
                    (chat_type, acc_uin),
                ).fetchone()
                summary = (row[0] if row and row[0] else "").strip().replace("\r", " ").replace("\n", " ")[:120]
                sessions.append(
                    IMSession(
                        platform="qq",
                        account_id=account.account_id,
                        session_id=uin,
                        display_name=f"QQ群 {uin}" if is_group else f"QQ {uin}",
                        last_message_time=int(last_ts or 0),
                        summary=summary,
                        unread_count=0,
                        is_pinned=0,
                    )
                )
        finally:
            self._cleanup_tmp(conn, tmp_db)

        return sessions

    def extract_media_records(self, account: IMAccountInfo) -> List[IMMediaRecord]:
        """Indexes all received files in FileRecv, Image, Video."""
        root = Path(account.root_path)
        records: List[IMMediaRecord] = []
        scan_dirs = [
            (root / "FileRecv", "file"),
            (root / "Image", "image"),
            (root / "Video", "video"),
        ]

        for folder, kind in scan_dirs:
            if not folder.is_dir():
                continue
            for f in folder.rglob("*"):
                if f.is_file():
                    fname = f.name
                    fsize = f.stat().st_size
                    md5_val = hashlib.md5(f"qq_{f.resolve()}_{fsize}".encode("utf-8")).hexdigest()
                    records.append(
                        IMMediaRecord(
                            platform="qq",
                            account_id=account.account_id,
                            md5=md5_val,
                            kind=kind,
                            file_name=fname,
                            file_size=fsize,
                            local_path=str(f.resolve()),
                            exists_on_disk=1,
                        )
                    )

        return records

    def extract_messages(
        self,
        account: IMAccountInfo,
        since_time: Optional[int] = None,
        limit_per_session: Optional[int] = None,
    ) -> List[IMMessage]:
        """
        Extracts messages from decrypted Msg3.0index.db (primary, clean UTF-8 text).
        Falls back to Msg3.0.db only if Msg3.0index.db key is absent.
        """
        cached_keys = self.cache.load_cache()
        idx_key = cached_keys.get("tim_msg3index_key") or os.environ.get("QQ_MSG_INDEX_KEY")
        idx_path = Path(account.extra.get("msg_index_db") or str(Path(account.root_path) / "Msg3.0index.db"))

        if idx_key and idx_path.is_file():
            return self._extract_from_index(account, since_time=since_time, limit_per_session=limit_per_session)

        msg_key_hex = cached_keys.get("tim_msg3_key") or os.environ.get("QQ_MSG_KEY")
        msg_db_path = Path(account.extra.get("msg_db") or str(Path(account.root_path) / "Msg3.0.db"))
        if not msg_key_hex or not msg_db_path.is_file():
            return []

        return self._extract_from_msg3(account, msg_db_path, msg_key_hex, self._get_page_size(cached_keys), since_time, limit_per_session)

    def _extract_from_index(
        self,
        account: IMAccountInfo,
        since_time: Optional[int] = None,
        limit_per_session: Optional[int] = None,
    ) -> List[IMMessage]:
        tmp_db, conn = self._open_decrypted_index(account)
        if conn is None:
            return []
        messages: List[IMMessage] = []
        try:
            cur = conn.cursor()
            params: List[Any] = []
            where = ""
            if since_time is not None:
                where = "WHERE c5time >= ?"
                params.append(int(since_time))

            sql = (
                "SELECT docid, c0msgcontent, c2chattype, c3account, c4senduin, c5time, c6rand "
                f"FROM msgindex_content {where} ORDER BY c5time DESC, docid DESC;"
            )
            per_session_counts: Dict[str, int] = {}
            for docid, text, chat_type, acc_uin, s_uin, m_time, rand in cur.execute(sql, params):
                parsed_text = (text or "").strip()
                if not parsed_text:
                    continue
                talker = str(acc_uin or "")
                if not talker:
                    continue
                if limit_per_session:
                    cnt = per_session_counts.get(talker, 0)
                    if cnt >= limit_per_session:
                        continue
                    per_session_counts[talker] = cnt + 1

                s_uin_str = str(s_uin or "")
                m_time_int = int(m_time or 0)
                rand_str = str(rand or 0)
                is_group = int(chat_type or 0) == 1
                is_send = 1 if s_uin_str == account.account_id else 0
                msg_key = f"qq:{talker}|r:{m_time_int}_{rand_str}_{s_uin_str}"

                messages.append(
                    IMMessage(
                        platform="qq",
                        account_id=account.account_id,
                        msg_key=msg_key,
                        talker=talker,
                        server_id=f"{m_time_int}_{rand_str}",
                        local_id=int(docid or 0),
                        create_time=m_time_int,
                        is_sender=is_send,
                        sender_username=s_uin_str,
                        sender_display_name="我" if is_send else s_uin_str,
                        message_type="text",
                        raw_content="",
                        parsed_content=parsed_text,
                        media_path=None,
                        media_name=None,
                        media_size=None,
                        extra_info={"is_group": is_group, "source": "Msg3.0index.db"},
                    )
                )
        finally:
            self._cleanup_tmp(conn, tmp_db)
        return messages

    def _extract_from_msg3(
        self,
        account: IMAccountInfo,
        msg_db_path: Path,
        key_hex: str,
        page_size: int,
        since_time: Optional[int],
        limit_per_session: Optional[int],
    ) -> List[IMMessage]:
        messages: List[IMMessage] = []
        tmp_db = Path(tempfile.gettempdir()) / f"qq_dec_{account.account_id}_{os.getpid()}.db"
        conn: Optional[sqlite3.Connection] = None
        try:
            decrypt_tim_sqlite(msg_db_path, key_hex, tmp_db, page_size=page_size)
            conn = sqlite3.connect(tmp_db)
            cur = conn.cursor()

            cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = [
                r[0]
                for r in cur.fetchall()
                if (r[0].startswith("buddy_") or r[0].startswith("group_")) and "$" not in r[0]
            ]

            for tbl in tables:
                is_group = tbl.startswith("group_")
                talker = tbl.split("_", 1)[1]
                params: List[Any] = []
                where_clause = ""
                if since_time is not None:
                    where_clause = "WHERE Time >= ?"
                    params.append(int(since_time))
                limit_clause = f"LIMIT {int(limit_per_session)}" if limit_per_session else ""

                sql = f"SELECT Time, Rand, SenderUin, MsgContent FROM [{tbl}] {where_clause} ORDER BY Time DESC {limit_clause};"
                for m_time, rand, s_uin, raw_blob in cur.execute(sql, params):
                    parsed_text = decode_qq_msg_content(raw_blob)
                    if not parsed_text:
                        continue
                    s_uin_str = str(s_uin or "")
                    m_time_int = int(m_time or 0)
                    rand_str = str(rand or 0)
                    is_send = 1 if s_uin_str == account.account_id else 0
                    msg_key = f"qq:{talker}|r:{m_time_int}_{rand_str}_{s_uin_str}"

                    messages.append(
                        IMMessage(
                            platform="qq",
                            account_id=account.account_id,
                            msg_key=msg_key,
                            talker=talker,
                            server_id=f"{m_time_int}_{rand_str}",
                            local_id=0,
                            create_time=m_time_int,
                            is_sender=is_send,
                            sender_username=s_uin_str,
                            sender_display_name="我" if is_send else s_uin_str,
                            message_type="text",
                            raw_content="",
                            parsed_content=parsed_text,
                            media_path=None,
                            media_name=None,
                            media_size=None,
                            extra_info={"is_group": is_group, "source": "Msg3.0.db"},
                        )
                    )
        finally:
            self._cleanup_tmp(conn, tmp_db)

        return messages

