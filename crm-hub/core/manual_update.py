"""Windows manual update. Only validated, new local copies can become active."""
import argparse
import asyncio
import os
import re
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from uuid import UUID, uuid4

import pyodbc
from localdb import ROOT, connect, ident, write_json
from bridge import literal
from snapshot_catalog import SnapshotCatalog
from sqlite_backend.update import configure, publish_after_update, sql_service_for_update
from sync import execute, lock, restore_options, stable_file, validate_via_reader
from update_validation import load_json, make_candidate

CATALOG = ROOT / "private/snapshots"
STATE = ROOT / "private/manual-update"


def utc():
    return datetime.now(timezone.utc).isoformat()


def say(message):
    print(message, flush=True)


def guid(value):
    return str(UUID(str(value)))


def load_config(*, sqlite_rollback=False, sql_only=False):
    path = Path(os.getenv("CRM_AI_BRIDGE_MANUAL_CONFIG", str(ROOT / "private/manual-update.json"))).resolve()
    if not path.is_relative_to(ROOT / "private"):
        raise ValueError("手动更新配置必须放在项目 private 目录")
    cfg = load_json(path)
    if sqlite_rollback:
        configure(cfg, path, ROOT / "private")
        return cfg
    cfg["backup_dir"] = (path.parent / os.getenv("CRM_AI_BRIDGE_BACKUP_DIR", cfg["backup_dir"])).resolve(strict=True)
    if not cfg["backup_dir"].is_dir():
        raise ValueError("备份位置不是文件夹")
    if not cfg.get("required_select") or not cfg.get("source_database"):
        raise ValueError("缺少已审核的核心字段清单或备份源库名称")
    if not sql_only:
        configure(cfg, path, ROOT / "private")
    return cfg


def original_backup(cursor, database):
    row = cursor.execute("""SELECT TOP (1) b.database_name,b.backup_set_uuid,b.backup_finish_date,b.family_guid,
        b.last_lsn,r.restore_date FROM msdb.dbo.restorehistory r JOIN msdb.dbo.backupset b ON b.backup_set_id=r.backup_set_id
        WHERE r.destination_database_name=? AND r.restore_type='D' AND r.[replace]=0
        ORDER BY r.restore_history_id DESC""", database).fetchone()
    if not row or not row.backup_set_uuid or not row.backup_finish_date or not row.family_guid:
        raise ValueError("找不到活动副本可靠的原始恢复历史")
    return row


def header_signature(header):
    return guid(header.BackupSetGUID), int(header.Position), header.BackupFinishDate, guid(header.FamilyGUID), header.LastLSN


def headers(cursor, path, directory, source, family):
    if path.resolve().parent != directory or path.is_symlink():
        raise ValueError("备份必须位于配置目录中")
    rows = cursor.execute("RESTORE HEADERONLY FROM DISK=" + literal(path)).fetchall()
    for h in rows:
        if ((h.DatabaseName or "").casefold() == source.casefold() and h.BackupType == 1
            and h.BackupFinishDate and h.BackupSetGUID and h.FamilyGUID and guid(h.FamilyGUID) == family
            and not (h.IsDamaged or h.IsSnapshot or h.HasIncompleteMetaData or h.EncryptorThumbprint)):
            yield h


def candidates(cursor, cfg, baseline, report):
    directory = cfg["backup_dir"]
    files = sorted(p for p in directory.iterdir() if p.suffix.casefold() == ".bak" and p.is_file())
    report["scanned_files"] = len(files)
    found = []
    for path in files:
        try:
            with stable_file(path):
                found.extend((h, path) for h in headers(cursor, path, directory, cfg["source_database"], guid(baseline.family_guid)))
        except (pyodbc.Error, OSError, ValueError) as exc:
            report.setdefault("ignored", []).append({"file": path.name, "reason": str(exc)[:400]})
    return sorted(found, key=lambda item: (item[0].BackupFinishDate, item[0].LastLSN or 0, item[1].name), reverse=True)


def progress(quit_event, session_id):
    try:
        with closing(connect("master")) as db:
            db.timeout = 5
            cur = db.cursor()
            while not quit_event.wait(2):
                pct = cur.execute("SELECT percent_complete FROM sys.dm_exec_requests WHERE session_id=? AND command='RESTORE DATABASE'", session_id).fetchval()
                if pct is not None:
                    say(f"正在恢复新副本，SQL Server 进度 {pct:.0f}%")
    except pyodbc.Error:
        return


async def smoke_mcp(catalog_id, expected):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from business_queries import ANALYTIC_TOOLS, DOCUMENT_TOOLS
    from dynamic_analysis import TOOL_DESCRIBE, TOOL_RUN
    from query_policy import NEEDS
    params = StdioServerParameters(command="powershell.exe", cwd=str(ROOT), args=["-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "RemoteSigned", "-File", str(ROOT / "scripts/start-reader.ps1"),
        "-CandidateCatalogId", catalog_id])
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        expected_tools = set(NEEDS) | ANALYTIC_TOOLS | DOCUMENT_TOOLS | {TOOL_DESCRIBE, TOOL_RUN}
        if {tool.name for tool in tools} != expected_tools:
            raise ValueError("候选 MCP 工具清单与已验收版本不一致")
        async def query(name, args):
            response = await session.call_tool(name, args)
            data = response.structuredContent or {}
            if response.isError or data.get("snapshot_id") != expected:
                raise ValueError(f"候选 MCP 验证失败：{name}")
            return data
        state = await query("get_database_status", {})
        if state.get("reader_name") != "crm_ai_reader" or state.get("access_mode") != "READ_ONLY" or state.get("is_sysadmin"):
            raise PermissionError("MCP 未以专用身份读取只读库")
        ranks = await query("get_quarterly_top_customers", {"year": 2026, "quarter": 3, "task_id": state["task_id"]})
        leaders = ranks["rankings"].get("USD", [])
        if not leaders:
            raise ValueError("已验收的美元榜单没有数据")
        factories = await query("get_customer_factory_distribution", {"customer_id": leaders[0]["customer_id"], "task_id": state["task_id"]})
        if factories["task_id"] != state["task_id"] or not factories["factories"]:
            raise ValueError("已验收的工厂榜单验证失败")
        return {"status": "PASS", "snapshot_id": expected, "tools": len(tools), "read_only": True,
                "rank_counts": {k: len(v) for k, v in ranks["rankings"].items()}}


def verify_switch(previous, candidate):
    """Exercise the same catalog and stdio protocol without moving the real pointer."""
    catalog_id = uuid4().hex
    trial = SnapshotCatalog(CATALOG / "manual-tests" / catalog_id)
    # Give the reader only the same task-lease permissions as the real catalog.
    import win32security
    flag = win32security.DACL_SECURITY_INFORMATION
    sd = win32security.GetFileSecurity(str(CATALOG / "tasks"), flag)
    win32security.SetFileSecurity(str(trial.tasks), flag | win32security.PROTECTED_DACL_SECURITY_INFORMATION, sd)
    trial.bootstrap(previous)
    old_task = trial.pin()
    trial.publish(candidate, expected_active=previous["snapshot_id"])
    new_task = trial.pin()
    if trial.get_context(old_task["task_id"])["snapshot_id"] != previous["snapshot_id"] or new_task["snapshot_id"] != candidate["snapshot_id"]:
        raise ValueError("独立测试目录的快照固定失败")
    mcp = asyncio.run(asyncio.wait_for(smoke_mcp(catalog_id, candidate["snapshot_id"]), 120))
    trial.publish(previous, expected_active=candidate["snapshot_id"])
    if trial.active()["snapshot_id"] != previous["snapshot_id"] or trial.get_context(new_task["task_id"])["snapshot_id"] != candidate["snapshot_id"]:
        raise ValueError("独立测试目录的回滚检查失败")
    return {**mcp, "isolated_switch": "PASS", "rollback": "PASS", "pinned_tasks": "PASS"}


def restore_verified(cur, options, database):
    if cur.execute("SELECT DB_ID(?)", database).fetchval() is not None:
        raise ValueError("新数据库名称已存在")
    done = Event()
    monitor = Thread(target=progress, args=(done, cur.execute("SELECT @@SPID").fetchval()), daemon=True)
    monitor.start()
    try:
        execute(cur, f"RESTORE DATABASE {ident(database)}{options}, RECOVERY, RESTRICTED_USER, STATS=5")
    finally:
        done.set()
        monitor.join(timeout=6)


def update(cfg, catalog, cur, report, *, test=False):
    previous = catalog.active()
    report.update(previous_snapshot=previous["snapshot_id"], old_database_retained=previous["database"],
                  backup_directory=str(cfg["backup_dir"]), active_switch="NOT_CHANGED")
    baseline = original_backup(cur, previous["database"])
    if baseline.database_name.casefold() != cfg["source_database"].casefold():
        raise ValueError("配置的源库与活动副本恢复历史不符")
    known = {guid(baseline.backup_set_uuid)}
    published_dates = [baseline.backup_finish_date]
    for item in catalog.published_snapshots():
        if item.get("backup_set_guid"):
            known.add(guid(item["backup_set_guid"]))
            published_dates.append(datetime.fromisoformat(item["backup_finished_at"]))
    newest_published = max(published_dates)
    data_dir = Path(cur.execute("SELECT CONVERT(nvarchar(260),SERVERPROPERTY('InstanceDefaultDataPath'))").fetchval())
    if data_dir.drive.upper() != "D:" and not data_dir.is_relative_to(Path(r"E:\app")):
        raise ValueError("本机 SQL Server 默认数据目录必须位于原 D 盘或本机 E:\\app")
    choices = candidates(cur, cfg, baseline, report)
    if not choices:
        raise ValueError("目录中没有可识别的同源完整备份，可能尚未下载完成或文件损坏")
    for header, path in choices:
        backup_id = guid(header.BackupSetGUID)
        say(f"检查备份：{path.name}，SQL 备份完成时间 {header.BackupFinishDate}")
        report.update(backup_file=path.name, backup_finished_at=header.BackupFinishDate.isoformat(), backup_set_guid=backup_id,
                      source_engine_version=f"{header.SoftwareVersionMajor}.{header.SoftwareVersionMinor}.{header.SoftwareVersionBuild}",
                      backup_database_version=header.DatabaseVersion)
        if not test and backup_id in known:
            report.update(status="ALREADY_PROCESSED", snapshot_id=previous["snapshot_id"])
            return
        if not test and header.BackupFinishDate <= newest_published:
            report.update(status="OLDER_BACKUP", snapshot_id=previous["snapshot_id"])
            return
        stage = STATE / (("test-" if test else "backup-") + backup_id + ".json")
        old_stage = load_json(stage) if stage.exists() else None
        database = old_stage["database"] if old_stage else "CRM_AI_Copy_" + uuid4().hex
        if not re.fullmatch(r"CRM_AI_Copy_[0-9a-f]{32}", database) or any(item["database"] == database for item in catalog.published_snapshots()):
            raise ValueError("候选库名称不属于未发布的本次更新")
        if old_stage:
            actual = original_backup(cur, database)
            if guid(actual.backup_set_uuid) != backup_id:
                raise ValueError("已保留候选的备份身份不匹配")
            report["restore_reused"] = True
            report["backup_verification"] = "PREVIOUSLY_VERIFIED"
            report["restore_seconds"] = old_stage.get("restore_seconds")
            report["restore_finished_at"] = actual.restore_date.isoformat()
        else:
            with stable_file(path):
                if header_signature(header) not in {header_signature(h) for h in headers(cur, path, cfg["backup_dir"], cfg["source_database"], guid(baseline.family_guid))}:
                    raise ValueError("备份扫描后发生变化，请待下载完成后再运行")
                try:
                    options, size = restore_options(cur, {"data_dir": data_dir}, path, header, database, server_storage=True)
                    say("正在校验备份完整性…")
                    execute(cur, "RESTORE VERIFYONLY" + options)
                except (pyodbc.Error, ValueError, OSError) as exc:
                    report.setdefault("ignored", []).append({"file": path.name, "reason": str(exc)[:400]})
                    say(f"该备份未通过校验：{path.name}")
                    continue
                report.update(backup_verification="PASS", restore_bytes=size, database=database, restore_started_at=utc())
                write_json(stage, {"database": database, "phase": "restoring"})
                started = datetime.now(timezone.utc)
                say(f"正在恢复到新数据库 {database}…")
                restore_verified(cur, options, database)
                elapsed = (datetime.now(timezone.utc) - started).total_seconds()
                report.update(restore_seconds=elapsed, restore_finished_at=utc())
                write_json(stage, {"database": database, "phase": "restored", "restore_seconds": elapsed})
        report.update(database=database, restore="PASS")
        descriptor = make_candidate(cur, previous, database, cfg["required_select"], report, say)
        descriptor = validate_via_reader(database, {"snapshot_descriptor": descriptor, "required_select": cfg["required_select"]})
        report.update(read_only_validation="PASS", snapshot_id=descriptor["snapshot_id"])
        say("新副本通过专用身份检查，正在试读 MCP…")
        report["mcp"] = verify_switch(previous, descriptor)
        if not test:
            catalog.publish(descriptor, expected_active=previous["snapshot_id"])
            report["active_switch"] = "PASS"
        report["status"] = "TEST_PASSED" if test else "UPDATED"
        return
    raise ValueError("未找到可还原的新备份，请查看本次报告中的校验原因")


def rollback(cfg, catalog, report):
    active = catalog.active()
    previous = next((item for item in catalog.published_snapshots() if item["snapshot_id"] == active.get("previous_snapshot")), None)
    if not previous:
        raise ValueError("当前快照没有可自动回退的上一版本")
    validate_via_reader(previous["database"], {"snapshot_descriptor": previous, "required_select": cfg["required_select"]})
    catalog.publish(previous, expected_active=active["snapshot_id"])
    report.update(status="ROLLED_BACK", snapshot_id=previous["snapshot_id"], old_database_retained=active["database"], active_switch="PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="Restore into a test copy and never publish to the active catalog")
    mode.add_argument("--rollback", action="store_true", help="Reactivate the previous validated SQL Server fallback snapshot")
    mode.add_argument("--sqlite-rollback", action="store_true", help="Reactivate the previous validated SQLite snapshot without SQL Server")
    mode.add_argument("--sql-only", action="store_true", help="Update only the retained SQL Server fallback")
    args = parser.parse_args()
    STATE.mkdir(exist_ok=True)
    report_path = STATE / ("update-" + uuid4().hex + ".json")
    report = {"started_at": utc(), "test": args.test, "report": report_path.relative_to(ROOT).as_posix(), "active_switch": "NOT_CHANGED"}
    try:
        cfg = load_config(sqlite_rollback=args.sqlite_rollback, sql_only=args.test or args.rollback or args.sql_only)
        with lock(STATE / "manual.lock"):
            if args.sqlite_rollback:
                from sqlite_backend.importer import rollback as rollback_sqlite
                active = rollback_sqlite(cfg["sqlite_catalog_dir"])
                report.update(status="SQLITE_ROLLED_BACK", snapshot_id=active["snapshot_id"], active_switch="PASS")
            else:
                with sql_service_for_update(report, say):
                    with closing(connect("master")) as db:
                        db.timeout = 3600
                        cur = db.cursor()
                        row = cur.execute("""SELECT IS_SRVROLEMEMBER('sysadmin'),CONNECTIONPROPERTY('net_transport'),
                            SERVERPROPERTY('InstanceName'),SERVERPROPERTY('ProductVersion')""").fetchone()
                        if row[0] != 1 or row[1] != "Shared memory" or row[2] != "SQLEXPRESS":
                            raise PermissionError("请使用原项目操作员身份和本机 SQLEXPRESS")
                        report["sql_server_version"] = row[3]
                        catalog = SnapshotCatalog(CATALOG)
                        if args.rollback:
                            rollback(cfg, catalog, report)
                        else:
                            update(cfg, catalog, cur, report, test=args.test)
                    if not (args.test or args.rollback or args.sql_only):
                        publish_after_update(cfg["sqlite_catalog_dir"], report, say)
        if report["status"] == "SQLITE_UPDATE_FAILED":
            return 1
        messages = {"UPDATED": "已验证并发布新快照。", "ALREADY_PROCESSED": "当前备份已处理，无需恢复。",
                    "OLDER_BACKUP": "没有更新的备份，保留当前数据源。", "TEST_PASSED": "独立恢复及切换测试通过。",
                    "ROLLED_BACK": "SQL Server 回退后端已切回上一有效快照。",
                    "SQLITE_ROLLED_BACK": "SQLite 日常查询已切回上一有效快照。"}
        say(messages[report["status"]])
        if report.get("snapshot_id"):
            say("快照 " + report["snapshot_id"])
        return 1 if report.get("sql_service", {}).get("cleanup") in {"FAILED", "OWNERSHIP_UNCONFIRMED"} else 0
    except Exception as exc:
        report.update(status="FAILED", error_type=type(exc).__name__, error=str(exc)[:2000])
        say("更新停止。" + str(exc)[:450])
        return 1
    finally:
        report["ended_at"] = utc()
        write_json(report_path, report)
        say(f"更新报告：{report_path}")


if __name__ == "__main__":
    raise SystemExit(main())
