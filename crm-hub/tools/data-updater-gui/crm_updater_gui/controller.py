"""Desktop coordination and versioned local restore workflow."""
import asyncio
import os
import re
import shutil
import sys
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread
from uuid import UUID, uuid4

import pyodbc

from backup_engine import execute, lock, restore_options, stable_file
from bridge_storage import ident, write_json
from crm_updater_gui.config import CredentialStore, SettingsStore, read_json
from crm_updater_gui.profile import load_binding, load_profile
from crm_updater_gui.sqlserver import LocalSQLServer, backup_headers, discover_instances, reader_identity, restore_history, scan_backups, seal_copy
from crm_updater_gui.validation import Artifacts, inspect_copy, normalize_row
from snapshot_catalog import SnapshotCatalog


def utc():
    return datetime.now(timezone.utc).isoformat()


def media_key(header):
    return str(UUID(str(header.BackupSetGUID))), int(header.Position), header.BackupFinishDate, header.LastLSN


class Controller:
    def __init__(self, home=None):
        self.store = SettingsStore(home)
        self.home = self.store.home
        self.config_path = self.store.path
        self.credentials = CredentialStore(self.home)

    def default_settings(self):
        return self.store.defaults()

    def load(self):
        return self.store.load()

    def save(self, settings, reader_password=None):
        values = self.store.clean(settings)
        profile = load_profile(values["adapter_profile"])
        target = self.home / "profiles" / (profile.profile_id + ".zip")
        target.parent.mkdir(parents=True, exist_ok=True)
        with lock(self.home / "update.lock"):
            if not target.exists():
                # Copy only the validated profile; it never lives in the install payload.
                temporary = target.with_name(uuid4().hex + ".tmp")
                try:
                    shutil.copyfile(values["adapter_profile"], temporary)
                    if load_profile(temporary).profile_id != profile.profile_id:
                        raise ValueError("适配包在配置过程中改变")
                    temporary.replace(target)
                finally:
                    if temporary.exists():
                        temporary.unlink()
            elif load_profile(target).profile_id != profile.profile_id:
                raise ValueError("本机已有适配包损坏")
            values["adapter_profile"] = str(target)
            if reader_password:
                self.credentials.save(values["reader_login"], reader_password)
            self.store.save(values)

    def discover_instances(self):
        return discover_instances()

    def import_template(self, path):
        return self.store.import_template(path)

    def export_template(self, path, settings):
        self.store.export_template(path, settings)

    def preflight(self, settings, check_backup=True, reader_password=None):
        checks = []
        def add(name, status, detail):
            checks.append({"name": name, "status": status, "detail": str(detail)})

        def result():
            return {"ok": all(c["status"] != "FAIL" for c in checks), "checks": checks}

        add("Windows", "PASS" if os.name == "nt" else "FAIL", sys.platform)
        try:
            instances = self.discover_instances()
            available = {item["name"].upper(): item for item in instances}
        except OSError:
            add("SQL Server 服务", "FAIL", "无法读取 Windows 实例列表")
            return result()
        if not available:
            add("SQL Server", "FAIL", "未检测到 SQL Server 数据库引擎，请通过向导中的 Microsoft 官方入口安装")
        instance = available.get(str(settings.get("sql_instance", "")).strip().upper())
        if available and not instance:
            add("本机实例", "FAIL", "所选实例不存在")
        if instance:
            state = instance["state"].upper()
            add("SQL Server 服务", "PASS" if state == "RUNNING" else "FAIL", f"{instance['name']} / {state}")
        if settings.get("driver") not in pyodbc.drivers():
            add("ODBC", "FAIL", "未找到配置的 Microsoft SQL Server ODBC 驱动")
        else:
            add("ODBC", "PASS", settings["driver"])
        if not result()["ok"]:
            return result()
        try:
            cfg = self.store.clean(settings)
            profile = load_profile(cfg["adapter_profile"])
            sql = LocalSQLServer(cfg, profile.source_database, reader_password or self.credentials.password(cfg["reader_login"]))
            with closing(sql.operator()) as db:
                cur = db.cursor()
                local = sql.check_instance(cur)
                add("连接与版本", "PASS", local[2])
                add("恢复权限", "PASS" if local[4] == 1 else "FAIL", "本机 Windows 登录需有 CREATE ANY DATABASE")
                inbox, storage = Path(cfg["backup_dir"]), Path(cfg["data_dir"])
                add("备份目录", "PASS" if inbox.is_dir() else "FAIL", inbox)
                storage_ok = cur.execute("SELECT file_is_a_directory FROM sys.dm_os_file_exists(?)", str(storage)).fetchval() == 1
                add("SQL 文件目录", "PASS" if storage_ok else "FAIL", storage)
                free = shutil.disk_usage(storage.anchor).free
                add("磁盘剩余", "PASS", f"{free/1024**3:.1f} GiB")
                if check_backup and inbox.is_dir() and storage_ok and local[4] == 1:
                    choices, _ = scan_backups(cur, inbox, profile)
                    if not choices:
                        add("恢复前检查", "WARN", "没有匹配的完整备份，放入已下载的 .bak 后再更新")
                    else:
                        h, path = choices[0]
                        with stable_file(path):
                            if media_key(h) not in {media_key(new) for new in backup_headers(cur, path, inbox, profile)}:
                                raise ValueError("备份在预检期间发生变化")
                            _, size = restore_options(cur, {"data_dir": storage}, path, h,
                                                      "CRM_AI_Copy_" + uuid4().hex, server_storage=True, edition=local[3])
                        add("恢复前检查", "PASS", f"{path.name}，需要约 {size/1024**3:.1f} GiB")
                if cfg["existing_copy"]:
                    restore_history(cur, cfg["existing_copy"], profile)
            with reader_identity(cfg["reader_login"], sql.password):
                pass
            if cfg["existing_copy"]:
                sql.check_reader(cfg["existing_copy"], profile.required_select)
                add("MCP 读取身份", "PASS", "在已有本地只读副本验证专用身份与读取列")
            else:
                add("MCP 读取身份", "WARN", "Windows 账号已通过验证，新副本的 SQL 读取映射会在发布前检查")
            add("企业适配包", "PASS", profile.profile_id[:12])
        except (ValueError, OSError, pyodbc.Error, RuntimeError) as exc:
            add("初始化检查", "FAIL", str(exc)[:350])
        return result()

    def command(self):
        if getattr(sys, "frozen", False):
            return sys.executable, []
        return sys.executable, [str(Path(__file__).resolve().parents[1] / "crm_app.py")]

    def mcp_configuration(self):
        command, args = self.command()
        return {"mcpServers": {"crm-data-assistant": {"command": command, "args": [*args, "--state-dir", str(self.home), "--mcp"]}}}

    def runtime(self):
        cfg = self.load()
        if not cfg:
            raise ValueError("请先完成首次配置")
        profile = load_profile(cfg["adapter_profile"])
        sql = LocalSQLServer(cfg, profile.source_database, self.credentials.password(cfg["reader_login"]))
        environment = sha256((sql.instance + "/" + profile.profile_id + "/" + cfg["existing_copy"]).encode()).hexdigest()[:32]
        storage = self.home / "environments" / environment
        return cfg, profile, sql, storage

    def mcp(self, candidate=None):
        from data_service import DataService
        from mcp_adapter import build_server
        from query_service import RealExecutor

        _, profile, sql, storage = self.runtime()
        path = storage / "catalog"
        if candidate is not None:
            if not re.fullmatch(r"[0-9a-f]{32}", candidate):
                raise ValueError("候选目录编号无效")
            path = storage / "verification" / candidate
            if not (path / "active.json").is_file():
                raise ValueError("候选快照未准备")
        catalog = SnapshotCatalog(path, allow_database=sql.approved_copy)
        artifacts = Artifacts(storage)
        factory = partial(RealExecutor, artifacts=artifacts, binding_loader=load_binding, connection=sql.reader, guard=sql.reader_guard)
        return build_server(DataService(catalog, factory, artifacts=artifacts, binding_loader=load_binding,
                                        mapping_version=profile.mapping_version, normalize_row=normalize_row))

    async def smoke(self, candidate, descriptor, profile):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from business_queries import ANALYTIC_TOOLS, DOCUMENT_TOOLS
        from query_policy import NEEDS

        command, args = self.command()
        params = StdioServerParameters(command=command, args=[*args, "--state-dir", str(self.home), "--mcp", "--candidate", candidate])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            if {t.name for t in tools} != set(NEEDS) | ANALYTIC_TOOLS | DOCUMENT_TOOLS:
                raise ValueError("MCP 工具集合不一致")

            async def call(name, arguments):
                response = await session.call_tool(name, arguments)
                value = response.structuredContent or {}
                if response.isError or value.get("snapshot_id") != descriptor["snapshot_id"]:
                    raise ValueError(f"候选 MCP 验证失败：{name}")
                return value

            state = await call("get_database_status", {})
            if state["access_mode"] != "READ_ONLY" or state["database_name"] != descriptor["database"] or state["is_sysadmin"]:
                raise ValueError("MCP 未通过专用只读查询验证")
            date = datetime.fromisoformat(profile.scope_reference["approved_period"][0])
            ranks = await call("get_quarterly_top_customers", {"task_id": state["task_id"], "year": date.year, "quarter": (date.month-1)//3+1})
            leader = next(iter(ranks["rankings"].values()))[0]
            factory = await call("get_customer_factory_distribution", {"task_id": state["task_id"], "customer_id": leader["customer_id"],
                                                                      "year": date.year, "quarter": (date.month-1)//3+1})
            if not factory["factories"] or state["task_id"] != factory["task_id"]:
                raise ValueError("MCP 工厂榜单或任务固定验证失败")
            return {"status": "PASS", "tools": len(tools), "rank_counts": {c: len(r) for c, r in ranks["rankings"].items()}}

    def validate_and_publish(self, master, sql, profile, storage, catalog, previous, database, backup, version, report, notify, *, adopting=False):
        if adopting:
            access = master.execute("SELECT user_access_desc FROM sys.databases WHERE name=? AND is_read_only=1 AND state_desc='ONLINE'", database).fetchval()
            if access != "MULTI_USER":
                raise PermissionError("已有副本必须是已审核且可正常连接的只读库")
        else:
            from crm_updater_gui.permissions import prepare_new_reader
            prepare_new_reader(master, sql, profile, database, backup[0])
            access = seal_copy(master, database)
        notify("正在检查数据库完整性和CRM 业务范围…")
        if not adopting:
            execute(master, f"DBCC CHECKDB ({ident(database)}) WITH NO_INFOMSGS, ALL_ERRORMSGS")
            report["integrity"] = "PASS"
        with closing(sql.operator(database)) as db:
            cur = db.cursor()
            fingerprint, evidence = inspect_copy(cur, profile, report)
            principal = cur.execute("SELECT COUNT(*) FROM sys.database_principals WHERE sid=SUSER_SID(?) AND type='U'", sql.settings["reader_login"]).fetchval()
            if principal != 1:
                raise PermissionError("候选库缺少专用读取账号映射，活动快照未切换")
        if access == "RESTRICTED_USER":
            execute(master, f"ALTER DATABASE {ident(database)} SET MULTI_USER WITH NO_WAIT")
        sql.check_reader(database, profile.required_select)
        report["reader"] = "PASS"
        descriptor = Artifacts(storage).bundle(profile, database, fingerprint, version, backup, previous, evidence)
        candidate_id = uuid4().hex
        trial = SnapshotCatalog(storage / "verification" / candidate_id, allow_database=sql.approved_copy)
        trial.bootstrap(descriptor)
        notify("正在启动实际 MCP 进程验收候选快照…")
        report["mcp"] = asyncio.run(asyncio.wait_for(self.smoke(candidate_id, descriptor, profile), 110))
        descriptor["validation_status"] = "PASS"
        report["validated_snapshot_id"] = descriptor["snapshot_id"]
        write_json(Path(report["report_path"]), report)
        if previous:
            catalog.publish(descriptor, expected_active=previous["snapshot_id"])
        else:
            if catalog.bootstrap(descriptor)["snapshot_id"] != descriptor["snapshot_id"]:
                raise RuntimeError("其他操作已建立活动快照")
        report.update(status="UPDATED", active_switch="PASS", snapshot_id=descriptor["snapshot_id"], database=database)

    def update(self, notify):
        return self.run_update(notify, rollback=False)

    def rollback(self, notify):
        return self.run_update(notify, rollback=True)

    def run_update(self, notify, *, rollback):
        cfg, profile, sql, storage = self.runtime()
        logs = Path(cfg["report_dir"])
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / ("update-" + uuid4().hex + ".json")
        report = {"started_at": utc(), "status": "FAILED", "active_switch": "NOT_CHANGED", "report_path": str(path)}
        try:
            with lock(self.home / "update.lock"), closing(sql.operator(timeout=3600)) as db:
                master = db.cursor()
                version = sql.check_instance(master)
                catalog = SnapshotCatalog(storage / "catalog", allow_database=sql.approved_copy)
                previous = catalog.active() if (catalog.root / "active.json").exists() else None
                report.update(previous_snapshot=previous and previous["snapshot_id"], old_database_retained=previous and previous["database"],
                              sql_server_version=version[2], backup_directory=cfg["backup_dir"])
                if rollback:
                    self.revert(catalog, previous, sql, profile, storage, report)
                elif version[4] != 1:
                    raise PermissionError("当前 Windows 登录没有恢复所需的 CREATE ANY DATABASE 权限")
                elif not previous and cfg["existing_copy"]:
                    name = cfg["existing_copy"]
                    if not sql.approved_copy(name):
                        raise PermissionError("禁止使用来源库作为已有副本")
                    backup = restore_history(master, name, profile)
                    self.validate_and_publish(master, sql, profile, storage, catalog, previous, name, backup, version[2], report, notify, adopting=True)
                else:
                    self.restore_latest(master, sql, profile, storage, catalog, previous, version, report, notify)
        except Exception as exc:
            report.update(status="FAILED", message=str(exc)[:500], error_type=type(exc).__name__)
            notify(report["message"])
        finally:
            report["finished_at"] = utc()
            try:
                write_json(path, report)
            except OSError:
                report["report_write_error"] = True
                if report["status"] in {"UPDATED", "ROLLED_BACK"}:
                    notify(f"数据源已切换到 {report['snapshot_id']}，最终报告写入失败")
                else:
                    notify("更新未成功，报告目录无法写入")
        return report

    def revert(self, catalog, current, sql, profile, storage, report):
        target_id = current.get("previous_snapshot") if current else None
        target = next((s for s in catalog.published_snapshots() if s["snapshot_id"] == target_id), None)
        if not target:
            raise ValueError("没有可回退的上一快照")
        from crm_updater_gui.profile import BINDING_KEYS, EVIDENCE_KEYS
        artifacts = Artifacts(storage)
        for key in (*BINDING_KEYS, *EVIDENCE_KEYS):
            artifacts(target, key)
        from query_policy import snapshot
        sql.check_reader(target["database"], profile.required_select)
        with closing(sql.reader(target["database"])) as db:
            if snapshot(db.cursor()) != target["snapshot_fingerprint"]:
                raise ValueError("上一快照的数据指纹已改变")
        candidate = uuid4().hex
        trial = SnapshotCatalog(storage / "verification" / candidate, allow_database=sql.approved_copy)
        trial.bootstrap(target)
        report["mcp"] = asyncio.run(asyncio.wait_for(self.smoke(candidate, target, profile), 110))
        report["validated_snapshot_id"] = target_id
        write_json(Path(report["report_path"]), report)
        catalog.publish(target, expected_active=current["snapshot_id"])
        report.update(status="ROLLED_BACK", active_switch="PASS", snapshot_id=target_id, database=target["database"])

    def restore_latest(self, cur, sql, profile, storage, catalog, previous, version, report, notify):
        inbox = Path(sql.settings["backup_dir"])
        choices, report["ignored"] = scan_backups(cur, inbox, profile)
        published = catalog.published_snapshots()
        known = {s["backup_set_guid"] for s in published}
        baseline = max([datetime.fromisoformat(profile.reference_backup_at), *[datetime.fromisoformat(s["backup_finished_at"]) for s in published]])
        stages = storage / "candidates"
        stages.mkdir(exist_ok=True)
        for header, path in choices:
            uid, _, stamp, _ = media_key(header)
            report.update(backup_file=path.name, backup_set_guid=uid, backup_finished_at=stamp.isoformat(), backup_database_version=header.DatabaseVersion)
            notify(f"检查 {path.name}，备份完成时间 {stamp}")
            if uid in known or (previous and stamp <= baseline) or stamp < baseline:
                report.update(status="ALREADY_PROCESSED" if uid in known else "OLDER_BACKUP", snapshot_id=previous and previous["snapshot_id"])
                return
            journal = stages / (uid + ".json")
            database = None
            if journal.exists():
                stage = read_json(journal)
                database = stage["database"]
                if database in {s["database"] for s in published} or not re.fullmatch(r"CRM_AI_Copy_[0-9a-f]{32}", database):
                    raise PermissionError("候选库已发布或候选记录无效")
                if cur.execute("SELECT DB_ID(?)", database).fetchval() is None:
                    paths = stage.get("file_paths")
                    if not paths or any(cur.execute("SELECT file_exists FROM sys.dm_os_file_exists(?)", p).fetchval() != 0 for p in paths):
                        raise ValueError("上次恢复未完成且文件状态不明确，候选记录已保留")
                    write_json(stages / (uid + "-attempt-" + uuid4().hex + ".json"), stage)
                    database = None
                else:
                    if restore_history(cur, database, profile)[0] != uid:
                        raise ValueError("候选库来源已改变")
                    report["restore_reused"] = True
            if database is None:
                database = "CRM_AI_Copy_" + uuid4().hex
                with stable_file(path):
                    if media_key(header) not in {media_key(h) for h in backup_headers(cur, path, inbox, profile)}:
                        raise ValueError("备份在扫描后改变，请待传输完成")
                    try:
                        destinations = []
                        options, size = restore_options(cur, {"data_dir": Path(sql.settings["data_dir"])}, path, header,
                                                       database, server_storage=True, edition=version[3], destinations=destinations)
                        notify("正在校验备份完整性…")
                        execute(cur, "RESTORE VERIFYONLY" + options)
                    except (ValueError, OSError, pyodbc.Error) as exc:
                        report["ignored"].append({"file": path.name, "reason": str(exc)[:250]})
                        continue
                    if cur.execute("SELECT DB_ID(?)", database).fetchval() is not None:
                        raise ValueError("候选数据库名称已存在")
                    if cur.execute("SELECT COUNT(*) FROM sys.server_triggers WHERE is_disabled=0").fetchval():
                        raise PermissionError("实例存在启用的服务器触发器，恢复已停止")
                    write_json(journal, {"database": database, "phase": "restoring", "file_paths": destinations,
                                         "restore_started_at": utc()})
                    report.update(database=database, backup_verification="PASS", restore_bytes=size, restore_started_at=utc())
                    notify(f"正在还原到独立数据库 {database}…")
                    self.restore_with_progress(cur, sql, database, options, notify)
                    report["restore_finished_at"] = utc()
                    write_json(journal, {"database": database, "phase": "restored", "file_paths": destinations,
                                         "restore_finished_at": report["restore_finished_at"]})
            report.update(database=database, restore="PASS")
            self.validate_and_publish(cur, sql, profile, storage, catalog, previous, database, (uid, stamp.isoformat()), version[2], report, notify)
            return
        raise ValueError("没有通过完整性检查的同源完整备份")

    def restore_with_progress(self, cur, sql, database, options, notify):
        sid = cur.execute("SELECT @@SPID").fetchval()
        done = Event()
        def watch():
            try:
                with closing(sql.operator(timeout=5)) as connection:
                    monitor = connection.cursor()
                    while not done.wait(2):
                        pct = monitor.execute("SELECT percent_complete FROM sys.dm_exec_requests WHERE session_id=? AND command='RESTORE DATABASE'", sid).fetchval()
                        if pct is not None:
                            notify(f"SQL Server 恢复进度 {pct:.0f}%")
            except pyodbc.Error:
                pass
        thread = Thread(target=watch, daemon=True)
        thread.start()
        try:
            execute(cur, f"RESTORE DATABASE {ident(database)}{options}, RECOVERY, RESTRICTED_USER, STATS=5")
        finally:
            done.set()
            thread.join(timeout=7)
