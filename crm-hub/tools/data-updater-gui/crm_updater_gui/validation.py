"""Translate the portable enterprise profile into immutable runtime evidence."""
import copy
import json
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from bridge_storage import ident
from crm_updater_gui.profile import BINDING_KEYS, EVIDENCE_KEYS, validate_candidate_scope
from query_policy import snapshot


def table_name(name):
    schema, table = name.split(".")
    return f"{ident(schema)}.{ident(table)}"


def normalize_row(row):
    result = dict(row)
    quantities = {"quantity", "sales_amount", "purchase_amount_rmb", "original_sales_quantity",
                  "original_sales_standard_quantity", "released_standard_quantity", "sales_unit_price_original",
                  "original_sales_line_amount", "purchase_unit_price_rmb"}
    for key, value in row.items():
        if isinstance(value, (date, datetime)):
            result[key] = value.isoformat()
        elif key == "currency" and isinstance(value, str):
            code = value.strip().upper()
            result[key] = "CNY" if code == "RMB" else code
        elif key in quantities and value is not None:
            if isinstance(value, bool) or not Decimal(str(value)).is_finite():
                raise ValueError("Invalid quantity or amount")
            result[key] = Decimal(str(value))
    return result


class Artifacts:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def __call__(self, context, key):
        relative = context[key]
        target = (self.root / relative).resolve()
        if not target.is_relative_to(self.root / "bundles") or target.relative_to(self.root).as_posix() != relative:
            raise ValueError("快照文件路径无效")
        if sha256(target.read_bytes()).hexdigest() != context["artifact_hashes"].get(relative):
            raise ValueError("快照文件完整性校验失败")
        return target

    def bundle(self, profile, database, fingerprint, version, backup, previous, evidence):
        snapshot_id = "snapshot-" + uuid4().hex
        directory = self.root / "bundles" / snapshot_id
        directory.mkdir(parents=True)
        descriptor = {"snapshot_id": snapshot_id, "database": database, "snapshot_fingerprint": fingerprint,
                      "database_version": version, "data_cutoff": None, "profile_id": profile.profile_id,
                      "business_rule_version": profile.business_rule_version, "mapping_version": profile.mapping_version,
                      "backup_set_guid": backup[0], "backup_finished_at": backup[1],
                      "previous_snapshot": previous and previous["snapshot_id"], "artifact_hashes": {}}
        for key in (*BINDING_KEYS, *EVIDENCE_KEYS):
            payload = profile.bindings[key] if key in BINDING_KEYS else evidence[key]
            path = directory / (key + ".json")
            data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            path.write_bytes(data)
            relative = path.relative_to(self.root).as_posix()
            descriptor[key] = relative
            descriptor["artifact_hashes"][relative] = sha256(data).hexdigest()
        return descriptor


def inspect_copy(cur, profile, report):
    evidence = copy.deepcopy(profile.evidence)
    for table, columns in profile.required_select.items():
        known = {row[0]: list(row[1:]) for row in cur.execute("""SELECT c.name,TYPE_NAME(c.system_type_id),
                c.max_length,c.precision,c.scale,c.is_nullable,c.collation_name
                FROM sys.columns c JOIN sys.tables t ON c.object_id=t.object_id WHERE t.object_id=OBJECT_ID(?)""", table)}
        expected = profile.reference_columns.get(table, {})
        if any(col not in known or (col in expected and known[col] != expected[col]) for col in columns):
            raise ValueError(f"核心字段缺失或类型变化：{table}")
    mapping = evidence["mapping_evidence_path"]
    for item in mapping["business_tables"]:
        count = cur.execute(f"SELECT COUNT_BIG(*) FROM {table_name(item['table'])} OPTION(MAXDOP 1)").fetchval()
        if item["rows"] and not count:
            raise ValueError(f"原有非空业务表变为空表：{item['table']}")
        item["rows"] = count
    for key, edge in mapping["edges"].items():
        if edge["status"] != "已验证":
            continue
        parent = table_name("csidbo." + edge["parent"])
        child = table_name("csidbo." + edge["child"])
        pk, fk = ident(edge["parent_field"]), ident(edge["child_field"])
        parents, nonnull, distinct = cur.execute(f"SELECT COUNT_BIG(*),COUNT_BIG({pk}),COUNT_BIG(DISTINCT {pk}) FROM {parent} OPTION(MAXDOP 1)").fetchone()
        children, refs, unique, matches, multiple = cur.execute(f"""SELECT COUNT_BIG(*),COUNT_BIG(c.{fk}),COUNT_BIG(DISTINCT c.{fk}),
            COUNT_BIG(CASE WHEN p.n>0 THEN 1 END),COUNT_BIG(CASE WHEN p.n>1 THEN 1 END) FROM {child} c
            LEFT JOIN(SELECT {pk},COUNT_BIG(*) n FROM {parent} GROUP BY {pk}) p ON p.{pk}=c.{fk} OPTION(MAXDOP 1)""").fetchone()
        if (nonnull-distinct > edge["parent_duplicate_rows"] or multiple > edge["multi_parent_child_rows"]
                or parents-nonnull > edge["parent_nulls"] or children-refs > edge["child_nulls"]
                or refs-matches > edge["orphan_nonnull"] or (edge["cardinality"] == "一对一" and refs != unique)):
            raise ValueError(f"已审核的关联验证失败：{key}")
        edge.update(parent_rows=parents, parent_nulls=parents-nonnull, parent_duplicate_rows=nonnull-distinct,
                    child_rows=children, child_nulls=children-refs, child_distinct=unique, matched=matches,
                    orphan_nonnull=refs-matches, multi_parent_child_rows=multiple, match_rate=matches/refs if refs else None)
        relations = evidence["relationship_evidence_path"]["edges"]
        if key in relations:
            relations[key] = edge
    report["core_counts"] = {item["table"]: item["rows"] for item in mapping["business_tables"]}
    result = validate_candidate_scope(cur, profile)
    report["business_scope"] = result
    if result["status"] != "PASS":
        raise ValueError(f"CRM 历史业务范围验证失败：{result['reason']}")
    fingerprint = snapshot(cur)
    if fingerprint != result["new_snapshot"]:
        raise ValueError("验证过程中副本指纹发生变化")
    for data in evidence.values():
        data["snapshot"] = fingerprint
    evidence["evidence_path"]["inherited_scope_validation"] = result
    return fingerprint, evidence
