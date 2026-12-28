"""Provision only the reviewed reader columns on a newly restored local candidate."""
from contextlib import closing

from backup_engine import execute
from bridge_storage import ident
from crm_updater_gui.config import reader_parts
from crm_updater_gui.sqlserver import COPY_NAME, restore_history


def prepare_new_reader(master, sql, profile, database, backup_id):
    if not COPY_NAME.fullmatch(database) or restore_history(master, database, profile)[0] != backup_id:
        raise PermissionError("读取权限仅可配置到本次备份恢复的新候选库")
    status = master.execute("SELECT is_read_only,user_access_desc FROM sys.databases WHERE name=?", database).fetchone()
    if not status or status[1] != "RESTRICTED_USER":
        raise PermissionError("新候选库缺少恢复受限标记")
    login = master.execute("SELECT name,sid FROM sys.server_principals WHERE name=? AND type='U' AND is_disabled=0",
                           sql.settings["reader_login"]).fetchone()
    if not login:
        raise PermissionError("请先配置现有本机 Windows 读取登录")
    _, user = reader_parts(sql.settings["reader_login"])
    if user.casefold() in {"dbo", "guest", "sys", "information_schema"} or len(user) > 128:
        raise PermissionError("读取账号名称不可用")
    if master.execute("SELECT COUNT(*) FROM sys.server_triggers WHERE is_disabled=0").fetchval():
        raise PermissionError("服务器存在启用的 DDL 触发器")
    with closing(sql.operator(database)) as check:
        cur = check.cursor()
        existing = cur.execute("SELECT COUNT(*) FROM sys.database_principals WHERE name=? OR sid=?", user, bytes(login[1])).fetchval()
        if existing:
            return
        if cur.execute("SELECT COUNT(*) FROM sys.triggers WHERE parent_class=0 AND is_disabled=0").fetchval():
            raise PermissionError("候选库存在启用的数据库 DDL 触发器")
        public = cur.execute("""SELECT COUNT(*) FROM sys.database_permissions p
            WHERE p.state IN('G','W') AND p.grantee_principal_id IN(DATABASE_PRINCIPAL_ID('public'),DATABASE_PRINCIPAL_ID('guest'))
            AND ((p.class=0 AND (p.permission_name NOT IN ('CONNECT','VIEW ANY COLUMN ENCRYPTION KEY DEFINITION','VIEW ANY COLUMN MASTER KEY DEFINITION')
                                OR p.grantee_principal_id=DATABASE_PRINCIPAL_ID('guest')))
              OR p.class=3 OR (p.class=1 AND OBJECTPROPERTY(p.major_id,'IsMSShipped')=0))""").fetchval()
        if public:
            raise PermissionError("候选库 public 或 guest 存在未审核权限")
    if status[0]:
        execute(master, f"ALTER DATABASE {ident(database)} SET READ_WRITE WITH NO_WAIT")
    try:
        with closing(sql.operator(database)) as db:
            db.autocommit = False
            cur = db.cursor()
            try:
                cur.execute(f"CREATE USER {ident(user)} FOR LOGIN {ident(login[0])}")
                for table, columns in profile.required_select.items():
                    schema, name = table.split(".")
                    projection = ",".join(ident(column) for column in columns)
                    cur.execute(f"GRANT SELECT ON OBJECT::{ident(schema)}.{ident(name)} ({projection}) TO {ident(user)}")
                db.commit()
            except Exception:
                db.rollback()
                raise
    finally:
        execute(master, f"ALTER DATABASE {ident(database)} SET READ_ONLY WITH NO_WAIT")
