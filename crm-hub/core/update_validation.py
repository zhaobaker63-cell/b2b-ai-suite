"""Verify a new local restore and build its immutable query evidence."""
import hashlib
import importlib.util
import json
import re
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pyodbc
from localdb import ROOT, CONNECTION, connect, ident
from query_policy import TARGET, select_sql, snapshot
from sync import execute, validate_bundle


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def table_name(name):
    schema, table = name.split(".")
    return f"{ident(schema)}.{ident(table)}"


def fields(cur, table, columns):
    found = {r[0]: tuple(r[1:]) for r in cur.execute("""SELECT c.name, TYPE_NAME(c.system_type_id),
        c.max_length,c.precision,c.scale,c.is_nullable,c.collation_name
        FROM sys.columns c JOIN sys.tables t ON c.object_id=t.object_id
        WHERE t.object_id=OBJECT_ID(?)""", table)}
    if not set(columns) <= found.keys():
        raise ValueError(f"核心表或已审核字段缺失：{table}")
    return {column: found[column] for column in columns}


def revalidate_mapping(cur, mapping):
    for entry in mapping["business_tables"]:
        table = table_name(entry["table"])
        count = cur.execute(f"SELECT COUNT_BIG(*) FROM {table} OPTION(MAXDOP 1)").fetchval()
        if entry["rows"] and not count:
            raise ValueError(f"原有非空业务表变为空表：{entry['table']}")
        entry["rows"] = count
    for name, edge in mapping["edges"].items():
        if edge["status"] != "已验证":
            continue
        parent_sql, child_sql = edge["validation_sql"]
        parents, not_null, distinct = cur.execute(select_sql({"find_customer": parent_sql}, "find_customer")).fetchone()
        children, child_nonnull, child_distinct, matches, multiple = cur.execute(select_sql({"find_customer": child_sql}, "find_customer")).fetchone()
        orphans = child_nonnull - matches
        if (not_null - distinct > edge["parent_duplicate_rows"] or multiple > edge["multi_parent_child_rows"]
            or parents - not_null > edge["parent_nulls"] or children - child_nonnull > edge["child_nulls"]
            or orphans > edge["orphan_nonnull"] or (edge["cardinality"] == "一对一" and child_nonnull != child_distinct)):
            raise ValueError(f"关联未通过现有验证标准：{name}")
        edge.update(parent_rows=parents, parent_nulls=parents - not_null, parent_duplicate_rows=not_null - distinct,
                    child_rows=children, child_nulls=children - child_nonnull, child_distinct=child_distinct,
                    matched=matches, orphan_nonnull=orphans, multi_parent_child_rows=multiple,
                    match_rate=matches / child_nonnull if child_nonnull else None)


def make_candidate(master, previous, database, required, metadata, log):
    from fresh_business_scope import validate_scope

    if not re.fullmatch(r"CRM_AI_Copy_[0-9a-f]{32}", database):
        raise ValueError("只允许验证本程序生成的新副本")
    name = ident(database)
    paths = validate_bundle(previous)
    status = master.execute("""SELECT is_read_only, is_trustworthy_on, is_db_chaining_on, is_broker_enabled,
        user_access_desc FROM sys.databases WHERE name=? AND state_desc='ONLINE'""", database).fetchone()
    if not status or status.user_access_desc not in {"RESTRICTED_USER", "MULTI_USER"}:
        raise ValueError("候选库未恢复至 ONLINE")
    if not status.is_read_only:
        if status.user_access_desc != "RESTRICTED_USER":
            raise ValueError("可写的候选库未处于受限模式")
        execute(master, f"ALTER DATABASE {name} SET READ_ONLY WITH NO_WAIT")
    if status.is_trustworthy_on or status.is_db_chaining_on or status.is_broker_enabled:
        raise ValueError("新副本开启了不允许的跨库或 Broker 设置")
    log("正在执行 DBCC CHECKDB 数据完整性检查…")
    execute(master, f"DBCC CHECKDB ({name}) WITH NO_INFOMSGS, ALL_ERRORMSGS")
    metadata["integrity"] = "PASS"
    log("完整性检查通过。正在核对核心表、关联和第三季度业务范围…")
    mapping = load_json(paths["mapping_evidence_path"])
    relationships = load_json(paths["relationship_evidence_path"])
    order = load_json(paths["evidence_path"])
    spec = importlib.util.spec_from_file_location("manual_frozen_order", paths["bindings_path"])
    order_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(order_module)
    old_name = previous["database"]
    old_db = pyodbc.connect(CONNECTION + "DATABASE=" + TARGET, autocommit=True, timeout=5) if old_name == TARGET else connect(old_name)
    with closing(old_db) as source, closing(connect(database)) as candidate:
        source.timeout = candidate.timeout = 90
        old, new = source.cursor(), candidate.cursor()
        if snapshot(old) != previous["snapshot_fingerprint"]:
            raise ValueError("当前活动副本指纹已改变")
        for table, columns in required.items():
            if fields(old, table, columns) != fields(new, table, columns):
                raise ValueError(f"核心表字段类型或结构变化：{table}")
        revalidate_mapping(new, mapping)
        for key, edge in mapping["edges"].items():
            if key in relationships["edges"]:
                relationships["edges"][key] = edge
        metadata["core_counts"] = {entry["table"]: entry["rows"] for entry in mapping["business_tables"]}
        evidence = validate_scope(old, new, order_module, order)
        metadata["business_scope"] = evidence
        if evidence["status"] != "PASS":
            raise ValueError("历史订单分类或来源发生变化，未通过原 TOP10/TOP3 口径验证")
        fingerprint = snapshot(new)
        reader_exists = new.execute("""SELECT COUNT(*) FROM sys.database_principals WHERE name='crm_ai_reader'
            AND sid=SUSER_SID(CONVERT(nvarchar(128),SERVERPROPERTY('MachineName'))+N'\\crm_ai_reader')""").fetchval()
        if reader_exists != 1:
            raise PermissionError("新副本缺少现有本机专用读取用户的映射。保留原数据源")
        guest = new.execute("""SELECT COUNT(*) FROM sys.database_permissions WHERE grantee_principal_id=DATABASE_PRINCIPAL_ID('guest')
            AND state IN('G','W') AND permission_name='CONNECT'""").fetchval()
        if guest:
            raise PermissionError("新副本允许 guest 访问。保留原数据源")
    if status.user_access_desc == "RESTRICTED_USER":
        execute(master, f"ALTER DATABASE {name} SET MULTI_USER WITH NO_WAIT")

    snapshot_id = "snapshot-" + uuid4().hex
    bundle = ROOT / "private/snapshots/bundles" / snapshot_id
    bundle.mkdir()
    descriptor = {k: previous[k] for k in ("business_rule_version", "mapping_version")}
    descriptor.update(snapshot_id=snapshot_id, database=database, snapshot_fingerprint=fingerprint,
                      database_version=metadata["sql_server_version"], data_cutoff=None,
                      validation_reference=metadata["report"], artifact_hashes={},
                      backup_set_guid=metadata["backup_set_guid"], backup_finished_at=metadata["backup_finished_at"],
                      previous_snapshot=previous["snapshot_id"])
    order["report_reference"] = metadata["report"]
    order["inherited_scope_validation"] = evidence
    order["database_access"].update(database=database, snapshot=fingerprint)
    # Rebind only the snapshot constant. The frozen SQL and business scope stay byte-identical.
    order_binding = bundle / "bindings_path.py"
    order_binding.write_bytes(paths["bindings_path"].read_bytes() + f"\nSNAPSHOT = {fingerprint!r}\n".encode("utf-8"))
    paths["bindings_path"] = order_binding
    for key, data in (("mapping_evidence_path", mapping), ("relationship_evidence_path", relationships), ("evidence_path", order)):
        data["snapshot"] = fingerprint
        target = bundle / (key + ".json")
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        paths[key] = target
    for key, path in paths.items():
        relative = path.relative_to(ROOT).as_posix()
        descriptor[key] = relative
        descriptor["artifact_hashes"][relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return descriptor
