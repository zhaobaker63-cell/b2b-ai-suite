"""
Abstract channel provider contract shared by every local information channel.

A channel adapter (WeChat / DingTalk / QQ-TIM) implements BaseChannelProvider:
process sensing, account discovery, and normalized data extraction.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any


@dataclass
class IMAccountInfo:
    platform: str  # 'wechat', 'dingtalk', 'qq'
    account_id: str
    display_name: str
    root_path: str
    db_storage_path: str
    is_active: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class IMContact:
    platform: str
    account_id: str
    username: str
    nickname: str
    remark: str
    display_name: str
    contact_type: str  # 'user', 'chatroom', 'gh', 'org_member'
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class IMSession:
    platform: str
    account_id: str
    session_id: str
    display_name: str
    last_message_time: int
    summary: str
    unread_count: int = 0
    is_pinned: int = 0


@dataclass
class IMMessage:
    platform: str
    account_id: str
    msg_key: str
    talker: str
    server_id: str
    local_id: int
    create_time: int
    is_sender: int
    sender_username: str
    sender_display_name: str
    message_type: str  # 'text', 'image', 'file', 'voice', 'video', 'emoji', 'link', 'card', 'system', 'other'
    raw_content: str
    parsed_content: str
    media_path: Optional[str] = None
    media_name: Optional[str] = None
    media_size: Optional[int] = None
    extra_info: Dict[str, Any] = field(default_factory=dict)


@dataclass
class IMMediaRecord:
    platform: str
    account_id: str
    md5: str
    kind: str  # 'file', 'video', 'image', 'audio'
    file_name: str
    file_size: int
    local_path: str
    exists_on_disk: int


class BaseChannelProvider(ABC):
    """Abstract interface that every channel adapter must implement."""

    @property
    @abstractmethod
    def platform_name(self) -> str:
        """Returns the platform key ('wechat', 'dingtalk', 'qq')."""
        pass

    @abstractmethod
    def is_running(self) -> bool:
        """Returns True if the client process is currently running on Windows."""
        pass

    @abstractmethod
    def list_accounts(self) -> List[IMAccountInfo]:
        """Discovers and returns all local account profiles."""
        pass

    @abstractmethod
    def resolve_account(self, target_account: Optional[str] = None) -> IMAccountInfo:
        """Resolves the single target account to operate on."""
        pass

    @abstractmethod
    def extract_contacts(self, account: IMAccountInfo) -> List[IMContact]:
        """Extracts normalized contacts/members for the account."""
        pass

    @abstractmethod
    def extract_sessions(self, account: IMAccountInfo) -> List[IMSession]:
        """Extracts active sessions/conversations for the account."""
        pass

    @abstractmethod
    def extract_media_records(self, account: IMAccountInfo) -> List[IMMediaRecord]:
        """Extracts attachments and local file mapping."""
        pass

    @abstractmethod
    def extract_messages(
        self,
        account: IMAccountInfo,
        since_time: Optional[int] = None,
        limit_per_session: Optional[int] = None,
    ) -> List[IMMessage]:
        """Extracts normalized messages, supporting incremental filtering by since_time."""
        pass


# Backward-compatible alias for code written against the original name.
BaseIMProvider = BaseChannelProvider
