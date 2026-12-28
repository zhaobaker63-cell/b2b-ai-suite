"""Non-sensitive configuration loading and strict read-only validation."""
from __future__ import annotations

import json
from pathlib import Path
import re


class ConfigError(RuntimeError):
    pass


DEFAULT_ALLOWED_FOLDERS = ["INBOX", "已发送"]
DEFAULT_CREDENTIAL_TARGET = "LocalInfoHubMail"
DEFAULT_IMAP_PORT = 993
DEFAULT_MAX_MESSAGE_BYTES = 10485760  # 10 MB
DEFAULT_MAX_BODY_CHARS = 16000        # 防止超大邮件正文刷爆模型上下文
DEFAULT_DATE_WINDOW_MONTHS = 24       # 默认限制过去 24 个月
_IMAP_HOST_PATTERN = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$|^localhost$"
)


def _bounded_int(raw: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(raw.get(key, default))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{key} 必须是整数") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{key} 必须在 {minimum}-{maximum} 范围内")
    return value


def load_config(path: str | Path | None = None) -> dict:
    """加载配置并严格校验，决不从文件读取密码或授权码。"""
    if path is None:
        # 只接受当前用户的固定配置位置，禁止工作目录中的 config.json 劫持连接目标。
        source = (Path.home() / ".local-info-hub" / "config.json").resolve()
        if not source.is_file():
            raise ConfigError("未找到配置文件。请先运行一键配置向导，或显式传入 --config。")
    else:
        source = Path(path).resolve()

    if not source.is_file():
        raise ConfigError(f"配置文件不存在: {source}")
    if source.stat().st_size > 65536:
        raise ConfigError("配置文件异常偏大")

    try:
        raw = json.loads(source.read_text(encoding="utf-8-sig"))
    except Exception as e:
        raise ConfigError(f"配置文件 JSON 格式错误: {e}") from e

    if not isinstance(raw, dict):
        raise ConfigError("配置文件必须是 JSON 对象")

    # 拒绝任何明文密码/授权码出现在配置中
    for forbidden in ("password", "secret", "auth_code", "token", "credential"):
        if forbidden in raw:
            raise ConfigError(f"安全违规：配置文件严禁包含敏感凭证字段 '{forbidden}'，密码只能保存在系统凭据管理器中")

    mailbox = raw.get("mailbox")
    if not isinstance(mailbox, str) or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", mailbox):
        raise ConfigError("mailbox 必须是合法的邮箱地址")

    imap_host = raw.get("imap_host")
    if not isinstance(imap_host, str) or not imap_host or len(imap_host) > 255:
        raise ConfigError("imap_host 不能为空")
    imap_host = imap_host.strip().lower().rstrip(".")
    if not _IMAP_HOST_PATTERN.match(imap_host):
        raise ConfigError("imap_host 必须是合法的域名或 IPv4 地址（不含协议前缀或路径）")

    imap_port = _bounded_int(raw, "imap_port", DEFAULT_IMAP_PORT, 1, 65535)

    allowed_folders = raw.get("allowed_folders", DEFAULT_ALLOWED_FOLDERS)
    if not isinstance(allowed_folders, list) or not all(isinstance(f, str) and f for f in allowed_folders):
        raise ConfigError("allowed_folders 必须是非空字符串数组")

    credential_target = str(raw.get("credential_target", DEFAULT_CREDENTIAL_TARGET)).strip()
    if not credential_target or len(credential_target) > 128:
        raise ConfigError("credential_target 长度必须在 1-128 字符之间")

    return {
        "config_path": str(source),
        "mailbox": mailbox,
        "imap_host": imap_host,
        "imap_port": imap_port,
        "allowed_folders": allowed_folders,
        "credential_target": credential_target,
        "max_message_bytes": _bounded_int(raw, "max_message_bytes", DEFAULT_MAX_MESSAGE_BYTES, 1024, 25 * 1024 * 1024),
        "max_body_chars": _bounded_int(raw, "max_body_chars", DEFAULT_MAX_BODY_CHARS, 500, 50000),
        "date_window_months": _bounded_int(raw, "date_window_months", DEFAULT_DATE_WINDOW_MONTHS, 1, 120),
    }
