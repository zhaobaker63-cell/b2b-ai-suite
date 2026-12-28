"""Shared local SQL and configuration boundaries."""
import json
import re
from pathlib import Path
from uuid import uuid4

import pyodbc

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "AGENTS.md").is_file())
LEGACY_TARGET = "FTTXRUN_REAL_TEST_20261104"
CONNECTION = (r"DRIVER={ODBC Driver 18 for SQL Server};SERVER=lpc:localhost\SQLEXPRESS;"
              "Trusted_Connection=yes;Encrypt=yes;TrustServerCertificate=yes;")
pyodbc.pooling = False


def ident(value):
    if not value or len(value) > 128 or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid identifier")
    return "[" + value.replace("]", "]]") + "]"


def connect(database):
    if database != "master" and not re.fullmatch(r"CRM_AI_Copy_[0-9a-f]{32}", database):
        raise ValueError("Only generated local copies are accessible")
    return pyodbc.connect(CONNECTION + "DATABASE=" + database, autocommit=True, timeout=5)


def check_legacy_reader(cur, target):
    guard = cur.execute("""SELECT CASE WHEN SERVERPROPERTY('InstanceName')='SQLEXPRESS'
        AND DB_NAME()=? AND DATABASEPROPERTYEX(DB_NAME(),'Updateability')='READ_ONLY'
        AND USER_NAME()='crm_ai_reader' AND RIGHT(LOWER(ORIGINAL_LOGIN()),14)='\\crm_ai_reader'
        AND ORIGINAL_LOGIN()=SUSER_SNAME() AND IS_SRVROLEMEMBER('sysadmin')=0 AND IS_MEMBER('db_owner')=0
        AND NOT EXISTS(SELECT 1 FROM sys.login_token WHERE type='SERVER ROLE' AND name<>'public')
        AND NOT EXISTS(SELECT 1 FROM sys.user_token WHERE type='ROLE' AND name<>'public')
        AND HAS_PERMS_BY_NAME(NULL,NULL,'CONTROL SERVER')=0
        AND HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','CONTROL')=0 THEN 1 ELSE 0 END""", target or LEGACY_TARGET).fetchval()
    if guard != 1:
        raise PermissionError("Real mode requires the dedicated reader identity and local read-only copy")


def config(path):
    path = Path(path).resolve()
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    for key in ("data_dir", "backup_dir", "state_dir"):
        cfg[key] = (path.parent / cfg[key]).resolve()
        if not re.fullmatch(r"[A-Za-z]:", cfg[key].drive):
            raise ValueError(f"{key} must be on a local drive")
    if cfg["data_dir"].drive.upper() != "D:":
        raise ValueError("Use a D: data directory")
    if "crm_profile" in cfg:
        cfg["crm_profile"] = (path.parent / cfg["crm_profile"]).resolve()
    return cfg


def write_json(path, value):
    tmp = path.with_name(uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
