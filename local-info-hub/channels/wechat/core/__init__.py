"""WeChat core access layer — read-only SQLCipher driver for Windows WeChat 4.x."""

from .errors import (
    WeChatCoreError,
    WeChatNotRunningError,
    WeChatStorageNotFoundError,
    WeChatAccountAmbiguousError,
    KeyScanFailedError,
    DatabaseHMACFailedError,
    DatabaseLockRiskError,
)
from .detector import WeChatDetector, AccountInfo, ProcessInfo
from .key_scanner import WeChatKeyScanner, verify_raw_key_native, derive_key_from_salt
from .reader import WeChatReader

__all__ = [
    "WeChatCoreError",
    "WeChatNotRunningError",
    "WeChatStorageNotFoundError",
    "WeChatAccountAmbiguousError",
    "KeyScanFailedError",
    "DatabaseHMACFailedError",
    "DatabaseLockRiskError",
    "WeChatDetector",
    "AccountInfo",
    "ProcessInfo",
    "WeChatKeyScanner",
    "verify_raw_key_native",
    "derive_key_from_salt",
    "WeChatReader",
]
