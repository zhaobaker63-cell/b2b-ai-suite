"""
WeChat Provider Adapter.
Implements BaseIMProvider by delegating to the verified core and parser layers.
"""
from __future__ import annotations

import time
import json
import hashlib
from pathlib import Path
from typing import Optional, List, Dict, Any

from hub.base import BaseChannelProvider, IMAccountInfo, IMContact, IMSession, IMMessage, IMMediaRecord
from channels.wechat.core.detector import WeChatDetector, AccountInfo
from channels.wechat.core.key_scanner import WeChatKeyScanner
from channels.wechat.core.reader import WeChatReader
from channels.wechat.parser.msg_parser import format_message, decode_content
from channels.wechat.parser.media_matcher import MediaMatcher


class WeChatProvider(BaseChannelProvider):
    """WeChat (Windows 4.x / NT) provider adapter."""

    @property
    def platform_name(self) -> str:
        return "wechat"

    def is_running(self) -> bool:
        return WeChatDetector.get_main_weixin_pid() is not None

    def list_accounts(self) -> List[IMAccountInfo]:
        try:
            root = WeChatDetector.detect_files_root()
            accounts = WeChatDetector.list_accounts(root)
            return [
                IMAccountInfo(
                    platform="wechat",
                    account_id=a.account_id,
                    display_name=a.clean_wxid,
                    root_path=a.root_path,
                    db_storage_path=a.db_storage_path,
                    is_active=a.is_active,
                    extra={"clean_wxid": a.clean_wxid, "message_db": a.message_db_path},
                )
                for a in accounts
            ]
        except Exception:
            return []

    def resolve_account(self, target_account: Optional[str] = None) -> IMAccountInfo:
        root = WeChatDetector.detect_files_root()
        acc = WeChatDetector.resolve_target_account(root, target_account=target_account)
        return IMAccountInfo(
            platform="wechat",
            account_id=acc.account_id,
            display_name=acc.clean_wxid,
            root_path=acc.root_path,
            db_storage_path=acc.db_storage_path,
            is_active=acc.is_active,
            extra={"clean_wxid": acc.clean_wxid, "message_db": acc.message_db_path},
        )

    def extract_contacts(self, account: IMAccountInfo) -> List[IMContact]:
        contact_db = Path(account.db_storage_path) / "contact" / "contact.db"
        if not contact_db.is_file():
            return []

        scanner = WeChatKeyScanner()
        reader = WeChatReader()
        results: List[IMContact] = []

        try:
            k, s, _ = scanner.resolve_key(str(contact_db))
            conn, cur = reader.connect(str(contact_db), k, s)
            cols = reader.get_table_columns(cur, "contact")
            alias_col = "alias" if "alias" in cols else "NULL"
            remark_col = "remark" if "remark" in cols else "NULL"
            nick_col = "nick_name" if "nick_name" in cols else "NULL"

            sql = f"SELECT username, {alias_col}, {nick_col}, {remark_col} FROM contact;"
            for u, al, nick, rem in cur.execute(sql):
                if not u:
                    continue
                username = str(u).strip()
                alias = str(al or "").strip()
                nickname = str(nick or "").strip()
                remark = str(rem or "").strip()
                display = remark or nickname or alias or username
                ctype = "chatroom" if username.endswith("@chatroom") else ("gh" if username.startswith("gh_") else "user")

                results.append(
                    IMContact(
                        platform="wechat",
                        account_id=account.account_id,
                        username=username,
                        nickname=nickname,
                        remark=remark,
                        display_name=display,
                        contact_type=ctype,
                    )
                )
            conn.close()
        finally:
            reader.cleanup()

        return results

    def extract_sessions(self, account: IMAccountInfo) -> List[IMSession]:
        session_db = Path(account.db_storage_path) / "session" / "session.db"
        if not session_db.is_file():
            return []

        scanner = WeChatKeyScanner()
        reader = WeChatReader()
        results: List[IMSession] = []

        try:
            salt = scanner.read_db_salt(str(session_db))
            cached = scanner.cache.load_cache()
            if salt in cached:
                k = cached[salt]
                conn, cur = reader.connect(str(session_db), k, salt)
                cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('SessionAbstract', 'session');")
                tbl = cur.fetchone()
                if tbl:
                    tbl_name = tbl[0]
                    cols = reader.get_table_columns(cur, tbl_name)
                    u_col = "username" if "username" in cols else "strUsrName"
                    t_col = "last_timestamp" if "last_timestamp" in cols else ("nTime" if "nTime" in cols else "0")
                    s_col = "digest" if "digest" in cols else ("strNickName" if "strNickName" in cols else "''")
                    for u, t, d in cur.execute(f"SELECT {u_col}, {t_col}, {s_col} FROM {tbl_name};"):
                        if u:
                            uname = str(u).strip()
                            results.append(
                                IMSession(
                                    platform="wechat",
                                    account_id=account.account_id,
                                    session_id=uname,
                                    display_name=uname,
                                    last_message_time=int(t or 0),
                                    summary=str(d or ""),
                                )
                            )
                conn.close()
        except Exception:
            pass
        finally:
            reader.cleanup()

        return results

    def extract_media_records(self, account: IMAccountInfo) -> List[IMMediaRecord]:
        raw_acc = AccountInfo(
            account_id=account.account_id,
            clean_wxid=account.extra.get("clean_wxid", account.account_id),
            root_path=account.root_path,
            db_storage_path=account.db_storage_path,
            message_db_path=account.extra.get("message_db", ""),
            contact_db_path=str(Path(account.db_storage_path) / "contact" / "contact.db"),
            last_modified=time.time(),
            is_active=True,
        )
        matcher = MediaMatcher(raw_acc)
        raw_records = matcher.load_index()
        return [
            IMMediaRecord(
                platform="wechat",
                account_id=account.account_id,
                md5=r["md5"],
                kind=r["kind"],
                file_name=r["file_name"],
                file_size=r["file_size"],
                local_path=r["local_path"],
                exists_on_disk=r["exists_on_disk"],
            )
            for r in raw_records
        ]

    def extract_messages(
        self,
        account: IMAccountInfo,
        since_time: Optional[int] = None,
        limit_per_session: Optional[int] = None,
    ) -> List[IMMessage]:
        scanner = WeChatKeyScanner()
        reader = WeChatReader()
        shards = reader.discover_shards(account.db_storage_path)
        messages: List[IMMessage] = []
        clean_wxid = account.extra.get("clean_wxid", account.account_id)

        # Contacts for display names
        contacts = {c.username: c.display_name for c in self.extract_contacts(account)}

        for shard_path in shards:
            try:
                k, s, _ = scanner.resolve_key(shard_path)
                conn, cur = reader.connect(shard_path, k, s)

                name2id = {}
                talker_map = {}
                cur.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='Name2Id';")
                if cur.fetchone()[0] > 0:
                    for rowid, uname in cur.execute("SELECT rowid, user_name FROM Name2Id;"):
                        if uname:
                            cu = str(uname).strip()
                            name2id[rowid] = cu
                            h = hashlib.md5(cu.encode("utf-8")).hexdigest()
                            talker_map[f"Msg_{h}".lower()] = cu

                cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%';")
                tables = [r[0] for r in cur.fetchall()]

                for tbl in tables:
                    talker = talker_map.get(tbl.lower()) or f"unknown_{tbl}"
                    is_group = talker.endswith("@chatroom")

                    cols = reader.get_table_columns(cur, tbl)
                    if not cols:
                        continue

                    col_lid = "local_id" if "local_id" in cols else "0"
                    col_sid = "server_id" if "server_id" in cols else "0"
                    col_ctime = "create_time" if "create_time" in cols else "0"
                    col_ltype = "local_type" if "local_type" in cols else ("type" if "type" in cols else "0")
                    col_send = "is_sender" if "is_sender" in cols else "0"
                    col_rsid = "real_sender_id" if "real_sender_id" in cols else "0"
                    col_cnt = "message_content" if "message_content" in cols else "''"

                    where_parts = []
                    if since_time:
                        where_parts.append(f"{col_ctime} >= {since_time}")
                    where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
                    limit_sql = f"LIMIT {limit_per_session}" if limit_per_session else ""

                    sql = f"""
                    SELECT {col_lid}, {col_sid}, {col_ctime}, {col_ltype}, {col_send}, {col_rsid}, {col_cnt}
                    FROM "{tbl}" {where_sql} ORDER BY {col_ctime} DESC {limit_sql};
                    """

                    for row in cur.execute(sql):
                        lid, sid, ctime, ltype, is_send, real_sid, raw_c = (
                            row[0] or 0,
                            str(row[1] or ""),
                            int(row[2] or 0),
                            int(row[3] or 0),
                            int(row[4] or 0),
                            int(row[5] or 0),
                            row[6],
                        )

                        sender_u = name2id.get(real_sid, "")
                        if is_send == 1 or (sender_u and (sender_u == clean_wxid or sender_u.startswith(clean_wxid))):
                            is_sender = 1
                            sender_u = clean_wxid
                            sender_display = "我"
                        else:
                            is_sender = 0
                            sender_display = contacts.get(sender_u, sender_u)

                        msg_type, parsed_c, extra = format_message(ltype, raw_c, is_group=is_group)

                        if sid and sid != "0":
                            msg_key = f"wechat:{talker}|s:{sid}"
                        else:
                            msg_key = f"wechat:{talker}|l:{lid}|t:{ctime}"

                        messages.append(
                            IMMessage(
                                platform="wechat",
                                account_id=account.account_id,
                                msg_key=msg_key,
                                talker=talker,
                                server_id=sid,
                                local_id=lid,
                                create_time=ctime,
                                is_sender=is_sender,
                                sender_username=sender_u,
                                sender_display_name=sender_display,
                                message_type=msg_type,
                                raw_content=decode_content(raw_c),
                                parsed_content=parsed_c,
                                media_path=None,
                                media_name=extra.get("file_name"),
                                media_size=extra.get("file_size"),
                                extra_info=extra,
                            )
                        )

                conn.close()
            except Exception:
                pass
            finally:
                reader.cleanup()

        return messages
