"""Local SQL Server discovery, integrated authentication and restore safeguards."""
import re
import winreg
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID

import pyodbc

from backup_engine import execute, stable_file
from bridge_storage import ident, literal
from crm_updater_gui.config import instance_name, reader_parts

pyodbc.pooling = False
COPY_NAME = re.compile(r"CRM_AI_Copy_[0-9a-f]{32}\Z")


def discover_instances():
    import win32service as svc

    instances = {}
    key = r"SOFTWARE\Microsoft\Microsoft SQL Server\Instance Names\SQL"
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ | view) as names:
                for index in range(winreg.QueryInfoKey(names)[1]):
                    name, instance_id, _ = winreg.EnumValue(names, index)
                    instances[name.upper()] = (instance_id, view)
        except FileNotFoundError:
            continue
    if not instances:
        return []
    result = []
    manager = svc.OpenSCManager(None, None, svc.SC_MANAGER_CONNECT)
    try:
        for name, (instance_id, view) in sorted(instances.items()):
            version = None
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\Microsoft SQL Server\{instance_id}\Setup", 0, winreg.KEY_READ | view) as setup:
                    version = winreg.QueryValueEx(setup, "Version")[0]
            except OSError:
                pass
            service = "MSSQLSERVER" if name == "MSSQLSERVER" else f"MSSQL${name}"
            try:
                handle = svc.OpenService(manager, service, svc.SERVICE_QUERY_STATUS)
                try:
                    state = {svc.SERVICE_RUNNING: "RUNNING", svc.SERVICE_STOPPED: "STOPPED"}.get(svc.QueryServiceStatus(handle)[1], "PENDING")
                finally:
                    svc.CloseServiceHandle(handle)
            except OSError:
                state = "UNKNOWN"
            result.append({"name": name, "version": version, "state": state})
    finally:
        svc.CloseServiceHandle(manager)
    return result


@contextmanager
def reader_identity(login, password):
    import win32api
    import win32con
    import win32security

    domain, user = reader_parts(login)
    if not password:
        if win32api.GetUserName().casefold() != user.casefold():
            raise PermissionError("请在配置向导提供专用 Windows 读取账号的凭据")
        yield
        return
    try:
        token = win32security.LogonUser(user, domain, password, win32con.LOGON32_LOGON_NETWORK, win32con.LOGON32_PROVIDER_DEFAULT)
    except OSError:
        raise PermissionError("Windows 专用读取账号验证失败") from None
    try:
        win32security.ImpersonateLoggedOnUser(token)
        try:
            yield
        finally:
            win32security.RevertToSelf()
    finally:
        token.Close()


class LocalSQLServer:
    def __init__(self, settings, source_database, password=None):
        self.settings = settings
        self.instance = instance_name(settings["sql_instance"])
        self.source_database = source_database
        self.password = password

    def approved_copy(self, database):
        return (isinstance(database, str) and bool(re.fullmatch(r"[\w -]{1,128}", database))
                and database.casefold() != self.source_database.casefold()
                and database.casefold() not in {"master", "model", "msdb", "tempdb"}
                and (bool(COPY_NAME.fullmatch(database)) or database == self.settings.get("existing_copy")))

    def _connect(self, database):
        if database != "master" and not self.approved_copy(database):
            raise PermissionError("只连接此软件验证的本地副本")
        driver = self.settings["driver"]
        if not re.fullmatch(r"ODBC Driver (17|18) for SQL Server", driver):
            raise ValueError("无效的 SQL Server 驱动")
        server = "lpc:localhost" + ("\\" + self.instance if self.instance != "MSSQLSERVER" else "")
        return pyodbc.connect(f"DRIVER={{{driver}}};SERVER={server};DATABASE={{{database}}};"
                             "Trusted_Connection=yes;Encrypt=yes;TrustServerCertificate=yes;",
                             autocommit=True, timeout=5)

    def check_instance(self, cursor):
        row = cursor.execute("""SELECT COALESCE(CONVERT(nvarchar(128),SERVERPROPERTY('InstanceName')),'MSSQLSERVER'),
            CONNECTIONPROPERTY('net_transport'), CONVERT(varchar(32),SERVERPROPERTY('ProductVersion')),
            CONVERT(int,SERVERPROPERTY('EngineEdition')),
            COALESCE(HAS_PERMS_BY_NAME(NULL,NULL,'CREATE ANY DATABASE'),0),
            CONVERT(nvarchar(4000),SERVERPROPERTY('InstanceDefaultDataPath'))""").fetchone()
        if not row or row[0].upper() != self.instance or str(row[1]).casefold() != "shared memory":
            raise PermissionError("实例连接未通过本机共享内存验证")
        return row

    def operator(self, database="master", *, timeout=90):
        db = self._connect(database)
        try:
            db.timeout = timeout
            self.check_instance(db.cursor())
            return db
        except Exception:
            db.close()
            raise

    def reader(self, database):
        with reader_identity(self.settings["reader_login"], self.password):
            return self._connect(database)

    def reader_guard(self, cursor, database):
        self.check_instance(cursor)
        ok = cursor.execute("""SELECT CASE WHEN DB_NAME()=? AND DATABASEPROPERTYEX(DB_NAME(),'Status')='ONLINE'
            AND DATABASEPROPERTYEX(DB_NAME(),'Updateability')='READ_ONLY'
            AND LOWER(ORIGINAL_LOGIN())=LOWER(?) AND ORIGINAL_LOGIN()=SUSER_SNAME()
            AND USER_NAME() NOT IN ('dbo','guest','public')
            AND IS_SRVROLEMEMBER('sysadmin')=0 AND IS_MEMBER('db_owner')=0
            AND NOT EXISTS(SELECT 1 FROM sys.login_token WHERE type='SERVER ROLE' AND name<>'public')
            AND NOT EXISTS(SELECT 1 FROM sys.user_token WHERE type='ROLE' AND name<>'public')
            AND HAS_PERMS_BY_NAME(NULL,NULL,'CONTROL SERVER')=0
            AND HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','CONTROL')=0 THEN 1 ELSE 0 END""",
            database, self.settings["reader_login"]).fetchval()
        if ok != 1:
            raise PermissionError("读取身份或副本只读校验失败")

    def check_reader(self, database, required):
        try:
            with closing(self.reader(database)) as db:
                db.timeout = 10
                cur = db.cursor()
                self.reader_guard(cur, database)
                for privilege in ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL", "CREATE TABLE", "EXECUTE"):
                    if cur.execute("SELECT HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE',?)", privilege).fetchval() != 0:
                        raise PermissionError("专用读取账号在候选库中权限过高")
                for table, columns in required.items():
                    schema, name = table.split(".")
                    col_sql = ",".join(ident(col) for col in columns)
                    cur.execute(f"SELECT TOP (0) {col_sql} FROM {ident(schema)}.{ident(name)}").fetchall()
                    for privilege in ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL"):
                        if cur.execute("SELECT HAS_PERMS_BY_NAME(?,'OBJECT',?)", table, privilege).fetchval() != 0:
                            raise PermissionError("专用读取账号有对象写入权限")
        except pyodbc.Error:
            raise PermissionError("专用账号无法连接副本或未获已审核列的读取权限") from None


def backup_headers(cursor, path, directory, profile):
    if path.resolve().parent != directory or path.is_symlink():
        raise ValueError("备份文件不在指定目录中")
    rows = cursor.execute("RESTORE HEADERONLY FROM DISK=" + literal(path)).fetchall()
    return [h for h in rows if (h.DatabaseName or "").casefold() == profile.source_database.casefold()
            and h.BackupType == 1 and h.BackupFinishDate and h.BackupSetGUID and h.FamilyGUID
            and UUID(str(h.FamilyGUID)) == UUID(profile.source_family_guid)
            and not (h.IsDamaged or h.IsSnapshot or h.HasIncompleteMetaData or h.EncryptorThumbprint)]


def scan_backups(cursor, directory, profile):
    choices, ignored = [], []
    for path in directory.iterdir():
        if path.suffix.casefold() != ".bak" or not path.is_file():
            continue
        try:
            with stable_file(path):
                eligible = backup_headers(cursor, path, directory, profile)
            choices.extend((h, path) for h in eligible)
            if not eligible:
                ignored.append({"file": path.name, "reason": "来源不符或不是可用的完整备份"})
        except (OSError, ValueError, pyodbc.Error) as exc:
            ignored.append({"file": path.name, "reason": type(exc).__name__})
    return sorted(choices, key=lambda item: (item[0].BackupFinishDate, item[0].LastLSN or 0), reverse=True), ignored


def restore_history(cursor, database, profile):
    row = cursor.execute("""SELECT TOP (1) b.database_name, b.family_guid, b.backup_set_uuid, b.backup_finish_date
        FROM msdb.dbo.restorehistory r JOIN msdb.dbo.backupset b ON b.backup_set_id=r.backup_set_id
        WHERE r.destination_database_name=? AND r.restore_type='D' AND r.[replace]=0
        ORDER BY r.restore_history_id DESC""", database).fetchone()
    if (not row or row[0].casefold() != profile.source_database.casefold() or not row[1] or not row[2] or not row[3]
            or UUID(str(row[1])) != UUID(profile.source_family_guid)):
        raise ValueError("本地恢复历史与企业适配包来源不符")
    return str(UUID(str(row[2]))), row[3].isoformat()


def seal_copy(cursor, database):
    if not COPY_NAME.fullmatch(database):
        raise PermissionError("只可封存本软件创建的候选库")
    row = cursor.execute("""SELECT is_read_only,user_access_desc,is_trustworthy_on,is_db_chaining_on,is_broker_enabled
        FROM sys.databases WHERE name=? AND state_desc='ONLINE'""", database).fetchone()
    if not row or row[1] not in {"RESTRICTED_USER", "MULTI_USER"}:
        raise ValueError("候选库未恢复至 ONLINE")
    if not row[0]:
        if row[1] != "RESTRICTED_USER":
            raise PermissionError("可写候选库缺少恢复受限标记")
        execute(cursor, f"ALTER DATABASE {ident(database)} SET READ_ONLY WITH NO_WAIT")
    if any(row[2:]):
        raise PermissionError("候选库包含不允许的信任、跨库链或 Broker 设置")
    return row[1]
