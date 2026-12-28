"""Manual and scheduled entry point for local full-backup synchronization."""
import argparse
import hashlib
import json
import msvcrt
import re
import shutil
import subprocess
from pathlib import Path
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from uuid import uuid4

import win32file
import win32con

from bridge import literal
from backup_engine import execute, lock, restore_options, stable_file
from localdb import ROOT, config, connect, ident, write_json
from projections import DEMO_VIEWS, QUERIES, crm_views
from snapshot_catalog import SnapshotCatalog


def backup_info(cursor, path, source):
    if path.resolve().parent != path.parent:
        raise ValueError("Backup must be a direct local inbox file")
    disk = " FROM DISK=" + literal(path)
    rows = cursor.execute("RESTORE HEADERONLY" + disk).fetchall()
    def matches(row):
        if source == "demo":
            return re.fullmatch(r"CRM_AI_Demo_[0-9a-f]{32}", row.DatabaseName or "")
        return row.DatabaseName == source
    full = [row for row in rows if row.BackupType == 1 and matches(row)]
    if not full:
        raise ValueError("No full backup for the configured source database")
    header = max(full, key=lambda r: r.BackupFinishDate)
    if header.IsDamaged or header.IsSnapshot or header.HasIncompleteMetaData or not header.BackupSetGUID:
        raise ValueError("Damaged, snapshot or incomplete backup set")
    if header.EncryptorThumbprint:
        raise ValueError("Encrypted backups require a separately authorized certificate workflow")
    return header


def restore(cursor, cfg, path, h, db):
    options, size = restore_options(cursor, cfg, path, h, db)
    execute(cursor, "RESTORE VERIFYONLY" + options)
    if cursor.execute("SELECT DB_ID(?)", db).fetchval() is not None:
        raise ValueError("Destination database exists")
    execute(cursor, "RESTORE DATABASE " + ident(db) + options)
    return size


def prepare(cursor, db, cfg):
    demo_test = cfg.get("fixture_test") is True and cfg["source_database"] == "demo"
    reader = cfg.get("reader_login")
    execute(cursor, "USE " + ident(db))
    status = cursor.execute("SELECT CONVERT(varchar(20),DATABASEPROPERTYEX(DB_NAME(),'Status'))").fetchval()
    if status != "ONLINE":
        raise RuntimeError("Restored database is not ONLINE")
    demo = cfg["source_database"] == "demo"
    if demo:
        if cursor.execute("SELECT tag FROM dbo.DemoIdentity").fetchval() != "CRM-AI-Bridge-fixture-v1":
            raise ValueError("Unknown demo fixture")
        views = DEMO_VIEWS
    else:
        profile = json.loads(cfg["crm_profile"].read_text(encoding="utf-8-sig"))
        views = crm_views(cursor, profile)
    execute(cursor, "CREATE SCHEMA bridge AUTHORIZATION dbo")
    if not demo_test and cfg.get("provision_copy_reader") is not True:
        raise ValueError("Explicit provision_copy_reader authorization required")
    if not demo_test:
        execute(cursor, f"CREATE USER bridge_reader FOR LOGIN {ident(reader)}")
    for name, select in views.items():
        execute(cursor, f"CREATE VIEW bridge.{name} AS {select}")
        if not demo_test:
            execute(cursor, f"GRANT SELECT ON OBJECT::bridge.{name} TO bridge_reader")
    execute(cursor, "USE master")
    execute(cursor, f"ALTER DATABASE {ident(db)} SET READ_ONLY")
    # Verify effective rights and actual query plans before publishing.
    with closing(connect(db)) as check:
        cur = check.cursor()
        if not demo_test:
            execute(cur, f"EXECUTE AS LOGIN={literal(reader)} WITH NO REVERT")
            from mcp_server import check_reader
            check_reader(cur, reader)
        for tool, stmt in QUERIES.items():
            if demo or tool == "find_customer":
                cur.execute(stmt, "probe" if tool == "find_customer" else 1).fetchall()


def _legacy_demo_sync(cfg):
    state = cfg["state_dir"]
    state.mkdir(parents=True, exist_ok=True)
    entry = {"started": datetime.now(timezone.utc).isoformat()}
    try:
        with lock(state / "sync.lock"), closing(connect("master")) as conn:
            cur = conn.cursor()
            catalog = state / "active.json"
            previous = json.loads(catalog.read_text(encoding="utf-8")) if catalog.exists() else {}
            paths = list(cfg["backup_dir"].glob("*.bak"))
            if not paths:
                raise FileNotFoundError("No .bak files in configured backup directory")
            # Dedicated inbox: fail closed if any file cannot be inspected.
            candidates = [(backup_info(cur, p, cfg["source_database"]), p) for p in paths]
            h, path = max(candidates, key=lambda item: (item[0].BackupFinishDate,item[0].LastLSN,item[0].Position,str(item[1])))
            with stable_file(path):
                h = backup_info(cur, path, cfg["source_database"])
                uid = str(h.BackupSetGUID)
                finished = h.BackupFinishDate.isoformat()
                entry.update(backup=uid, version=h.SoftwareVersionMajor, database_version=h.DatabaseVersion,
                             backup_bytes=int(h.BackupSize), finished_backup=finished)
                history = previous.get("processed", [])
                if uid in history:
                    entry["status"] = "skipped"
                    return entry
                if previous and finished < previous["finished_backup"]:
                    raise ValueError("Refusing to switch to an older backup")
                db = "CRM_AI_Copy_" + uuid4().hex
                entry["database"] = db
                entry["restore_bytes"] = int(restore(cur, cfg, path, h, db))
                prepare(cur, db, cfg)
                write_json(catalog, dict(database=db, processed=history+[uid], finished_backup=finished,
                                         demo=cfg["source_database"]=="demo"))
                entry["status"] = "ok"
                return entry
    except Exception as exc:
        entry.update(status="failed", error=str(exc))
        raise
    finally:
        entry["ended"] = datetime.now(timezone.utc).isoformat()
        with (state / "sync.log").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False)+"\n")


def preview(cfg):
    """A real dry-run: inspect local inbox names only, with no SQL connection."""
    inbox = cfg["backup_dir"]
    return {"status": "dry_run", "backup_directory_exists": inbox.is_dir(),
            "backup_file_count": sum(1 for p in inbox.glob("*.bak") if p.is_file()),
            "backup_source_configured": cfg.get("backup_source_configured") is True,
            "restore_authorized": cfg.get("allow_restore") is True,
            "database_changes": False, "task_changes": False,
            "cleanup_enabled": False}


def validate_bundle(descriptor):
    """Check the same protected immutable artifacts consumed by DataService."""
    from business_rules import BUSINESS_RULE_VERSION
    from data_mapping import MAPPING_VERSION
    keys = ("base_bindings_path", "document_bindings_path", "bindings_path",
            "evidence_path", "mapping_evidence_path", "relationship_evidence_path")
    if any(not isinstance(descriptor.get(key), str) or not descriptor[key] for key in keys):
        raise PermissionError("Missing reviewed snapshot evidence and bindings bundle; activation refused")
    if descriptor.get("business_rule_version") != BUSINESS_RULE_VERSION or descriptor.get("mapping_version") != MAPPING_VERSION:
        raise PermissionError("Snapshot rules or mapping do not match this service version")
    hashes = descriptor.get("artifact_hashes")
    if not isinstance(hashes, dict) or not hashes:
        raise PermissionError("Missing immutable snapshot artifact hashes; activation refused")
    checked = {}
    private = (ROOT / "private").resolve()
    for relative, expected in hashes.items():
        if not isinstance(relative, str) or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise PermissionError("Invalid immutable artifact manifest")
        path = (ROOT / relative).resolve()
        if not path.is_relative_to(private) or path.relative_to(ROOT).as_posix() != relative:
            raise PermissionError("Snapshot artifacts must stay in protected private storage")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise PermissionError("Pinned snapshot artifact changed; activation refused")
        checked[relative] = path
    paths = {}
    for key in keys:
        path = (ROOT / descriptor[key]).resolve()
        if not path.is_relative_to(private):
            raise PermissionError("Snapshot bindings must stay in protected private storage")
        relative = path.relative_to(ROOT).as_posix()
        if relative not in checked:
            raise PermissionError("A required snapshot artifact has no immutable hash")
        paths[key] = checked[relative]
    return paths


def validate_snapshot(database, cfg, header):
    """Validate under the actual reader identity; never impersonate or grant.

    Restore runs under a restore operator.  A site-specific validator can launch
    this under the existing protected reader launcher.  Without that integration
    the default deliberately refuses an operator/admin process.  It does not
    create users, set READ_ONLY, update evidence, or infer business relationships.
    """
    if database != "FTTXRUN_REAL_TEST_20261104" and not re.fullmatch(r"CRM_AI_Copy_[0-9a-f]{32}", database):
        raise PermissionError("Only the audited local database or generated copies may be validated")
    descriptor = dict(cfg.get("snapshot_descriptor", {}))
    paths = validate_bundle(descriptor)
    required = cfg.get("required_select", {})
    if not required:
        raise PermissionError("Missing reviewed SELECT authorization checks; activation refused")
    # connect() intentionally retains its historical generated-copy boundary.
    # The fixed existing target uses the same local-only ODBC connection string.
    if database == "FTTXRUN_REAL_TEST_20261104":
        import pyodbc
        from localdb import CONNECTION
        connection = pyodbc.connect(CONNECTION + "DATABASE=" + database, autocommit=True, timeout=5)
    else:
        connection = connect(database)
    with closing(connection) as db:
        db.timeout = 5
        cur = db.cursor()
        guard = cur.execute("""SELECT CASE WHEN SERVERPROPERTY('InstanceName')='SQLEXPRESS'
            AND DB_NAME()=? AND DATABASEPROPERTYEX(DB_NAME(),'Status')='ONLINE'
            AND DATABASEPROPERTYEX(DB_NAME(),'Updateability')='READ_ONLY'
            AND USER_NAME()='crm_ai_reader' AND RIGHT(LOWER(ORIGINAL_LOGIN()),14)='\\crm_ai_reader'
            AND ORIGINAL_LOGIN()=SUSER_SNAME() AND IS_SRVROLEMEMBER('sysadmin')=0
            AND IS_MEMBER('db_owner')=0 AND HAS_PERMS_BY_NAME(NULL,NULL,'CONTROL SERVER')=0
            AND HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','CONTROL')=0
            AND NOT EXISTS(SELECT 1 FROM sys.login_token WHERE type='SERVER ROLE' AND name<>'public')
            AND NOT EXISTS(SELECT 1 FROM sys.user_token WHERE type='ROLE' AND name<>'public')
            THEN 1 ELSE 0 END""", database).fetchval()
        if guard != 1:
            raise PermissionError("New copy needs READ_ONLY and dedicated crm_ai_reader authorization; no activation or permission changes")
        for permission in ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL", "CREATE TABLE", "EXECUTE"):
            if cur.execute("SELECT HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE',?)", permission).fetchval() != 0:
                raise PermissionError("Reader has excessive database permissions; activation refused")
        for obj, columns in required.items():
            if not isinstance(columns, list) or not columns or len(obj.split(".")) != 2:
                raise ValueError("Invalid reviewed SELECT authorization list")
            for column in columns:
                if cur.execute("SELECT HAS_PERMS_BY_NAME(?,'OBJECT','SELECT',?,'COLUMN')", obj, column).fetchval() != 1:
                    raise PermissionError("Reader lacks required column SELECT; administrator configuration required")
            for permission in ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL"):
                if cur.execute("SELECT HAS_PERMS_BY_NAME(?,'OBJECT',?)", obj, permission).fetchval() != 0:
                    raise PermissionError("Reader has excessive object permissions; activation refused")
            schema, table = obj.split(".")
            cur.execute("SELECT TOP (0) " + ",".join(ident(c) for c in columns)
                        + " FROM " + ident(schema) + "." + ident(table)).fetchall()
        ids = cur.execute("""SELECT CONVERT(varchar(36),database_guid),CONVERT(varchar(36),recovery_fork_guid)
            FROM sys.database_recovery_status WHERE database_id=DB_ID()""").fetchone()
        stamp = cur.execute("SELECT CONVERT(varchar(20),@@DBTS,2)").fetchval()
        created = cur.execute("SELECT CONVERT(varchar(33),create_date,126) FROM sys.databases WHERE database_id=DB_ID()").fetchval()
        if not ids or not all((*ids, stamp, created)):
            raise PermissionError("Snapshot identity unavailable; activation refused")
        fingerprint = "/".join((*ids, stamp, created))
        for key in ("evidence_path", "mapping_evidence_path", "relationship_evidence_path"):
            evidence = json.loads(paths[key].read_text(encoding="utf-8-sig"))
            if evidence.get("snapshot") != fingerprint or not isinstance(evidence.get("edges"), dict):
                raise PermissionError("Business evidence belongs to another snapshot; revalidation required")
            if key == "evidence_path" and any(evidence.get(version) != descriptor[version]
                                               for version in ("business_rule_version", "mapping_version")):
                raise PermissionError("Snapshot business evidence has different rule or mapping versions")
        descriptor.update(database=database, snapshot_fingerprint=fingerprint,
                          database_version=str(cur.execute("SELECT SERVERPROPERTY('ProductVersion')").fetchval()),
                          restored_at=created, data_cutoff=descriptor.get("data_cutoff"),
                          validation_status="PASS")
        return descriptor


def validate_via_reader(database, cfg, header=None):
    """Use the existing DPAPI-backed Windows reader launcher, never the operator."""
    import win32api
    if win32api.GetUserName().casefold() == "crm_ai_reader":
        return validate_snapshot(database, cfg, header)
    if database != "FTTXRUN_REAL_TEST_20261104" and not re.fullmatch(r"CRM_AI_Copy_[0-9a-f]{32}", database):
        raise PermissionError("Only the audited local database or generated copies may be validated")
    def encode(value):
        if isinstance(value, Path):
            return str(value)
        raise TypeError("Invalid snapshot validation configuration")
    # ASCII JSON survives the Windows child process's inherited stdin code page.
    payload = json.dumps({"database": database, "config": cfg}, default=encode, ensure_ascii=True)
    if len(payload) > 1024 * 1024:
        raise ValueError("Snapshot validation configuration is too large")
    command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-File",
               str(ROOT / "scripts/start-reader.ps1"), "-Action", "SnapshotVerify"]
    try:
        result = subprocess.run(command, input=payload + "\n", capture_output=True, text=True,
                                encoding="utf-8", cwd=ROOT, timeout=120,
                                creationflags=subprocess.CREATE_NO_WINDOW, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Dedicated reader validation timed out; previous snapshot retained") from None
    except OSError:
        raise RuntimeError("Dedicated reader launcher unavailable; previous snapshot retained") from None
    if result.returncode != 0:
        # Child stderr/driver text may include business identifiers or credentials.
        raise PermissionError("Dedicated reader validation failed; review protected local validation evidence")
    if len(result.stdout) > 2 * 1024 * 1024:
        raise ValueError("Invalid dedicated reader validation response")
    try:
        descriptor = json.loads(result.stdout.lstrip("\ufeff"))
    except (TypeError, ValueError):
        raise ValueError("Invalid dedicated reader validation response") from None
    if not isinstance(descriptor, dict) or descriptor.get("database") != database or descriptor.get("validation_status") != "PASS":
        raise PermissionError("Dedicated reader validation did not pass")
    validate_bundle(descriptor)
    return descriptor


def sync_real(cfg, snapshot_validator=None):
    """Stage a unique restore and publish only after independent validation.

    Every stage is retained.  A failed/blocked stage cannot replace active data;
    a retry validates the retained copy instead of restoring the same backup.
    Existing snapshots and databases are never deleted by this module.
    """
    if cfg.get("backup_source_configured") is not True:
        raise ValueError("No authorized backup source configured; use the local inbox and preview first")
    if cfg.get("allow_restore") is not True:
        raise PermissionError("Restore is disabled; explicit local restore configuration required")
    if not cfg.get("snapshot_catalog"):
        raise ValueError("Real synchronization requires the shared snapshot catalog")
    if cfg.get("cleanup_enabled") is True or cfg.get("provision_copy_reader") is True:
        raise PermissionError("Automatic cleanup and real SQL permission provisioning are prohibited")
    validator = snapshot_validator or validate_via_reader
    state = cfg["state_dir"]
    state.mkdir(parents=True, exist_ok=True)
    stages = state / "candidates"
    stages.mkdir(exist_ok=True)
    entry = {"started": datetime.now(timezone.utc).isoformat(), "mode": "real", "cleanup_enabled": False}
    try:
        with lock(state / "sync.lock"), closing(connect("master")) as conn:
            cur = conn.cursor()
            catalog = SnapshotCatalog(cfg["snapshot_catalog"])
            previous = catalog.active() if (catalog.root / "active.json").exists() else {}
            paths = list(cfg["backup_dir"].glob("*.bak"))
            if not paths:
                raise FileNotFoundError("No .bak files in the authorized local inbox")
            candidates = [(backup_info(cur, p, cfg["source_database"]), p) for p in paths]
            header, path = max(candidates, key=lambda item: (item[0].BackupFinishDate, item[0].LastLSN,
                                                            item[0].Position, str(item[1])))
            with stable_file(path):
                header = backup_info(cur, path, cfg["source_database"])
                uid = str(header.BackupSetGUID)
                finished = header.BackupFinishDate.isoformat()
                entry.update(backup_set_guid=uid, backup_finished_at=finished,
                             source_version=int(header.SoftwareVersionMajor),
                             backup_database_version=int(header.DatabaseVersion))
                if any(item.get("backup_set_guid") == uid for item in catalog.published_snapshots()):
                    entry["status"] = "skipped"
                    return entry
                if previous.get("backup_finished_at") and finished < previous["backup_finished_at"]:
                    raise ValueError("Refusing to switch to an older backup")
                stage_path = stages / (hashlib.sha256(uid.encode()).hexdigest() + ".json")
                stage = json.loads(stage_path.read_text(encoding="utf-8")) if stage_path.exists() else None
                if stage:
                    if stage.get("backup_set_guid") != uid or stage.get("phase") not in ("restored", "validation_failed"):
                        raise RuntimeError("A prior restore is incomplete; retained candidate requires manual review")
                    database = stage["database"]
                else:
                    database = "CRM_AI_Copy_" + uuid4().hex
                    stage = {"database": database, "backup_set_guid": uid, "phase": "restoring"}
                    write_json(stage_path, stage)
                    try:
                        entry["restore_bytes"] = int(restore(cur, cfg, path, header, database))
                    except Exception:
                        stage["phase"] = "restore_failed"
                        write_json(stage_path, stage)
                        raise
                    stage["phase"] = "restored"
                    write_json(stage_path, stage)
                entry["database"] = database
                try:
                    descriptor = validator(database, cfg, header)
                    if not isinstance(descriptor, dict) or descriptor.get("database") != database or descriptor.get("validation_status") != "PASS":
                        raise PermissionError("Independent snapshot validation did not pass")
                    descriptor.update(backup_set_guid=uid, backup_finished_at=finished)
                    if not descriptor.get("snapshot_id"):
                        identity = "/".join(str(descriptor.get(key, "")) for key in (
                            "snapshot_fingerprint", "business_rule_version", "mapping_version"))
                        descriptor["snapshot_id"] = "snapshot-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
                    # The only commit point.  Old tasks still resolve old manifests.
                    catalog.publish(descriptor)
                except Exception:
                    stage["phase"] = "validation_failed"
                    write_json(stage_path, stage)
                    raise
                entry.update(status="ok", snapshot_id=descriptor["snapshot_id"])
                return entry
    except Exception as exc:
        # Avoid raw driver errors, SQL text, paths containing names, or parameters.
        entry.update(status="failed", error_type=type(exc).__name__)
        raise
    finally:
        entry["ended"] = datetime.now(timezone.utc).isoformat()
        try:
            with (state / "sync.log").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass  # A diagnostic write must not misreport a completed atomic commit.


def sync(cfg, snapshot_validator=None):
    # The view/user provisioning path remains isolated to the historical fixture.
    if cfg["source_database"] == "demo":
        return _legacy_demo_sync(cfg)
    return sync_real(cfg, snapshot_validator=snapshot_validator)


def load_config(path):
    cfg = config(path)
    base = Path(path).resolve().parent
    if "snapshot_catalog" in cfg:
        cfg["snapshot_catalog"] = (base / cfg["snapshot_catalog"]).resolve()
        if not re.fullmatch(r"[A-Za-z]:", cfg["snapshot_catalog"].drive):
            raise ValueError("snapshot_catalog must be on a local drive")
    for key in ("evidence_path", "bindings_path"):
        if cfg.get("snapshot_descriptor", {}).get(key):
            cfg["snapshot_descriptor"][key] = str((base / cfg["snapshot_descriptor"][key]).resolve())
    return cfg


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    cfg = load_config(args.config)
    print(json.dumps(preview(cfg) if args.dry_run else sync(cfg), ensure_ascii=False))
