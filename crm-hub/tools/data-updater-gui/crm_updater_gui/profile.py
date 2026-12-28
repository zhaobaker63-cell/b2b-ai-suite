"""Portable SQL Server CRM adapter. Profiles are private and contain no credentials."""
from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile


ADAPTER_ID = "crm-sqlserver"
PROFILE_VERSION = 1
MAX_SIZE = 4 * 1024 * 1024
BINDING_KEYS = ("base_bindings_path", "document_bindings_path", "bindings_path")
EVIDENCE_KEYS = ("evidence_path", "mapping_evidence_path", "relationship_evidence_path")
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
# Approval anchors for the reviewed adapter revision. No SQL, row IDs or columns are embedded here.
_READ_SCOPE_DIGEST = "aac390190c93f57a9cc10e7ec2c47d099c7f54bd2353285d0a3aa82231a3835b"
_REVIEWED_BINDING_DIGEST = "2eaf20c34e22659f64edf6879189dbd461294a848db0200e84217520777f46f4"
_SCOPE_REFERENCE_DIGEST = "50f7b7971b95769bb663c3d4b0993241040b72f0c71abcc8f591cdf2539bf500"


@dataclass(frozen=True)
class EnterpriseProfile:
    adapter_id: str
    version: int
    profile_id: str
    source_database: str
    source_family_guid: str
    reference_backup_at: str
    reference_backup_guid: str
    fingerprint: str
    business_rule_version: str
    mapping_version: str
    required_select: dict[str, list[str]]
    reference_columns: dict
    scope_reference: dict
    bindings: dict
    evidence: dict


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("适配文件存在重复字段")
        result[key] = value
    return result


def _json(raw):
    if len(raw) > MAX_SIZE:
        raise ValueError("适配文件超出大小限制")
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object)


def _read(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_SIZE + 1)
    if len(raw) > MAX_SIZE:
        raise ValueError("适配文件超出大小限制")
    return raw


def _legacy_values(raw):
    """Decode legacy constants and dictionary population without executing Python."""
    names = {}

    def value(node):
        if isinstance(node, ast.Name) and node.id in names:
            return names[node.id]
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            container = names[node.value.id]
            key = value(node.slice)
            if isinstance(container, dict) and isinstance(key, str):
                return container[key]
            raise ValueError("不支持的旧版绑定索引")
        return ast.literal_eval(node)

    def assign(node):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            raise ValueError("旧版绑定只允许静态赋值")
        target, data = node.targets[0], value(node.value)
        if isinstance(target, ast.Name) and target.id.isupper():
            names[target.id] = data
        elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id == "QUERIES":
            key = value(target.slice)
            if not isinstance(key, str) or not isinstance(data, str) or not isinstance(names.get("QUERIES"), dict):
                raise ValueError("无效的静态查询绑定")
            names["QUERIES"][key] = data
        else:
            raise ValueError("不支持的旧版绑定赋值")

    for node in ast.parse(raw.decode("utf-8-sig")).body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == "_tool" and len(node.body) == 1 and not node.orelse:
            items = ast.literal_eval(node.iter)
            if not isinstance(items, (list, tuple)) or len(items) > 100 or not all(isinstance(item, str) for item in items):
                raise ValueError("无效的旧版绑定列表")
            for item in items:
                names["_tool"] = item
                assign(node.body[0])
            names.pop("_tool", None)
        else:
            assign(node)
    return {key: value for key, value in names.items() if not key.startswith("_")}


_FORBIDDEN = re.compile(r";|--|/\*|\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|MERGE|CREATE|GRANT|"
    r"REVOKE|DENY|BACKUP|RESTORE|DBCC|WAITFOR|KILL|SHUTDOWN|EXEC(?:UTE)?|INTO|OPENROWSET|OPENQUERY|"
    r"OPENDATASOURCE|OPENXML|BULK|RECONFIGURE|USE|xp_\w+|sp_\w+)\b", re.I)
_PART = r"(?:\[[^\[\]]+\]|\"[^\"]+\"|[A-Za-z_]\w*)"
_REMOTE = re.compile(_PART + r"\s*\.\s*(?:" + _PART + r")?\s*\.\s*" + _PART, re.I)


def _safe_query(sql):
    if (not isinstance(sql, str) or len(sql) > 100_000 or not re.match(r"^SELECT\s", sql, re.I)
        or _FORBIDDEN.search(sql) or _REMOTE.search(sql)):
        raise ValueError("适配文件包含不允许的 SQL")


def _validate_binding(data):
    if not isinstance(data, dict) or not isinstance(data.get("QUERIES"), dict) or not data["QUERIES"]:
        raise ValueError("适配文件缺少固定查询绑定")
    if set(data) - {"QUERIES", "OUTPUT_FIELDS", "NEEDS", "SOURCES", "BUSINESS_RULE_VERSION", "MAPPING_VERSION",
                    "CLASSIFICATION_SCOPE", "APPROVED_PERIOD", "APPROVED_SOURCE_LINE_IDS", "SCOPE_SHA256", "SNAPSHOT", "BASE"}:
        raise ValueError("适配文件包含不支持的绑定属性")
    if len(data["QUERIES"]) > 40:
        raise ValueError("固定查询绑定超出范围")
    for name, sql in data["QUERIES"].items():
        if not _IDENTIFIER.fullmatch(name):
            raise ValueError("无效的固定查询名称")
        _safe_query(sql)
    if "BASE" in data:
        _safe_query(data["BASE"])
    for key in ("OUTPUT_FIELDS", "NEEDS"):
        if key in data and (not isinstance(data[key], dict) or set(data[key]) - set(data["QUERIES"]) or any(
            not isinstance(values, (list, tuple)) or not all(isinstance(v, str) and _IDENTIFIER.fullmatch(v) for v in values)
            for values in data[key].values())):
            raise ValueError("无效的查询结果或关联清单")
    return data


def load_binding(path):
    """Load a frozen JSON binding or interpret supported legacy constant assignments."""
    path = Path(path)
    raw = _read(path)
    if path.suffix.lower() == ".py":
        return SimpleNamespace(**_validate_binding(_legacy_values(raw)))
    if path.suffix.lower() == ".json":
        return SimpleNamespace(**_validate_binding(_json(raw)))
    raise ValueError("不支持的查询绑定格式")


def _profile(payload):
    if not isinstance(payload, dict) or set(payload) != set(EnterpriseProfile.__annotations__) - {"profile_id"}:
        raise ValueError("企业适配文件字段不完整")
    if payload["adapter_id"] != ADAPTER_ID or type(payload["version"]) is not int or payload["version"] != PROFILE_VERSION:
        raise ValueError("当前程序不支持该企业适配版本")
    source = payload["source_database"]
    if not isinstance(source, str) or not 0 < len(source) <= 128 or any(ord(c) < 32 for c in source):
        raise ValueError("适配文件缺少有效的源库名")
    for key in ("source_family_guid", "reference_backup_guid"):
        if str(UUID(payload[key])) != payload[key]:
            raise ValueError("适配文件备份标识无效")
    datetime.fromisoformat(payload["reference_backup_at"])
    scope = payload["required_select"]
    if not isinstance(scope, dict) or _digest(scope) != _READ_SCOPE_DIGEST:
        raise ValueError("适配文件读取字段与审核清单不一致")
    if not isinstance(payload["reference_columns"], dict) or set(payload["reference_columns"]) - set(scope):
        raise ValueError("无效的参考列定义")
    if set(payload["bindings"]) != set(BINDING_KEYS) or set(payload["evidence"]) != set(EVIDENCE_KEYS):
        raise ValueError("缺少已审核绑定或证据")
    for binding in payload["bindings"].values():
        _validate_binding(binding)
    reviewed = {key: {k: v for k, v in binding.items() if k != "SNAPSHOT"} for key, binding in payload["bindings"].items()}
    if _digest(reviewed) != _REVIEWED_BINDING_DIGEST:
        raise ValueError("适配文件的固定查询与审核版本不一致")
    fingerprint = payload["fingerprint"]
    if not isinstance(fingerprint, str) or not fingerprint or any(data.get("snapshot") != fingerprint for data in payload["evidence"].values()):
        raise ValueError("参考证据与快照不匹配")
    order = payload["bindings"]["bindings_path"]
    evidence = payload["evidence"]["evidence_path"]
    ref = payload["scope_reference"]
    if _digest({key: value for key, value in ref.items() if key != "old_snapshot"}) != _SCOPE_REFERENCE_DIGEST:
        raise ValueError("适配文件的业务范围摘要与审核版本不一致")
    if (order.get("SNAPSHOT") != fingerprint or ref.get("old_snapshot") != fingerprint or ref.get("status") != "PASS"
        or ref.get("signature_version") != "1" or ref.get("approved_period") != evidence.get("approved_period")
        or ref.get("scope_sha256") != evidence.get("scope_sha256") or evidence.get("independent_sql", {}).get("status") != "PASS"
        or any(payload[key] != evidence.get(key) or payload[key] != order.get(key.upper()) or payload[key] != ref.get(key)
               for key in ("business_rule_version", "mapping_version"))):
        raise ValueError("适配文件的版本或业务范围证据不匹配")
    if any(not isinstance(ref.get(key), str) or not _SHA.fullmatch(ref[key])
           for key in ("old_scope_signature", "old_classification_signature", "scope_sha256")):
        raise ValueError("适配文件缺少已验证数据摘要")
    ids = ref.get("classification_line_ids")
    if not isinstance(ids, list) or not 0 < len(ids) <= 100 or not all(type(n) is int and 0 < n <= 2147483647 for n in ids):
        raise ValueError("适配文件缺少已审核的定向分类依据")
    relationship = payload["evidence"]["relationship_evidence_path"]
    if relationship.get("edges", {}).get("contract_product", {}).get("status") == "已验证":
        raise ValueError("适配文件试图启用未经审核的关联")
    return EnterpriseProfile(profile_id=_digest(payload), **payload)


def load_profile(path):
    """Read only a size-limited, checksum-verified profile.json from the archive."""
    path = Path(path)
    try:
        if path.stat().st_size > MAX_SIZE:
            raise ValueError("企业适配包超出大小限制")
        with ZipFile(path) as archive:
            files = archive.infolist()
            if len(files) != 1 or files[0].filename != "profile.json" or not 0 < files[0].file_size <= MAX_SIZE:
                raise ValueError("适配包只允许包含单个 profile.json")
            with archive.open(files[0]) as stream:
                content = _json(stream.read(MAX_SIZE + 1))
        if set(content) != {"sha256", "profile"} or _digest(content["profile"]) != content["sha256"]:
            raise ValueError("企业适配包完整性校验失败")
        return _profile(content["profile"])
    except (BadZipFile, KeyError, TypeError, AttributeError, OverflowError, RecursionError, RuntimeError, UnicodeError) as exc:
        raise ValueError("企业适配包损坏或格式无效") from exc


def _write_profile(path, payload):
    profile = _profile(payload)
    raw = _canonical({"sha256": profile.profile_id, "profile": payload})
    if len(raw) > MAX_SIZE:
        raise ValueError("企业适配包超出大小限制")
    with ZipFile(path, "x", compression=ZIP_DEFLATED) as archive:
        archive.writestr("profile.json", raw)
    return profile


def _frozen_artifact(workspace, manifest, key):
    path = (workspace / manifest[key]).resolve()
    if not path.is_relative_to((workspace / "private").resolve()):
        raise PermissionError("只允许从受保护的已审核目录导出")
    expected = manifest["artifact_hashes"].get(path.relative_to(workspace).as_posix())
    if hashlib.sha256(_read(path)).hexdigest() != expected:
        raise ValueError("已审核绑定内容发生变化")
    return path


def export_workspace_profile(workspace, output, *, source_family_guid, reference_columns=None):
    """Export the existing reviewed bundle and validated scope digest, never credentials."""
    from fresh_business_scope import targeted_catalogue_ids

    root = Path(workspace).resolve()
    catalog = root / "private/snapshots"
    pointer = _json(_read(catalog / "active.json"))
    snapshot_id = pointer["snapshot_id"]
    if not re.fullmatch(r"snapshot-[0-9a-f]{32}", snapshot_id):
        raise ValueError("活动快照标识无效")
    manifest = _json(_read(catalog / "manifests" / f"{snapshot_id}.json"))
    if manifest["snapshot_id"] != snapshot_id or manifest.get("validation_status") != "PASS":
        raise ValueError("活动快照未通过验证")
    bindings = {key: vars(load_binding(_frozen_artifact(root, manifest, key))) for key in BINDING_KEYS}
    evidence = {key: _json(_read(_frozen_artifact(root, manifest, key))) for key in EVIDENCE_KEYS}
    order = evidence["evidence_path"]
    fingerprint = manifest["snapshot_fingerprint"]
    reference = None
    for path in sorted((root / "private/manual-update").glob("update-*.json")):
        report = _json(_read(path))
        scope = report.get("business_scope", {})
        if scope.get("old_snapshot") == fingerprint and scope.get("status") == "PASS" and report.get("integrity") == "PASS":
            reference = report
            break
    if reference is None:
        raise ValueError("缺少活动快照的已验证季度数据摘要")
    original = _json(_read(root / "private/manual-update.json"))
    # Keep only necessary business evidence. Source paths, raw records, and machine names stay local.
    ids = targeted_catalogue_ids(root, order)
    keep = {"status", "signature_version", "old_snapshot", "approved_period", "business_rule_version", "mapping_version",
            "scope_sha256", "reviewed_lines", "included_lines", "old_quarter_rows", "old_scope_signature", "old_classification_signature"}
    scope_reference = {key: reference["business_scope"][key] for key in keep}
    scope_reference["classification_line_ids"] = ids
    for key in ("database_access", "source_artifacts", "report_reference"):
        order.pop(key, None)
    order["independent_sql"].pop("checks", None)
    order["independent_sql"].pop("evidence", None)
    order["report_reference"] = "enterprise-profile:reviewed-quarter"
    for edge in evidence["mapping_evidence_path"]["edges"].values():
        edge.pop("validation_sql", None)
    payload = {"adapter_id": ADAPTER_ID, "version": PROFILE_VERSION, "source_database": original["source_database"],
               "source_family_guid": str(UUID(str(source_family_guid))),
               "reference_backup_at": reference["backup_finished_at"], "reference_backup_guid": str(UUID(reference["backup_set_guid"])),
               "fingerprint": fingerprint, "business_rule_version": manifest["business_rule_version"], "mapping_version": manifest["mapping_version"],
               "required_select": original["required_select"], "reference_columns": reference_columns or {},
               "scope_reference": scope_reference, "bindings": bindings, "evidence": evidence}
    return _write_profile(output, payload)


def validate_candidate_scope(cursor, profile, order_module=None):
    """Compare both reviewed quarter signatures on a portable local READ_ONLY candidate."""
    from business_rules import BUSINESS_RULE_VERSION, approved_quarter
    from fresh_business_scope import (_SCOPE_SQL, _Blocked, _read as query, _require, _row_hashes, _signature,
                                      _snapshot, _verify_reference, classification_query)

    result = {"status": "BLOCKED", "reusable": False, "signature_version": "1"}
    try:
        order = order_module or SimpleNamespace(**profile.bindings["bindings_path"])
        evidence = profile.evidence["evidence_path"]
        ref = profile.scope_reference
        ids = evidence["approved_source_line_ids"]
        period = approved_quarter(*ref["approved_period"])
        _require(ids and sorted(set(ids)) == ids and all(type(value) is int and value > 0 for value in ids), "INVALID_APPROVED_SCOPE")
        digest = hashlib.sha256(",".join(map(str, ids)).encode()).hexdigest()
        _require(order.SNAPSHOT == profile.fingerprint == ref["old_snapshot"] == evidence["snapshot"] and
                 BUSINESS_RULE_VERSION == order.BUSINESS_RULE_VERSION == ref["business_rule_version"] and
                 order.MAPPING_VERSION == ref["mapping_version"] and digest == order.SCOPE_SHA256 == ref["scope_sha256"] and
                 list(order.APPROVED_SOURCE_LINE_IDS) == ids and list(order.APPROVED_PERIOD) == ref["approved_period"], "FROZEN_BINDING_MISMATCH")
        identity = _snapshot(cursor)
        rows = query(cursor, _SCOPE_SQL, period)
        scope_digest = _signature(_row_hashes(rows))
        _require(len(rows) == ref["old_quarter_rows"] and scope_digest == ref["old_scope_signature"], "QUARTER_DATA_CHANGED")
        reviewed, included = _verify_reference(rows, evidence, set(ids))
        _require((reviewed, included) == (ref["reviewed_lines"], ref["included_lines"]), "FROZEN_REVIEW_COUNT_MISMATCH")
        target_ids = ref["classification_line_ids"]
        classification = query(cursor, classification_query(target_ids), (*target_ids, *period))
        catalogue_digest = _signature(_row_hashes(classification))
        _require(catalogue_digest == ref["old_classification_signature"], "CLASSIFICATION_EVIDENCE_CHANGED")
        _require(_snapshot(cursor) == identity, "SNAPSHOT_CHANGED_DURING_VALIDATION")
        result.update(status="PASS", reusable=True, reason="FROZEN_QUARTER_UNCHANGED", new_snapshot=identity,
                      reviewed_lines=reviewed, included_lines=included, new_quarter_rows=len(rows),
                      new_scope_signature=scope_digest, new_classification_signature=catalogue_digest, scope_sha256=digest)
    except _Blocked as exc:
        result["reason"] = str(exc)
    except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError):
        result["reason"] = "INVALID_FROZEN_EVIDENCE"
    except Exception:
        result["reason"] = "SCOPE_READ_FAILED"
    return result
