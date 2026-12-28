"""
Multi-Platform IM Synchronization Engine.
Unified incremental synchronization orchestrator across WeChat, DingTalk, and QQ/TIM.
Supports periodic automated passes and on-demand manual triggers.
"""
from __future__ import annotations

import time
import json
from pathlib import Path
from typing import Optional, Dict, Any, List

from hub.base import BaseChannelProvider
from hub.registry import PROVIDERS
from hub.storage.database import HubDatabase

OVERLAP_WINDOW_SECONDS = 300  # 5 minutes overlap for clock drift safety


class MultiIMSyncEngine:
    """Orchestrates multi-platform synchronization across WeChat, DingTalk, and QQ."""

    def __init__(self, db_path: Optional[str] = None):
        self.storage = HubDatabase(db_path)
        self.providers: Dict[str, BaseChannelProvider] = {
            name: cls() for name, cls in PROVIDERS.items()
        }

    def get_provider(self, platform: str) -> BaseChannelProvider:
        p = self.providers.get(platform.lower())
        if not p:
            raise ValueError(f"Unsupported platform: {platform}. Available: {list(self.providers.keys())}")
        return p

    def is_running(self, platform: str) -> bool:
        """Checks if the client process for the specified platform is active."""
        return self.get_provider(platform).is_running()

    def sync_single_platform(
        self,
        platform: str,
        target_account: Optional[str] = None,
        force: bool = False,
        trigger_type: str = "scheduled",
    ) -> Dict[str, Any]:
        """Performs incremental sync for a single platform."""
        start_t = time.time()
        provider = self.get_provider(platform)
        running = provider.is_running()

        if not running and not force:
            elapsed_ms = round((time.time() - start_t) * 1000, 2)
            self.storage.record_sync_log(
                platform=platform,
                account_id=target_account or "auto",
                trigger_type=trigger_type,
                status="skipped_stopped",
                new_messages=0,
                elapsed_ms=elapsed_ms,
                detail=f"{platform} 客户端未启动，自动跳过",
            )
            return {
                "platform": platform,
                "status": "skipped",
                "reason": "client_not_running",
                "message": f"{platform} 客户端未启动，按策略跳过本次同步",
                "elapsed_ms": elapsed_ms,
            }

        try:
            account = provider.resolve_account(target_account)
        except Exception as e:
            elapsed_ms = round((time.time() - start_t) * 1000, 2)
            self.storage.record_sync_log(
                platform=platform,
                account_id=target_account or "unknown",
                trigger_type=trigger_type,
                status="failed",
                elapsed_ms=elapsed_ms,
                detail=f"定位账号失败: {e}",
            )
            return {"platform": platform, "status": "failed", "error": str(e), "elapsed_ms": elapsed_ms}

        checkpoint = self.storage.get_checkpoint(platform, account.account_id)
        since_time = None
        if checkpoint and checkpoint.get("last_sync_time"):
            since_time = max(0, int(checkpoint["last_sync_time"]) - OVERLAP_WINDOW_SECONDS)

        try:
            # 1. Contacts
            contacts = provider.extract_contacts(account)
            contact_dicts = [
                {
                    "platform": c.platform,
                    "account_id": c.account_id,
                    "username": c.username,
                    "alias": c.extra.get("alias", ""),
                    "nickname": c.nickname,
                    "remark": c.remark,
                    "display_name": c.display_name,
                    "contact_type": c.contact_type,
                    "extra_info": json.dumps(c.extra, ensure_ascii=False),
                    "updated_at": int(time.time()),
                }
                for c in contacts
            ]
            self.storage.upsert_contacts(contact_dicts)

            # 2. Sessions
            sessions = provider.extract_sessions(account)
            session_dicts = [
                {
                    "platform": s.platform,
                    "account_id": s.account_id,
                    "session_id": s.session_id,
                    "display_name": s.display_name,
                    "last_message_time": s.last_message_time,
                    "summary": s.summary,
                    "unread_count": s.unread_count,
                    "is_pinned": s.is_pinned,
                    "updated_at": int(time.time()),
                }
                for s in sessions
            ]
            self.storage.upsert_sessions(session_dicts)

            # 3. Media
            media_records = provider.extract_media_records(account)
            media_dicts = [
                {
                    "platform": m.platform,
                    "account_id": m.account_id,
                    "md5": m.md5,
                    "kind": m.kind,
                    "file_name": m.file_name,
                    "file_size": m.file_size,
                    "local_path": m.local_path,
                    "exists_on_disk": m.exists_on_disk,
                    "dir1": "",
                    "dir2": "",
                    "updated_at": int(time.time()),
                }
                for m in media_records
            ]
            self.storage.upsert_media_records(media_dicts)

            # 4. Messages
            messages = provider.extract_messages(account, since_time=since_time)
            msg_dicts = [
                {
                    "msg_key": msg.msg_key,
                    "platform": msg.platform,
                    "account_id": msg.account_id,
                    "talker": msg.talker,
                    "server_id": msg.server_id,
                    "local_id": msg.local_id,
                    "create_time": msg.create_time,
                    "is_sender": msg.is_sender,
                    "sender_username": msg.sender_username,
                    "sender_display_name": msg.sender_display_name,
                    "message_type": msg.message_type,
                    "raw_content": msg.raw_content,
                    "parsed_content": msg.parsed_content,
                    "media_path": msg.media_path,
                    "media_name": msg.media_name,
                    "media_size": msg.media_size,
                    "extra_info": json.dumps(msg.extra_info, ensure_ascii=False),
                    "created_at": int(time.time()),
                }
                for msg in messages
            ]
            self.storage.upsert_messages(msg_dicts)

            sync_ts = int(time.time())
            elapsed_ms = round((time.time() - start_t) * 1000, 2)

            self.storage.update_checkpoint(
                platform=platform,
                account_id=account.account_id,
                last_sync_time=sync_ts,
                newest_msg_time=max([m.create_time for m in messages], default=sync_ts),
                messages_count=len(messages),
                status="ok",
            )

            self.storage.record_sync_log(
                platform=platform,
                account_id=account.account_id,
                trigger_type=trigger_type,
                status="success",
                new_messages=len(messages),
                elapsed_ms=elapsed_ms,
                detail=f"同步完成: 新增/更新消息 {len(messages)} 条, 联系人 {len(contacts)} 人, 媒体 {len(media_records)} 个",
            )

            return {
                "platform": platform,
                "status": "success",
                "account_id": account.account_id,
                "new_messages_synced": len(messages),
                "contacts_synced": len(contacts),
                "sessions_synced": len(sessions),
                "media_synced": len(media_records),
                "is_incremental": since_time is not None,
                "elapsed_ms": elapsed_ms,
            }

        except Exception as e:
            elapsed_ms = round((time.time() - start_t) * 1000, 2)
            self.storage.record_sync_log(
                platform=platform,
                account_id=account.account_id,
                trigger_type=trigger_type,
                status="failed",
                elapsed_ms=elapsed_ms,
                detail=f"同步执行错误: {e}",
            )
            return {"platform": platform, "status": "failed", "error": str(e), "elapsed_ms": elapsed_ms}

    def sync_all(self, force: bool = False, trigger_type: str = "scheduled") -> Dict[str, Any]:
        """Syncs all registered platforms (WeChat, DingTalk, QQ)."""
        start_t = time.time()
        results = {}
        for p in self.providers.keys():
            results[p] = self.sync_single_platform(platform=p, force=force, trigger_type=trigger_type)

        elapsed_ms = round((time.time() - start_t) * 1000, 2)
        stats = self.storage.get_statistics()
        return {
            "status": "completed",
            "trigger_type": trigger_type,
            "platforms": results,
            "warehouse_statistics": stats,
            "total_elapsed_ms": elapsed_ms,
        }
