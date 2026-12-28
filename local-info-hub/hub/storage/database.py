"""
Local SQLite storage warehouse and FTS5 indexing engine.

Provides unified, structured, read-only-friendly storage for every local channel
(WeChat / DingTalk / QQ-TIM) and millisecond full-text retrieval.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple


class HubDatabase:
    """Manages the local SQLite database and FTS5 full-text index across all IM platforms."""

    def __init__(self, db_path: Optional[Path | str] = None):
        if db_path is None:
            from hub.paths import DB_PATH

            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(DB_PATH)
        else:
            self.db_path = str(Path(db_path).resolve())
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self.init_db()

    def get_connection(self) -> sqlite3.Connection:
        """Returns a connection configured with WAL mode and foreign keys."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    def init_db(self):
        """Initializes database tables, indexes and FTS5 triggers from schema.sql."""
        schema_file = Path(__file__).resolve().parent / "schema.sql"
        if not schema_file.is_file():
            raise FileNotFoundError(f"Schema file not found: {schema_file}")

        ddl = schema_file.read_text(encoding="utf-8")
        with self.get_connection() as conn:
            conn.executescript(ddl)

    def upsert_contacts(self, contacts: List[Dict[str, Any]]) -> int:
        """Bulk inserts or updates contact records."""
        if not contacts:
            return 0
        sql = """
        INSERT INTO contacts (platform, account_id, username, alias, nickname, remark, display_name, contact_type, extra_info, updated_at)
        VALUES (:platform, :account_id, :username, :alias, :nickname, :remark, :display_name, :contact_type, :extra_info, :updated_at)
        ON CONFLICT(platform, username) DO UPDATE SET
            alias = excluded.alias,
            nickname = excluded.nickname,
            remark = excluded.remark,
            display_name = excluded.display_name,
            contact_type = excluded.contact_type,
            extra_info = excluded.extra_info,
            updated_at = excluded.updated_at;
        """
        with self.get_connection() as conn:
            conn.executemany(sql, contacts)
        return len(contacts)

    def upsert_sessions(self, sessions: List[Dict[str, Any]]) -> int:
        """Bulk inserts or updates chat sessions."""
        if not sessions:
            return 0
        sql = """
        INSERT INTO sessions (platform, account_id, session_id, display_name, last_message_time, summary, unread_count, is_pinned, updated_at)
        VALUES (:platform, :account_id, :session_id, :display_name, :last_message_time, :summary, :unread_count, :is_pinned, :updated_at)
        ON CONFLICT(platform, session_id) DO UPDATE SET
            display_name = excluded.display_name,
            last_message_time = excluded.last_message_time,
            summary = excluded.summary,
            unread_count = excluded.unread_count,
            is_pinned = excluded.is_pinned,
            updated_at = excluded.updated_at;
        """
        with self.get_connection() as conn:
            conn.executemany(sql, sessions)
        return len(sessions)

    def upsert_media_records(self, media_records: List[Dict[str, Any]]) -> int:
        """Bulk inserts or updates media index records."""
        if not media_records:
            return 0
        sql = """
        INSERT INTO media_records (platform, account_id, md5, kind, file_name, file_size, local_path, exists_on_disk, dir1, dir2, updated_at)
        VALUES (:platform, :account_id, :md5, :kind, :file_name, :file_size, :local_path, :exists_on_disk, :dir1, :dir2, :updated_at)
        ON CONFLICT(platform, md5) DO UPDATE SET
            kind = excluded.kind,
            file_name = excluded.file_name,
            file_size = excluded.file_size,
            local_path = excluded.local_path,
            exists_on_disk = excluded.exists_on_disk,
            dir1 = excluded.dir1,
            dir2 = excluded.dir2,
            updated_at = excluded.updated_at;
        """
        with self.get_connection() as conn:
            conn.executemany(sql, media_records)
        return len(media_records)

    def upsert_messages(self, messages: List[Dict[str, Any]]) -> Tuple[int, int]:
        """Bulk inserts messages into messages table with automatic FTS index maintenance."""
        if not messages:
            return 0, 0

        sql = """
        INSERT INTO messages (
            msg_key, platform, account_id, talker, server_id, local_id, create_time, is_sender,
            sender_username, sender_display_name, message_type, raw_content,
            parsed_content, media_path, media_name, media_size, extra_info, created_at
        ) VALUES (
            :msg_key, :platform, :account_id, :talker, :server_id, :local_id, :create_time, :is_sender,
            :sender_username, :sender_display_name, :message_type, :raw_content,
            :parsed_content, :media_path, :media_name, :media_size, :extra_info, :created_at
        )
        ON CONFLICT(msg_key) DO UPDATE SET
            sender_display_name = excluded.sender_display_name,
            parsed_content = excluded.parsed_content,
            media_path = excluded.media_path,
            media_name = excluded.media_name,
            media_size = excluded.media_size,
            extra_info = excluded.extra_info;
        """
        with self.get_connection() as conn:
            conn.executemany(sql, messages)
        return len(messages), 0

    def search_messages(
        self,
        query: str,
        platform: Optional[str] = None,
        talker: Optional[str] = None,
        since: Optional[int] = None,
        until: Optional[int] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Performs full-text search over indexed messages with optional platform filter."""
        start_t = time.time()
        tokens = [t.strip() for t in query.replace('"', '""').split() if t.strip()]
        if not tokens:
            return {"hits": [], "total": 0, "elapsed_ms": 0.0}

        fts_match = " ".join(f'"{t}"' for t in tokens)
        where_clauses = ["messages_fts MATCH ?"]
        params: List[Any] = [fts_match]

        if platform and platform != "all":
            where_clauses.append("m.platform = ?")
            params.append(platform)
        if talker:
            where_clauses.append("m.talker = ?")
            params.append(talker)
        if since is not None:
            where_clauses.append("m.create_time >= ?")
            params.append(since)
        if until is not None:
            where_clauses.append("m.create_time <= ?")
            params.append(until)

        where_sql = " AND ".join(where_clauses)
        params.append(limit)

        sql = f"""
        SELECT 
            m.msg_key,
            m.platform,
            m.talker,
            m.create_time,
            m.is_sender,
            m.sender_display_name,
            m.message_type,
            m.parsed_content,
            m.media_path,
            m.media_name,
            snippet(messages_fts, 4, '<b>', '</b>', '...', 20) AS snippet_content,
            bm25(messages_fts) AS rank
        FROM messages_fts f
        JOIN messages m ON f.msg_key = m.msg_key
        WHERE {where_sql}
        ORDER BY rank ASC, m.create_time DESC
        LIMIT ?;
        """

        hits = []
        with self.get_connection() as conn:
            for row in conn.execute(sql, params).fetchall():
                hits.append(dict(row))

        elapsed_ms = round((time.time() - start_t) * 1000, 2)
        return {
            "query": query,
            "platform": platform or "all",
            "hits": hits,
            "total": len(hits),
            "elapsed_ms": elapsed_ms,
        }

    def find_media(
        self,
        query: str = "",
        platform: Optional[str] = None,
        kind: str = "file",
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Finds real local files across all platforms."""
        where_clauses = ["exists_on_disk = 1"]
        params: List[Any] = []

        if platform and platform != "all":
            where_clauses.append("platform = ?")
            params.append(platform)
        if query:
            where_clauses.append("file_name LIKE ?")
            params.append(f"%{query}%")
        if kind and kind != "all":
            where_clauses.append("kind = ?")
            params.append(kind)

        where_sql = " AND ".join(where_clauses)
        params.append(limit)

        sql = f"""
        SELECT platform, file_name, kind, file_size, local_path, updated_at
        FROM media_records
        WHERE {where_sql}
        ORDER BY updated_at DESC
        LIMIT ?;
        """
        with self.get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def get_chat_history(
        self,
        talker: str,
        platform: Optional[str] = None,
        limit: int = 50,
        from_time: Optional[int] = None,
        to_time: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieves messages for a specific conversation in chronological order."""
        where = ["talker = ?"]
        params: List[Any] = [talker]

        if platform and platform != "all":
            where.append("platform = ?")
            params.append(platform)
        if from_time is not None:
            where.append("create_time >= ?")
            params.append(from_time)
        if to_time is not None:
            where.append("create_time <= ?")
            params.append(to_time)

        where_sql = " AND ".join(where)
        params.append(limit)

        sql = f"""
        SELECT 
            msg_key, platform, talker, server_id, local_id, create_time, is_sender,
            sender_username, sender_display_name, message_type, parsed_content,
            media_path, media_name, media_size, extra_info
        FROM messages
        WHERE {where_sql}
        ORDER BY create_time ASC
        LIMIT ?;
        """

        with self.get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def get_statistics(self) -> Dict[str, Any]:
        """Returns statistics on the local warehouse grouped by platform."""
        with self.get_connection() as conn:
            total_msgs = conn.execute("SELECT count(*) FROM messages;").fetchone()[0]
            total_contacts = conn.execute("SELECT count(*) FROM contacts;").fetchone()[0]
            total_sessions = conn.execute("SELECT count(*) FROM sessions;").fetchone()[0]
            total_media = conn.execute("SELECT count(*) FROM media_records;").fetchone()[0]

            platforms_stats = {}
            for row in conn.execute("SELECT platform, count(*) FROM messages GROUP BY platform;").fetchall():
                platforms_stats[row[0]] = {"messages_count": row[1]}

            return {
                "db_path": self.db_path,
                "total_messages": total_msgs,
                "total_contacts": total_contacts,
                "total_sessions": total_sessions,
                "total_media_records": total_media,
                "by_platform": platforms_stats,
            }

    def get_checkpoint(self, platform: str, account_id: str) -> Optional[Dict[str, Any]]:
        sql = "SELECT platform, account_id, last_sync_time, newest_msg_time, messages_count, status, updated_at FROM sync_checkpoints WHERE platform = ? AND account_id = ?;"
        with self.get_connection() as conn:
            row = conn.execute(sql, (platform, account_id)).fetchone()
            return dict(row) if row else None

    def update_checkpoint(
        self,
        platform: str,
        account_id: str,
        last_sync_time: int,
        newest_msg_time: int,
        messages_count: int,
        status: str = "ok",
    ):
        now = int(time.time())
        sql = """
        INSERT INTO sync_checkpoints (platform, account_id, last_sync_time, newest_msg_time, messages_count, status, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(platform, account_id) DO UPDATE SET
            last_sync_time = excluded.last_sync_time,
            newest_msg_time = excluded.newest_msg_time,
            messages_count = excluded.messages_count,
            status = excluded.status,
            updated_at = excluded.updated_at;
        """
        with self.get_connection() as conn:
            conn.execute(sql, (platform, account_id, last_sync_time, newest_msg_time, messages_count, status, now))

    def record_sync_log(
        self,
        platform: str,
        account_id: str,
        trigger_type: str,
        status: str,
        new_messages: int = 0,
        elapsed_ms: float = 0.0,
        detail: str = "",
    ):
        now = int(time.time())
        sql = """
        INSERT INTO sync_logs (platform, account_id, trigger_type, status, new_messages, elapsed_ms, detail, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?);
        """
        with self.get_connection() as conn:
            conn.execute(sql, (platform, account_id, trigger_type, status, new_messages, elapsed_ms, detail, now))
