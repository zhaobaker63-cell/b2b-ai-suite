"""End-to-end acceptance probe for Local Info Hub (read-only, prints no private content).

Usage:
  python tests/verify_all.py            # local warehouse + email folders
  python tests/verify_all.py --no-mail  # skip network email check
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-mail", action="store_true", help="跳过邮箱网络检查")
    args = ap.parse_args()

    import hub.mcp_server as server
    from hub.registry import CHANNELS

    start = time.time()
    checks: dict = {}

    # 1. Channels registered + auto-discovery report
    checks["channels_registered"] = sorted(CHANNELS.keys())
    diag = json.loads(server.hub_get_status())
    checks["hub_status"] = {
        "channels": {k: v.get("status") for k, v in diag.get("channels", {}).items() if isinstance(v, dict)},
        "email": diag.get("email", {}).get("status"),
    }

    # 2. Warehouse status
    status = json.loads(server.im_get_sync_status())
    stats = status["warehouse_statistics"]
    checks["warehouse"] = {
        "total_messages": stats["total_messages"],
        "by_platform": stats["by_platform"],
        "clients": status["client_processes"],
    }
    assert stats["total_messages"] > 0, "warehouse is empty"

    # 3. Cross-platform search
    search = json.loads(server.im_search_messages(query="确认", platform="all", limit=3))
    checks["search_messages"] = {"hits": search["total"]}

    # 4. Media lookup
    media = json.loads(server.im_find_media(platform="all", kind="file", limit=3))
    checks["find_media"] = {"files": media["total"]}

    # 5. Sessions + history
    sessions = json.loads(server.im_list_sessions(platform="all", limit=3))
    checks["list_sessions"] = {"total": sessions["total"]}
    if sessions.get("sessions"):
        first = sessions["sessions"][0]
        history = json.loads(
            server.im_get_chat_history(talker=first["session_id"], platform=first["platform"], limit=3)
        )
        checks["chat_history"] = {"talker_platform": first["platform"], "messages": history["total"]}

    # 6. Contacts
    contacts = json.loads(server.im_list_contacts(platform="all", limit=3))
    checks["list_contacts"] = {"total": contacts["total"]}

    # 7. Email folders (optional network)
    if not args.no_mail:
        folders = json.loads(server.mail_list_folders())
        if "error" in folders:
            checks["mail_folders"] = {"error": folders["error"]}
        else:
            names = [f["name"] for f in folders.get("folders", [])]
            checks["mail_folders"] = {"names": names}
            if "已发送" in names:
                sent = json.loads(server.mail_search(folder="已发送", limit=2))
                checks["mail_sent_search"] = {
                    "ok": "error" not in sent,
                    "total_matched": sent.get("total_matched"),
                }

    checks["elapsed_ms"] = round((time.time() - start) * 1000, 2)
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
