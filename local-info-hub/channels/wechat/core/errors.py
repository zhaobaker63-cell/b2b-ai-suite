"""
Unified exception classes for WeChat core data access layer.
"""

class WeChatCoreError(Exception):
    """Base exception for WeChat core operations."""
    pass

class WeChatNotRunningError(WeChatCoreError):
    """Raised when Weixin.exe or related processes are not running."""
    pass

class WeChatStorageNotFoundError(WeChatCoreError):
    """Raised when WeChat data root or db_storage cannot be located."""
    pass

class WeChatAccountAmbiguousError(WeChatCoreError):
    """Raised when multiple accounts exist and none is explicitly selected."""
    def __init__(self, message: str, candidates: list):
        super().__init__(message)
        self.candidates = candidates

class KeyScanFailedError(WeChatCoreError):
    """Raised when memory scanning fails to find a valid database key."""
    pass

class DatabaseHMACFailedError(WeChatCoreError):
    """Raised when the derived key fails HMAC authentication on the target database."""
    pass

class DatabaseLockRiskError(WeChatCoreError):
    """Raised when an operation risks placing a lock on the live WeChat database."""
    pass
