"""
Structured audit logger using local SQLite database.
Configure GATEWAY_AUDIT_DB via environment variable to store outside the repository.
"""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_AUDIT_DB = Path(os.environ.get("GATEWAY_AUDIT_DB", Path(__file__).resolve().parent / "private" / "audit.db"))


class AuditLogger:
    def __init__(self, db_path: Path = DEFAULT_AUDIT_DB):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    client_ip TEXT,
                    role TEXT,
                    tool_name TEXT NOT NULL,
                    args_hash TEXT,
                    args_summary TEXT,
                    authorized INTEGER NOT NULL,
                    status_code INTEGER NOT NULL,
                    reason TEXT,
                    duration_ms REAL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_logs(timestamp)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_role ON audit_logs(role)")
            conn.commit()
        finally:
            conn.close()

    def log(
        self,
        client_ip: str,
        role: Optional[str],
        tool_name: str,
        arguments: Optional[Dict[str, Any]],
        authorized: bool,
        status_code: int,
        reason: str,
        duration_ms: float = 0.0,
    ):
        raw_args_str = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False)
        args_hash = hashlib.sha256(raw_args_str.encode("utf-8")).hexdigest()[:16]
        summary = raw_args_str[:200] if len(raw_args_str) > 200 else raw_args_str
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO audit_logs (
                    timestamp, client_ip, role, tool_name, args_hash, args_summary,
                    authorized, status_code, reason, duration_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    client_ip,
                    role or "UNKNOWN",
                    tool_name,
                    args_hash,
                    summary,
                    1 if authorized else 0,
                    status_code,
                    reason,
                    duration_ms,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def get_recent_logs(self, limit: int = 50):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()
