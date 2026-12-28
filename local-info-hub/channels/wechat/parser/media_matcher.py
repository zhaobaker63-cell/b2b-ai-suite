"""
Media matching and resolution engine.
Reads WeChat hardlink.db to map message attachments to exact physical disk files.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional, Dict, List, Any

from channels.wechat.core.reader import WeChatReader
from channels.wechat.core.key_scanner import WeChatKeyScanner
from channels.wechat.core.detector import AccountInfo

TABLE_MAPPINGS = {
    "file": ("file_hardlink_info_v4", "file/{d1}/{name}"),
    "video": ("video_hardlink_info_v4", "video/{d1}/{name}"),
    "image": ("image_hardlink_info_v4", "attach/{d2}/{d1}/Img/{name}"),
}


class MediaMatcher:
    """Resolves attachment hashes and metadata to real disk files via hardlink.db."""

    def __init__(self, account_info: AccountInfo):
        self.account_info = account_info
        self.account_root = Path(account_info.root_path)
        self.msg_root = self.account_root / "msg"
        self.hardlink_db_path = Path(account_info.db_storage_path) / "hardlink" / "hardlink.db"

        self._by_md5: Dict[str, Dict[str, Any]] = {}
        self._by_name: Dict[str, List[Dict[str, Any]]] = {}
        self._is_loaded = False

    def load_index(self) -> List[Dict[str, Any]]:
        """Reads hardlink.db and indexes all files, images and videos."""
        if self._is_loaded:
            return list(self._by_md5.values())

        if not self.hardlink_db_path.is_file():
            return []

        scanner = WeChatKeyScanner()
        reader = WeChatReader()
        all_records = []

        try:
            k, s, _ = scanner.resolve_key(str(self.hardlink_db_path))
            conn, cur = reader.connect(str(self.hardlink_db_path), k, s)

            # 1. Map dir2id table (rowid -> directory folder name, e.g. '2026-05')
            dirs = {}
            for rowid, name in cur.execute("SELECT rowid, username FROM dir2id;"):
                dirs[rowid] = str(name or "")

            now = int(time.time())

            # 2. Iterate each media type
            for kind, (tbl_name, path_tmpl) in TABLE_MAPPINGS.items():
                cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (tbl_name,))
                if not cur.fetchone():
                    continue

                sql = f"SELECT md5, type, file_name, file_size, dir1, dir2 FROM {tbl_name};"
                for md5, typ, name, size, d1, d2 in cur.execute(sql):
                    if not md5:
                        continue

                    dir1_str = dirs.get(d1, "")
                    dir2_str = dirs.get(d2, "")
                    file_name = str(name or "")
                    file_size = int(size or 0)

                    # Reconstruct relative path under msg/
                    rel_path = path_tmpl.format(d1=dir1_str, d2=dir2_str, name=file_name)
                    abs_path = self.msg_root / rel_path

                    exists = 1 if abs_path.is_file() else 0

                    record = {
                        "md5": md5.lower(),
                        "kind": kind,
                        "file_name": file_name,
                        "file_size": file_size,
                        "local_path": str(abs_path.resolve()) if exists else str(abs_path),
                        "exists_on_disk": exists,
                        "dir1": dir1_str,
                        "dir2": dir2_str,
                        "updated_at": now,
                    }

                    self._by_md5[record["md5"]] = record
                    self._by_name.setdefault(file_name.lower(), []).append(record)
                    all_records.append(record)

            conn.close()
        except Exception:
            pass
        finally:
            reader.cleanup()

        self._is_loaded = True
        return all_records

    def match_media(self, md5: Optional[str] = None, file_name: Optional[str] = None, file_size: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Finds matching media record by md5, or fallback by filename and size."""
        if not self._is_loaded:
            self.load_index()

        # 1. Match by MD5 (highest confidence)
        if md5:
            clean_md5 = md5.lower().strip()
            if clean_md5 in self._by_md5:
                return self._by_md5[clean_md5]

        # 2. Match by exact filename
        if file_name:
            candidates = self._by_name.get(file_name.lower().strip(), [])
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1 and file_size:
                for c in candidates:
                    if c["file_size"] == file_size:
                        return c
                return candidates[0]

        return None
