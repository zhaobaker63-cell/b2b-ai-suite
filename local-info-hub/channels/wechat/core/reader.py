"""
Safe read-only SQLite/SQLCipher connection manager for WeChat databases.
Guarantees zero lock collision and zero -wal/-shm sidecar creation in WeChat directories.
"""
from __future__ import annotations

import os
import shutil
import atexit
import tempfile
import urllib.parse
from pathlib import Path
from typing import Optional, Tuple, List, Set, Any

from .errors import DatabaseLockRiskError

try:
    from sqlcipher3 import dbapi2 as sqlcipher
except ImportError:
    sqlcipher = None


class WeChatReader:
    """Safe, strictly read-only reader for WeChat encrypted databases."""

    def __init__(self, temp_dir: Optional[Path] = None):
        self._temp_dirs: List[str] = []
        from hub.paths import CACHE_DIR
        self._temp_root = temp_dir or (CACHE_DIR / "tmp_reads")
        self._temp_root.mkdir(parents=True, exist_ok=True)
        atexit.register(self.cleanup)

    def cleanup(self):
        """Removes temporary snapshots created during read operations."""
        while self._temp_dirs:
            t = self._temp_dirs.pop()
            shutil.rmtree(t, ignore_errors=True)

    @staticmethod
    def _require_sqlcipher():
        global sqlcipher
        if sqlcipher is None:
            try:
                from sqlcipher3 import dbapi2 as sc
                sqlcipher = sc
            except ImportError as e:
                raise RuntimeError("未检测到 sqlcipher3 模块，请在 venv 中安装 sqlcipher3-wheels") from e
        return sqlcipher

    @staticmethod
    def readonly_uri(path: Path | str) -> str:
        """Constructs an immutable read-only SQLite URI."""
        resolved = str(Path(path).resolve())
        # SQLite URI format on Windows: replace backslashes or quote
        quoted = urllib.parse.quote(resolved.replace("\\", "/"))
        return f"file:///{quoted}?mode=ro&immutable=1"

    def connect(self, db_path: str, key_hex: str, salt_hex: str):
        """
        Connects to an encrypted WeChat database with strict read-only safety.
        Returns: (connection, cursor)
        """
        sc = self._require_sqlcipher()
        src = Path(db_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"数据库文件不存在: {src}")

        wal = Path(str(src) + "-wal")
        conn = None

        if not wal.exists():
            # Invariant 1: No active WAL file, direct read with immutable=1 (100% zero-lock)
            uri = self.readonly_uri(src)
            conn = sc.connect(uri, uri=True)
        else:
            # Invariant 2: Active WAL file exists! Reading directly would leave -shm or lock.
            # Create a private temporary snapshot of the database and its WAL/SHM sidecars.
            tmp_dir = tempfile.mkdtemp(prefix="wx_snapshot_", dir=str(self._temp_root))
            self._temp_dirs.append(tmp_dir)

            dest_db = Path(tmp_dir) / src.name
            shutil.copy2(src, dest_db)

            # Copy WAL and SHM sidecars if present
            for ext in ("-wal", "-shm"):
                sidecar = Path(str(src) + ext)
                if sidecar.exists():
                    shutil.copy2(sidecar, Path(tmp_dir) / (src.name + ext))

            conn = sc.connect(str(dest_db))

        cur = conn.cursor()
        raw_key = f"x'{key_hex}{salt_hex}'"
        cur.execute(f'PRAGMA key = "{raw_key}";')

        # Verification probe: test reading sqlite_master
        cur.execute("SELECT count(*) FROM sqlite_master;")
        return conn, cur

    @staticmethod
    def list_tables(cursor) -> List[str]:
        """Lists all table names in the database."""
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;")
        return [row[0] for row in cursor.fetchall()]

    @staticmethod
    def get_table_columns(cursor, table_name: str) -> Set[str]:
        """Returns column names for a specific table."""
        try:
            cursor.execute(f'PRAGMA table_info("{table_name}");')
            return {row[1] for row in cursor.fetchall()}
        except Exception:
            return set()

    @staticmethod
    def discover_shards(storage_dir: str) -> List[str]:
        """Discovers all message_*.db shards under message/ directory."""
        msg_dir = Path(storage_dir) / "message"
        if not msg_dir.is_dir():
            return []
        shards = []
        for p in sorted(msg_dir.glob("message_*.db")):
            if p.name.lower() not in ("message_fts.db", "message_resource.db"):
                shards.append(str(p.resolve()))
        return shards
