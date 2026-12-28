"""
Local Info Hub command line interface.

Commands:
  python hubctl.py sync   [--platform all|wechat|dingtalk|qq] [--force] [--silent]
  python hubctl.py status [--platform all|wechat|dingtalk|qq]
  python hubctl.py channels
  python hubctl.py doctor
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hub.sync_engine import MultiIMSyncEngine

PLATFORM_CHOICES = ["all", "wechat", "dingtalk", "qq"]


def cmd_sync(args) -> int:
    engine = MultiIMSyncEngine()
    force = bool(args.force)
    trigger = "manual" if force else "scheduled"
    if args.platform == "all":
        res = engine.sync_all(force=force, trigger_type=trigger)
    else:
        res = engine.sync_single_platform(
            platform=args.platform, target_account=args.account, force=force, trigger_type=trigger
        )
    if not args.silent:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 1 if res.get("status") == "failed" else 0


def cmd_status(args) -> int:
    engine = MultiIMSyncEngine()
    stats = engine.storage.get_statistics()
    running_states = {p: engine.is_running(p) for p in ["wechat", "dingtalk", "qq"]}
    print(json.dumps({
        "client_running_states": running_states,
        "warehouse_statistics": stats,
    }, indent=2, ensure_ascii=False))
    return 0


def cmd_channels(_args) -> int:
    from hub.registry import CHANNELS

    rows = []
    for cid, spec in CHANNELS.items():
        rows.append({"id": cid, "label": spec.label, "description": spec.description})
    print(json.dumps({"channels": rows}, indent=2, ensure_ascii=False))
    return 0


def cmd_doctor(_args) -> int:
    from hub.doctor import collect_diagnostics

    report = collect_diagnostics()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Local Info Hub CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="执行一次增量同步（客户端未启动时自动跳过）")
    p_sync.add_argument("--platform", choices=PLATFORM_CHOICES, default="all")
    p_sync.add_argument("--account", default=None)
    p_sync.add_argument("--force", action="store_true", help="客户端未启动也强制同步")
    p_sync.add_argument("--silent", action="store_true", help="后台任务静默模式")
    p_sync.set_defaults(func=cmd_sync)

    p_status = sub.add_parser("status", help="查看同步状态与仓库统计")
    p_status.add_argument("--platform", choices=PLATFORM_CHOICES, default="all")
    p_status.set_defaults(func=cmd_status)

    p_channels = sub.add_parser("channels", help="列出已注册渠道")
    p_channels.set_defaults(func=cmd_channels)

    p_doctor = sub.add_parser("doctor", help="本机体检（不输出任何私密内容）")
    p_doctor.set_defaults(func=cmd_doctor)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
