"""
WeChat process and data storage detection module.
Discovers running WeChat processes, data roots, and local accounts.
"""
from __future__ import annotations

import os
import re
import sys
import ctypes
import subprocess
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Optional, List

from .errors import WeChatNotRunningError, WeChatStorageNotFoundError, WeChatAccountAmbiguousError


@dataclass
class ProcessInfo:
    pid: int
    name: str
    exe_path: str
    working_set_kb: int
    command_line: str = ""


@dataclass
class AccountInfo:
    account_id: str
    clean_wxid: str
    root_path: str
    db_storage_path: str
    message_db_path: str
    contact_db_path: str
    last_modified: float
    is_active: bool


class WeChatDetector:
    """Detects WeChat process and storage locations on Windows."""

    @staticmethod
    def get_processes() -> List[ProcessInfo]:
        """Finds all running Weixin.exe and WeChatAppEx.exe processes."""
        processes: List[ProcessInfo] = []
        if sys.platform != "win32":
            return processes

        # Use WMIC/PowerShell or tasklist to query processes
        try:
            # Query via PowerShell to get PID, Path, CommandLine and WorkingSet
            cmd = (
                "Get-CimInstance Win32_Process | "
                "Where-Object { $_.Name -in 'Weixin.exe', 'WeChatAppEx.exe' } | "
                "Select-Object ProcessId, Name, ExecutablePath, CommandLine, WorkingSetSize | "
                "ConvertTo-Json -Compress"
            )
            out = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", cmd],
                capture_output=True,
                text=True,
                timeout=15,
                encoding="utf-8",
                errors="replace",
            ).stdout.strip()

            if out:
                import json
                raw_data = json.loads(out)
                if isinstance(raw_data, dict):
                    raw_data = [raw_data]
                for item in raw_data:
                    ws_kb = int((item.get("WorkingSetSize") or 0) / 1024)
                    processes.append(
                        ProcessInfo(
                            pid=int(item.get("ProcessId")),
                            name=str(item.get("Name") or ""),
                            exe_path=str(item.get("ExecutablePath") or ""),
                            working_set_kb=ws_kb,
                            command_line=str(item.get("CommandLine") or ""),
                        )
                    )
        except Exception:
            pass

        # Sort Weixin.exe first, ordered by working set size descending
        processes.sort(key=lambda p: (1 if p.name.lower() == "weixin.exe" else 0, p.working_set_kb), reverse=True)
        return processes

    @classmethod
    def get_weixin_pids(cls) -> List[int]:
        """Returns all Weixin.exe PIDs sorted by working set descending."""
        return [p.pid for p in cls.get_processes() if p.name.lower() == "weixin.exe"]

    @classmethod
    def get_main_weixin_pid(cls) -> Optional[int]:
        """Returns the PID of the primary Weixin.exe process."""
        pids = cls.get_weixin_pids()
        return pids[0] if pids else None

    @classmethod
    def detect_files_root(cls) -> str:
        """
        Discovers the 'xwechat_files' storage root path.
        Priority:
          1. CommandLine argument `--wechat-files-path` from WeChatAppEx.exe
          2. Common fallback paths (Documents, AppData, Drive roots)
        """
        # 1. Ask running client command line
        for p in cls.get_processes():
            if "--wechat-files-path" in p.command_line:
                m = re.search(r'--wechat-files-path\s*=\s*(?:"([^"]+)"|([^\s]+))', p.command_line)
                if m:
                    cand = (m.group(1) or m.group(2)).strip()
                    if cand and Path(cand).is_dir():
                        return str(Path(cand).resolve())

        # 2. Known standard paths + runtime drive scan (portable across machines)
        from hub.discovery import documents_dir, find_named_dirs, list_drives

        candidates = []
        user_profile = os.environ.get("USERPROFILE") or str(Path.home())
        appdata = os.environ.get("APPDATA")

        candidates.append(documents_dir() / "xwechat_files")
        candidates.append(Path(user_profile) / "Documents" / "xwechat_files")
        if appdata:
            candidates.append(Path(appdata) / "Tencent" / "xwechat" / "xwechat_files")
        candidates.extend(find_named_dirs(["xwechat_files"]))
        for drive in list_drives():
            candidates.append(Path(drive) / "WeChat Files" / "xwechat_files")

        for c in candidates:
            if c.is_dir():
                return str(c.resolve())

        raise WeChatStorageNotFoundError("未能自动定位到微信数据目录 (xwechat_files)，请确认微信已登录且数据目录存在。")

    @classmethod
    def list_accounts(cls, files_root: Optional[str] = None) -> List[AccountInfo]:
        """Scans and returns all accounts found under xwechat_files."""
        root = Path(files_root or cls.detect_files_root())
        if not root.is_dir():
            raise WeChatStorageNotFoundError(f"指定的微信根目录不存在: {root}")

        accounts: List[AccountInfo] = []
        for entry in root.iterdir():
            if not entry.is_dir() or entry.name in ("all_users", "Backup", "WMPF"):
                continue

            db_storage = entry / "db_storage"
            if not db_storage.is_dir():
                continue

            msg_db = db_storage / "message" / "message_0.db"
            contact_db = db_storage / "contact" / "contact.db"

            mtime = entry.stat().st_mtime
            clean_wxid = re.sub(r'_[0-9a-fA-F]{4}$', '', entry.name)

            accounts.append(
                AccountInfo(
                    account_id=entry.name,
                    clean_wxid=clean_wxid,
                    root_path=str(entry.resolve()),
                    db_storage_path=str(db_storage.resolve()),
                    message_db_path=str(msg_db.resolve()) if msg_db.exists() else "",
                    contact_db_path=str(contact_db.resolve()) if contact_db.exists() else "",
                    last_modified=mtime,
                    is_active=False,
                )
            )

        accounts.sort(key=lambda a: a.last_modified, reverse=True)
        if accounts:
            accounts[0].is_active = True
        return accounts

    @classmethod
    def resolve_target_account(cls, files_root: Optional[str] = None, target_account: Optional[str] = None) -> AccountInfo:
        """
        Resolves target account dynamically.
        Priority:
          1. Explicit target_account argument
          2. Environment variable WECHAT_TARGET_ACCOUNT
          3. Default: most recently modified active account
        """
        accounts = cls.list_accounts(files_root)
        if not accounts:
            raise WeChatStorageNotFoundError("在微信数据目录中未找到任何包含 db_storage 的有效账号。")

        target = target_account or os.environ.get("WECHAT_TARGET_ACCOUNT")

        if target:
            for acc in accounts:
                if acc.account_id == target or acc.clean_wxid == target:
                    return acc
            raise WeChatStorageNotFoundError(f"未找到指定的账号: {target}，可用账号: {[a.account_id for a in accounts]}")

        # If only one account, select it
        if len(accounts) == 1:
            return accounts[0]

        # By default pick the most recently modified active account
        return accounts[0]
