"""
Email channel adapter.

Wraps the standalone ``mailbox_mcp`` read-only IMAP service so the hub MCP server
can expose ``mail_*`` tools from the same endpoint as the local IM channels.
Configuration stays in the user profile (``~/.local-info-hub/config.json``) and the
authorization code stays in Windows Credential Manager — nothing is hard-coded.

If the mailbox is not configured yet, every mail tool returns a structured
``not_configured`` payload with step-by-step operator instructions instead of a raw error.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from hub.paths import MAIL_CONFIG_PATH

from channels.email.mailbox_mcp.tools import TOOLS as EMAIL_TOOLS


def setup_guidance(reason: str = "") -> Dict[str, Any]:
    """Actionable instructions returned when the mailbox is not authorized yet."""
    return {
        "status": "not_configured",
        "channel": "email",
        "message": "邮箱通道尚未完成只读授权适配，请操作者按以下步骤完成只读授权后再重试。",
        "reason": reason,
        "operator_actions": [
            "1. 在项目根目录打开终端，运行：.venv\\Scripts\\python.exe -m channels.email.mailbox_mcp setup",
            "2. 按提示输入邮箱地址、IMAP 服务器地址（如 imap.example.com，端口 993/SSL）",
            "3. 输入客户端授权码/应用专用密码（仅加密保存到 Windows 凭据管理器，不写入任何文件）",
            "4. 运行 .venv\\Scripts\\python.exe -m channels.email.mailbox_mcp check 验证只读连通性",
            "5. 完成后重新调用 mail_list_folders 或 mail_search",
        ],
        "config_path": str(MAIL_CONFIG_PATH),
        "docs": "channels/email/docs/SETUP.md",
    }


class EmailChannel:
    """Lazy, read-only email channel."""

    platform = "email"
    label = "邮箱"

    def __init__(self, config_path: Optional[Path | str] = None):
        self.config_path = Path(config_path) if config_path else MAIL_CONFIG_PATH
        self._dispatcher = None

    def available(self) -> bool:
        return self.config_path.is_file()

    def status(self) -> Dict[str, Any]:
        """Returns configuration status without touching the network."""
        if not self.config_path.is_file():
            info = setup_guidance(f"未找到配置文件: {self.config_path}")
            info["configured"] = False
            return info
        try:
            from channels.email.mailbox_mcp.config import load_config

            cfg = load_config(self.config_path)
            return {
                "status": "configured",
                "configured": True,
                "mailbox": cfg["mailbox"],
                "imap_host": cfg["imap_host"],
                "imap_port": cfg["imap_port"],
                "allowed_folders": cfg["allowed_folders"],
                "config_path": str(self.config_path),
            }
        except Exception as e:
            info = setup_guidance(str(e))
            info["configured"] = False
            return info

    def _get_dispatcher(self):
        if self._dispatcher is None:
            from channels.email.mailbox_mcp.config import load_config
            from channels.email.mailbox_mcp.credentials import read_credential
            from channels.email.mailbox_mcp.imap_reader import MailReader
            from channels.email.mailbox_mcp.tools import ToolDispatcher

            if not self.config_path.is_file():
                raise FileNotFoundError(
                    f"未找到邮箱配置文件: {self.config_path}。请先运行邮箱只读授权配置向导。"
                )
            config = load_config(self.config_path)
            target = config["credential_target"]
            reader = MailReader(config, lambda: read_credential(target))
            self._dispatcher = ToolDispatcher(reader)
        return self._dispatcher

    def call(self, name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            return self._get_dispatcher().call_tool(name, args or {})
        except Exception as e:
            # Missing config / missing credential / invalid config → operator guidance
            try:
                from channels.email.mailbox_mcp.config import ConfigError
                from channels.email.mailbox_mcp.credentials import SecurityError
            except Exception:  # pragma: no cover
                ConfigError = SecurityError = ()  # type: ignore
            if isinstance(e, (FileNotFoundError, ConfigError, SecurityError)):
                return setup_guidance(str(e))
            raise
