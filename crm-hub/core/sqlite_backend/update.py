"""Manual SQL restore lifecycle and publication of the daily SQLite backend."""

from contextlib import contextmanager
from pathlib import Path
from time import monotonic, perf_counter, sleep


SQL_SERVICE = "MSSQL$SQLEXPRESS"


def configure(config, config_path, private_root):
    """Resolve the SQLite state directory without touching it."""
    private_root = private_root.resolve()
    value = config.get("sqlite_catalog_dir", str(private_root / "sqlite-v1"))
    if not isinstance(value, str) or not value.strip():
        raise ValueError("sqlite_catalog_dir 必须是项目 private 内的目录")
    state_dir = (config_path.parent / value).resolve()
    if state_dir.parent != private_root or not state_dir.name.startswith("sqlite-"):
        raise ValueError("sqlite_catalog_dir 必须是 private 的直接子目录 sqlite-*")
    backup_dir = config.get("backup_dir")
    if isinstance(backup_dir, Path) and (state_dir.is_relative_to(backup_dir) or backup_dir.is_relative_to(state_dir)):
        raise ValueError("SQLite 目录和备份目录不能重叠")
    if state_dir.exists() and not state_dir.is_dir():
        raise ValueError("sqlite_catalog_dir 不是目录")
    config["sqlite_catalog_dir"] = state_dir


def _wait_for_state(service, handle, target, pending, timeout=60):
    deadline = monotonic() + timeout
    while True:
        status = service.QueryServiceStatusEx(handle)
        state = status["CurrentState"]
        if state == target:
            return status
        if state not in pending:
            raise RuntimeError(f"SQL Server 服务处于意外状态（{state}）")
        if monotonic() >= deadline:
            raise TimeoutError("等待 SQL Server 服务状态变化超时")
        sleep(0.25)


@contextmanager
def sql_service_for_update(report, notify):
    """Borrow a running local instance, or own one bounded start/stop cycle."""
    from pywintypes import error as service_error
    import win32service as service
    from winerror import ERROR_ACCESS_DENIED, ERROR_SERVICE_ALREADY_RUNNING

    record = report["sql_service"] = {"name": SQL_SERVICE, "ownership": "EXISTING", "cleanup": "NOT_NEEDED"}
    manager = service.OpenSCManager(None, None, service.SC_MANAGER_CONNECT)
    handle = control = None
    owned = False
    owned_pid = None
    try:
        handle = service.OpenService(manager, SQL_SERVICE, service.SERVICE_QUERY_STATUS)
        initial = service.QueryServiceStatusEx(handle)["CurrentState"]
        record["initial_state"] = initial
        if initial == service.SERVICE_STOPPED:
            try:
                # Require stop rights before starting, so a read-only operator
                # cannot leave an instance running by partially acquiring rights.
                access = service.SERVICE_QUERY_STATUS | service.SERVICE_START | service.SERVICE_STOP
                control = service.OpenService(manager, SQL_SERVICE, access)
                current = service.QueryServiceStatusEx(control)["CurrentState"]
                if current == service.SERVICE_STOPPED:
                    notify("正在临时启动本机 SQL Server 以处理备份…")
                    try:
                        service.StartService(control, None)
                    except service_error as error:
                        if error.winerror != ERROR_SERVICE_ALREADY_RUNNING:
                            raise
                    else:
                        owned = True
                        record.update(ownership="STARTED_BY_UPDATE", cleanup="PENDING")
            except service_error as error:
                if error.winerror == ERROR_ACCESS_DENIED:
                    raise PermissionError("SQL Server 当前已停止，需具备启动和停止本机 SQLEXPRESS 的 Windows 权限") from None
                raise

        status = _wait_for_state(service, handle, service.SERVICE_RUNNING, {service.SERVICE_START_PENDING})
        if owned:
            owned_pid = status["ProcessId"]
        yield
    finally:
        try:
            if owned:
                try:
                    current = service.QueryServiceStatusEx(control)
                    if current["CurrentState"] == service.SERVICE_STOPPED:
                        record["cleanup"] = "STOPPED"
                    elif not owned_pid or current["ProcessId"] != owned_pid:
                        record["cleanup"] = "OWNERSHIP_UNCONFIRMED"
                    else:
                        if current["CurrentState"] != service.SERVICE_STOP_PENDING:
                            service.ControlService(control, service.SERVICE_CONTROL_STOP)
                        _wait_for_state(service, control, service.SERVICE_STOPPED, {service.SERVICE_STOP_PENDING})
                        record["cleanup"] = "STOPPED"
                except Exception as error:
                    record.update(cleanup="FAILED", cleanup_error_type=type(error).__name__)
                notify("本次临时启动的 SQL Server 已停止。" if record["cleanup"] == "STOPPED"
                       else "SQL Server 自动停止未确认，请检查本次报告中的服务状态。")
        finally:
            for opened in (control, handle, manager):
                if opened is not None:
                    service.CloseServiceHandle(opened)


def publish_after_update(state_dir, report, notify):
    """Publish from the validated SQL snapshot under the existing update lock."""
    if report["status"] not in {"UPDATED", "ALREADY_PROCESSED", "OLDER_BACKUP"}:
        raise ValueError("SQL 恢复或检查尚未完成，不能生成 SQLite 快照")
    report["sql_status"] = report["status"]
    report["sql_active_switch"] = report["active_switch"]
    started = perf_counter()
    source_snapshot = report["snapshot_id"]
    notify("正在核对已验证的 SQL 快照并准备 SQLite 数据源…")
    try:
        from sqlite_backend.importer import import_snapshot

        if (state_dir / "active.json").is_file():
            from sqlite_backend.repository import SQLiteCatalog
            from sqlite_backend.history_source import export_history

            if SQLiteCatalog(state_dir).active().get("history"):
                notify("正在补提取该备份的全历史单据关联…")
                report["history_export"] = export_history(state_dir, expected_source=source_snapshot)
        descriptor = import_snapshot(state_dir, expected_snapshot=source_snapshot)
    except Exception as exc:
        report["status"] = "SQLITE_UPDATE_FAILED"
        report["sqlite"] = {
            "status": "FAILED",
            "active_switch": "NOT_CHANGED",
            "source_snapshot_id": source_snapshot,
            "elapsed_seconds": perf_counter() - started,
            "error_type": type(exc).__name__,
        }
        notify("SQLite 候选未发布，活动指针保持原状。SQL 结果已单独记录。")
        return

    publication = descriptor["publication_status"]
    report["sqlite"] = {
        "status": publication,
        "active_switch": "PASS" if publication == "PUBLISHED" else "NOT_CHANGED",
        "snapshot_id": descriptor["snapshot_id"],
        "source_snapshot_id": descriptor["source_snapshot_id"],
        "generated_at": descriptor["generated_at"],
        "row_counts": descriptor["row_counts"],
        "integrity_check": descriptor["integrity_check"],
        "elapsed_seconds": perf_counter() - started,
    }
    if descriptor.get("history"):
        report["sqlite"]["history"] = descriptor["history"]
    if publication == "PUBLISHED":
        notify("SQLite 完整性验证及发布成功，快照 " + descriptor["snapshot_id"])
    else:
        notify("SQLite 活动快照已是同一版本，跳过重复转换。")
