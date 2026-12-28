"""Non-intrusive self check for Local Info Hub (no private content is printed)."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List

from hub.paths import CACHE_DIR, DATA_DIR, DB_PATH, MAIL_CONFIG_PATH, ROOT


def _channel_entry(spec) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"label": spec.label}
    try:
        provider = spec.provider()
        running = bool(provider.is_running())
        accounts = provider.list_accounts()
        entry["client_running"] = running
        entry["accounts"] = len(accounts)
        if accounts:
            entry["active_account"] = accounts[0].account_id
            entry["data_root"] = accounts[0].root_path
            entry["status"] = "ready"
        elif not running:
            entry["status"] = "client_not_running"
            entry["guidance"] = f"未检测到{spec.label}客户端进程：请先启动并登录{spec.label}，再调用 im_trigger_sync。"
        else:
            entry["status"] = "not_found"
            entry["guidance"] = (
                f"已检测到{spec.label}进程，但未在常见目录找到本地数据："
                "请确认客户端已完成登录并允许本地数据存储；也可用环境变量指定数据目录。"
            )
    except Exception as e:  # pragma: no cover - diagnostics only
        entry["status"] = "error"
        entry["error"] = str(e)
    return entry


def collect_diagnostics() -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(ROOT),
        "paths": {
            "data_dir": str(DATA_DIR),
            "cache_dir": str(CACHE_DIR),
            "db_path": str(DB_PATH),
            "db_exists": DB_PATH.is_file(),
            "db_size_mb": round(DB_PATH.stat().st_size / 1024 / 1024, 2) if DB_PATH.is_file() else 0,
        },
        "channels": {},
        "email": {},
    }

    # ---- local IM channels ----
    try:
        from hub.registry import CHANNELS

        for cid, spec in CHANNELS.items():
            report["channels"][cid] = _channel_entry(spec)
    except Exception as e:
        report["channels"]["error"] = str(e)

    # ---- warehouse statistics ----
    try:
        from hub.storage.database import HubDatabase

        report["warehouse"] = HubDatabase(str(DB_PATH)).get_statistics()
    except Exception as e:
        report["warehouse"] = {"error": str(e)}

    # ---- email channel ----
    try:
        from channels.email import EmailChannel

        report["email"] = EmailChannel().status()
    except Exception as e:
        report["email"] = {"status": "error", "error": str(e), "config_path": str(MAIL_CONFIG_PATH)}

    # ---- next steps ----
    steps: List[str] = []
    for cid, info in report["channels"].items():
        if isinstance(info, dict) and info.get("status") not in ("ready", None):
            steps.append(f"[{cid}] {info.get('guidance', '')}")
    email_info = report.get("email", {})
    if not email_info.get("configured"):
        steps.append("[email] 邮箱通道尚未适配授权：" + "；".join(email_info.get("operator_actions", [])))
    if not steps:
        steps.append("全部渠道已就绪，可直接调用 im_* / mail_* 工具。")
    report["next_steps"] = steps

    return report
