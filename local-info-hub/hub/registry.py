"""
Channel registry — the single place where local channels are declared.

Each channel lives in its own package under ``channels/`` and exposes one
provider class implementing ``hub.base.BaseChannelProvider``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Type

from hub.base import BaseChannelProvider

from channels.dingtalk import DingTalkProvider
from channels.qq_tim import QQProvider
from channels.wechat import WeChatProvider


@dataclass(frozen=True)
class ChannelSpec:
    id: str
    label: str
    provider: Type[BaseChannelProvider]
    description: str


CHANNELS: Dict[str, ChannelSpec] = {
    "wechat": ChannelSpec(
        id="wechat",
        label="微信",
        provider=WeChatProvider,
        description="Windows 微信 4.x 本地加密数据库只读解析（SQLCipher 密钥扫描 + 媒体文件映射）",
    ),
    "dingtalk": ChannelSpec(
        id="dingtalk",
        label="钉钉",
        provider=DingTalkProvider,
        description="Windows 钉钉本地数据库只读解析（AES-128-ECB 页解密 + 128 分片消息 + 组织通讯录）",
    ),
    "qq": ChannelSpec(
        id="qq",
        label="QQ/TIM",
        provider=QQProvider,
        description="Windows QQ/TIM 本地数据库只读解析（XXTEA 页解密 + 索引库会话 + 接收文件）",
    ),
}

# Platform key -> provider class (consumed by hub.sync_engine)
PROVIDERS: Dict[str, Type[BaseChannelProvider]] = {cid: spec.provider for cid, spec in CHANNELS.items()}


def list_channels() -> Dict[str, ChannelSpec]:
    return dict(CHANNELS)
