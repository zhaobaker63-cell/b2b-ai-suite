"""
DingTalk Provider Adapter.
Implements BaseIMProvider for Windows DingTalk.
Performs AES-128-ECB decryption of dingtalk.db and members.db, parses 128 message shards and contacts.
"""
from __future__ import annotations

import os
import time
import hashlib
import sqlite3
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Any

from hub.base import BaseChannelProvider, IMAccountInfo, IMContact, IMSession, IMMessage, IMMediaRecord
from channels.dingtalk.crypto import DingTalkDecryptor
from channels.dingtalk.parser import parse_dingtalk_content

PAGE_SIZE = 4096


class DingTalkProvider(BaseChannelProvider):
    """DingTalk Windows provider adapter."""

    @property
    def platform_name(self) -> str:
        return "dingtalk"

    def is_running(self) -> bool:
        """Checks if DingTalk.exe is currently running."""
        try:
            cmd = "Get-Process -Name 'DingTalk' -ErrorAction SilentlyContinue | Select-Object -First 1 Id"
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
    def find_files_roots() -> List[Path]:
        """Auto-discovers 'DingTalkFiles' directories on any machine (all drives + Documents)."""
        from hub.discovery import find_named_dirs

        return find_named_dirs(["DingTalkFiles"])

    def list_accounts(self) -> List[IMAccountInfo]:
        """Finds all UID_v2 or UID_v3 accounts under DingTalkFiles."""
        accounts = []
        for root in self.find_files_roots():
            for entry in root.iterdir():
                if not entry.is_dir():
                    continue
                name = entry.name
                if name.endswith("_v2") or name.endswith("_v3"):
                    db_dir = entry / "DBFiles"
                    main_db = db_dir / "dingtalk.db"
                    if main_db.is_file():
                        uid = name.split("_")[0]
                        mtime = entry.stat().st_mtime
                        accounts.append(
                            IMAccountInfo(
                                platform="dingtalk",
                                account_id=name,
                                display_name=f"钉钉账号 ({uid})",
                                root_path=str(entry.resolve()),
                                db_storage_path=str(db_dir.resolve()),
                                is_active=False,
                                extra={"uid": uid, "version": "v2" if name.endswith("_v2") else "v3"},
                            )
                        )
        # Sort by last modification time descending
        accounts.sort(key=lambda a: Path(a.root_path).stat().st_mtime, reverse=True)
        if accounts:
            accounts[0].is_active = True
        return accounts

    def resolve_account(self, target_account: Optional[str] = None) -> IMAccountInfo:
        accounts = self.list_accounts()
        if not accounts:
            raise FileNotFoundError("未能自动定位到钉钉本地数据目录 (DingTalkFiles)。")

        target = target_account or os.environ.get("DINGTALK_TARGET_ACCOUNT")
        if target:
            for acc in accounts:
                if acc.account_id == target or acc.extra.get("uid") == target:
                    return acc
            raise FileNotFoundError(f"未找到指定的钉钉账号: {target}，可用: {[a.account_id for a in accounts]}")

        return accounts[0]

    def extract_contacts(self, account: IMAccountInfo) -> List[IMContact]:
        """Extracts contacts from members.db and dingtalk.db."""
        members_db_path = Path(account.db_storage_path) / "members.db"
        uid = account.extra.get("uid", account.account_id.split("_")[0])
        if not members_db_path.is_file():
            return []

        dec_db = None
        contacts: List[IMContact] = []
        try:
            dec_db = DingTalkDecryptor.decrypt_database(members_db_path, uid)
            conn = sqlite3.connect(dec_db)
            cur = conn.cursor()

            # Iterate tbmember_000 ~ tbmember_127 tables
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'tbmember_%';")
            tbls = [r[0] for r in cur.fetchall()]

            seen = set()
            for tbl in tbls:
                cols = [r[1] for r in cur.execute(f"PRAGMA table_info({tbl});").fetchall()]
                name_col = "name" if "name" in cols else ("nick" if "nick" in cols else "NULL")
                uid_col = "uid" if "uid" in cols else "memberId"

                if name_col == "NULL":
                    continue

                for row in cur.execute(f"SELECT {uid_col}, {name_col} FROM {tbl};"):
                    m_uid = str(row[0] or "").strip()
                    m_name = str(row[1] or "").strip()
                    if m_uid and m_uid not in seen:
                        seen.add(m_uid)
                        contacts.append(
                            IMContact(
                                platform="dingtalk",
                                account_id=account.account_id,
                                username=m_uid,
                                nickname=m_name,
                                remark="",
                                display_name=m_name or m_uid,
                                contact_type="org_member",
                            )
                        )
            conn.close()
        except Exception:
            pass
        finally:
            if dec_db and dec_db.is_file():
                dec_db.unlink(missing_ok=True)

        return contacts

    def extract_sessions(self, account: IMAccountInfo) -> List[IMSession]:
        """Extracts sessions from dingtalk.db tbconversation table."""
        main_db = Path(account.db_storage_path) / "dingtalk.db"
        uid = account.extra.get("uid", account.account_id.split("_")[0])
        if not main_db.is_file():
            return []

        dec_db = None
        sessions: List[IMSession] = []
        try:
            dec_db = DingTalkDecryptor.decrypt_database(main_db, uid)
            conn = sqlite3.connect(dec_db)
            cur = conn.cursor()

            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='tbconversation';")
            if cur.fetchone():
                sql = "SELECT cid, title, lastMid, createAt FROM tbconversation ORDER BY createAt DESC;"
                for cid, title, last_mid, create_at in cur.execute(sql):
                    if cid:
                        c_title = str(title or "").strip()
                        c_time = int((create_at or 0) / 1000) if create_at else 0
                        sessions.append(
                            IMSession(
                                platform="dingtalk",
                                account_id=account.account_id,
                                session_id=str(cid),
                                display_name=c_title or str(cid),
                                last_message_time=c_time,
                                summary=f"最新消息ID: {last_mid}" if last_mid else "",
                            )
                        )
            conn.close()
        except Exception:
            pass
        finally:
            if dec_db and dec_db.is_file():
                dec_db.unlink(missing_ok=True)

        return sessions

    def extract_media_records(self, account: IMAccountInfo) -> List[IMMediaRecord]:
        """Indexes files downloaded in DingpanSync and media caches."""
        root = Path(account.root_path)
        records: List[IMMediaRecord] = []
        scan_dirs = [
            (root / "DingpanSync", "file"),
            (root / "ImageFiles", "image"),
            (root / "VideoFiles", "video"),
            (root / "AudioFiles", "audio"),
        ]

        now = int(time.time())
        for folder, kind in scan_dirs:
            if not folder.is_dir():
                continue
            for f in folder.rglob("*"):
                if f.is_file():
                    fname = f.name
                    fsize = f.stat().st_size
                    md5_val = hashlib.md5(f"{fname}_{fsize}".encode("utf-8")).hexdigest()
                    records.append(
                        IMMediaRecord(
                            platform="dingtalk",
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
        """Extracts messages from all 128 tbmsg_*** shards in dingtalk.db."""
        main_db = Path(account.db_storage_path) / "dingtalk.db"
        uid = account.extra.get("uid", account.account_id.split("_")[0])
        if not main_db.is_file():
            return []

        dec_db = None
        messages: List[IMMessage] = []
        contacts_map = {c.username: c.display_name for c in self.extract_contacts(account)}

        try:
            dec_db = DingTalkDecryptor.decrypt_database(main_db, uid)
            conn = sqlite3.connect(dec_db)
            cur = conn.cursor()

            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'tbmsg_%';")
            shards = [r[0] for r in cur.fetchall()]

            for tbl in shards:
                # Millisecond timestamp in DingTalk: since_time * 1000
                where_clause = f"WHERE createdAt >= {since_time * 1000}" if since_time else ""
                limit_clause = f"LIMIT {limit_per_session}" if limit_per_session else ""

                sql = f"""
                SELECT cid, mid, senderId, createdAt, contentType, content
                FROM {tbl}
                {where_clause}
                ORDER BY createdAt DESC
                {limit_clause};
                """

                for cid, mid, sender_id, created_at, ctype, raw_c in cur.execute(sql):
                    if not mid:
                        continue

                    s_id_str = str(sender_id or "")
                    c_time = int((created_at or 0) / 1000) if created_at else 0
                    is_send = 1 if s_id_str == uid else 0
                    sender_name = "我" if is_send else contacts_map.get(s_id_str, s_id_str)

                    # Parse DingTalk content
                    content_str = str(raw_c or "")
                    msg_type, parsed_text, media_name = parse_dingtalk_content(ctype, content_str)

                    msg_key = f"dingtalk:{cid}|s:{mid}"
                    messages.append(
                        IMMessage(
                            platform="dingtalk",
                            account_id=account.account_id,
                            msg_key=msg_key,
                            talker=str(cid),
                            server_id=str(mid),
                            local_id=0,
                            create_time=c_time,
                            is_sender=is_send,
                            sender_username=s_id_str,
                            sender_display_name=sender_name,
                            message_type=msg_type,
                            raw_content=content_str,
                            parsed_content=parsed_text,
                            media_path=None,
                            media_name=media_name,
                            media_size=None,
                            extra_info={"contentType": ctype},
                        )
                    )

            conn.close()
        except Exception:
            pass
        finally:
            if dec_db and dec_db.is_file():
                dec_db.unlink(missing_ok=True)

        return messages
