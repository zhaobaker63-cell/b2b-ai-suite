"""Versioned per-user settings and Windows Credential Manager integration."""
import json
import os
import re
import socket
from hashlib import sha256
from pathlib import Path

from bridge_storage import write_json

APP_NAME = "CRMDataAssistant"
CONFIG_VERSION = 2
DRIVER = "ODBC Driver 18 for SQL Server"
FIELDS = {"backup_dir", "data_dir", "report_dir", "sql_instance", "reader_login", "adapter_profile",
          "driver", "existing_copy"}


def user_home():
    local = os.getenv("LOCALAPPDATA")
    if not local:
        raise RuntimeError("Windows LOCALAPPDATA 不可用")
    return (Path(local) / APP_NAME).resolve()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def instance_name(value):
    value = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_]{1,16}", value):
        raise ValueError("请选择本机实例名称，默认实例填 MSSQLSERVER")
    return value


def absolute_path(value, *, local=False):
    path = Path(value)
    if not value or not path.is_absolute() or (local and not re.fullmatch(r"[A-Za-z]:", path.drive)):
        raise ValueError("需要绝对目录路径，数据库目录必须位于本机磁盘")
    return str(path.resolve())


def reader_parts(login):
    domain, sep, user = login.strip().rpartition("\\")
    host = socket.gethostname()
    if not sep:
        domain = host
    if domain.casefold() not in {".", host.casefold()} or not user or any(c in user for c in "\\/;{}\x00\n\r"):
        raise ValueError("专用读取账号必须是本机 Windows 账号")
    return host, user


class SettingsStore:
    def __init__(self, home=None):
        self.home = Path(home).resolve() if home else user_home()
        self.path = self.home / "settings.json"

    def defaults(self):
        return {"version": CONFIG_VERSION, "sql_instance": "", "backup_dir": "", "data_dir": "",
                "report_dir": str(self.home / "reports"), "reader_login": "", "adapter_profile": "",
                "driver": DRIVER, "existing_copy": ""}

    def migrate(self, values):
        if not isinstance(values, dict) or type(values.get("version")) is not int:
            raise ValueError("配置版本缺失")
        if values["version"] not in {1, CONFIG_VERSION}:
            raise ValueError("配置版本与软件不兼容")
        if set(values) - FIELDS - {"version"}:
            raise ValueError("配置含未知字段或凭据字段")
        clean = {**self.defaults(), **values, "version": CONFIG_VERSION}
        if any(not isinstance(clean[name], str) for name in FIELDS):
            raise ValueError("配置字段格式无效")
        return clean

    def load(self):
        if not self.path.exists():
            return None
        data = read_json(self.path)
        migrated = self.migrate(data)
        if data != migrated:
            write_json(self.path, migrated)
        return migrated

    def clean(self, settings):
        values = self.migrate({**settings, "version": CONFIG_VERSION})
        values["sql_instance"] = instance_name(values["sql_instance"])
        for key in ("backup_dir", "data_dir", "report_dir", "adapter_profile"):
            values[key] = absolute_path(values[key], local=key == "data_dir")
        domain, user = reader_parts(values["reader_login"])
        values["reader_login"] = f"{domain}\\{user}"
        if not re.fullmatch(r"ODBC Driver (17|18) for SQL Server", values["driver"]):
            raise ValueError("请选择 Microsoft SQL Server ODBC Driver 17 或 18")
        if values["existing_copy"] and not re.fullmatch(r"[\w -]{1,128}", values["existing_copy"]):
            raise ValueError("已有本地副本名称无效")
        return values

    def save(self, values):
        self.home.mkdir(parents=True, exist_ok=True)
        write_json(self.path, self.clean(values))

    def import_template(self, path):
        payload = read_json(path)
        if not isinstance(payload, dict) or payload.get("kind") != APP_NAME or set(payload) != {"kind", "settings"}:
            raise ValueError("请选择CRM 数据更新助手的部署模板")
        return self.migrate(payload["settings"])

    def export_template(self, path, settings):
        values = self.migrate(settings)
        transferable = {key: values[key] for key in ("version", "driver", "sql_instance", "backup_dir", "data_dir", "report_dir")}
        write_json(Path(path), {"kind": APP_NAME, "settings": transferable})


class CredentialStore:
    def __init__(self, home):
        self.scope = sha256(str(home).casefold().encode()).hexdigest()[:16]

    def target(self, login):
        digest = sha256(login.casefold().encode()).hexdigest()
        return f"{APP_NAME}/{self.scope}/{digest}"

    def save(self, login, password):
        import win32cred
        win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": self.target(login),
                            "UserName": login, "CredentialBlob": password,
                            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)

    def password(self, login):
        import pywintypes
        import win32cred
        try:
            record = win32cred.CredRead(self.target(login), win32cred.CRED_TYPE_GENERIC, 0)
        except pywintypes.error as exc:
            if exc.winerror == 1168:
                return None
            raise
        blob = record["CredentialBlob"]
        return blob.decode("utf-16-le").rstrip("\0") if isinstance(blob, bytes) else blob
