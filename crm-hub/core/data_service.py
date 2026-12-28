"""Independent local data API. No MCP, language model, network listener or arbitrary SQL."""
import inspect
import json
import logging
import os
import sys
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from threading import RLock
from uuid import uuid4
from typing import Annotated

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, validate_call
from data_repository import DataRepository, RelationshipUnavailable, SessionHandles
from business_queries import (SEARCH, LIMIT, ID_VALUE, register_documents, register_analytics)

TASK_ID = Annotated[str, Field(strict=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")] | None
_task_id = TypeAdapter(TASK_ID)


def json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    raise TypeError("Unsupported query result type")


class FunctionRegistry:
    """Business function registry, deliberately independent of a transport SDK."""
    def __init__(self):
        self.functions = {}

    def tool(self, name=None, description=None, **ignored):
        def register(fn):
            if description:
                fn.__doc__ = description
            self.functions[name or fn.__name__] = fn
            return fn
        return register


class DataService:
    def __init__(self, catalog=None, executor_factory=None, *, artifacts=None, binding_loader=None,
                 mapping_version=None, normalize_row=None, source_extension=None,
                 repository_factory=None):
        if catalog is None:
            from localdb import ROOT
            from snapshot_catalog import SnapshotCatalog
            catalog = SnapshotCatalog(ROOT / "private/snapshots")
        self.catalog = catalog
        self.executor_factory = executor_factory
        self.repository_factory = repository_factory
        self.executor: DataRepository | None
        self.artifacts = artifacts
        self.binding_loader = binding_loader
        self.mapping_version = mapping_version
        self.normalize_row = normalize_row
        self.handles = SessionHandles(allow_raw_ids=True)
        self.lock = RLock()
        self.context = None
        self.default_task = None
        self.executors = {}
        self.executor = None
        self.registry = FunctionRegistry()
        register_documents(self.registry, self.read, self.handles.resolve, evidence_loader=self.mapping_evidence)
        register_analytics(self.registry, self.read, lambda x: self.handles.resolve("customer", x))
        self._register_base()
        if source_extension is not None:
            source_extension(self.registry, self)
        self.functions = self.registry.functions
        self.validated = {name: validate_call(config=ConfigDict(extra="forbid"))(fn) for name, fn in self.functions.items()}
        if repository_factory is None:
            from db_keepalive import maybe_start
            maybe_start()

    def _register_base(self):
        @self.registry.tool()
        def find_customer(name: SEARCH, limit: LIMIT = 20) -> list[dict]:
            """检索客户公司名称、国家及ID；同一任务固定数据快照，不返回个人联系方式。"""
            return self.search("find_customer", name, limit)

        @self.registry.tool()
        def find_product(name: SEARCH, limit: LIMIT = 20) -> list[dict]:
            """检索产品主档名称、SKU及ID；不推断未验证的合同产品主档关联。"""
            return self.search("find_product", name, limit)

        for name, description in {
            "get_customer_quotes": "客户历史报价及明细数量。",
            "get_customer_contracts": "客户历史合同及明细数量；合同不直接视为实际订单。",
            "get_customer_products": "未验证的产品主档关联保持阻塞；可使用已验证的合同明细快照工具。",
            "get_customer_overview": "客户报价、合同统计概览。",
            "get_customer_profile": "客户业务档案统计摘要，不返回联系人资料。",
        }.items():
            def make(tool, doc):
                def lookup(customer_id: ID_VALUE, limit: LIMIT = 20) -> list[dict]:
                    value = self.handles.resolve("customer", customer_id)
                    return self.read(tool, [value] * self.parameter_count(tool), limit)
                lookup.__name__ = tool
                lookup.__doc__ = doc
                return lookup
            self.registry.tool(name=name)(make(name, description))

    def search(self, tool, name, limit):
        name = name.strip()
        if not name:
            raise ValueError("Invalid search term")
        return self.read(tool, [name] * self.parameter_count(tool), limit)

    def parameter_count(self, tool):
        method = getattr(self.executor, "parameter_count", None)
        return method(tool) if method else self.executor.registry[tool].count("?")

    def read_evidence(self, key, fallback):
        method = getattr(self.executor, "read_evidence", None)
        if method:
            return method(key, fallback)
        return json.loads(self.executor.artifact(key, fallback).read_text(encoding="utf-8"))

    def mapping_evidence(self):
        return self.read_evidence("mapping_evidence_path", "private/analysis/v02-runtime-evidence.json")

    def read(self, tool, params, limit):
        normalize = self.normalize_row
        if normalize is None:
            from data_mapping import normalize_query_record as normalize
        rows = self.handles.redact(self.executor.read(tool, params, limit), expose_ids=True)
        return [normalize(row) for row in rows]

    def _pin(self, task_id):
        from business_rules import BUSINESS_RULE_VERSION
        mapping_version = self.mapping_version
        if mapping_version is None:
            from data_mapping import MAPPING_VERSION as mapping_version
        context = self.catalog.pin(task_id)
        if context["business_rule_version"] != BUSINESS_RULE_VERSION or context["mapping_version"] != mapping_version:
            raise ValueError("Pinned rules require their matching service version")
        self.context = context
        key = context["snapshot_id"]
        if key not in self.executors:
            if self.repository_factory is not None:
                self.executors[key] = self.repository_factory(context)
            else:
                from query_service import create_sql_repository
                self.executors[key] = create_sql_repository(context, self.executor_factory, self.artifacts, self.binding_loader)
        self.executor = self.executors[key]

    def execute(self, tool, arguments=None, task_id=None):
        request_id, query_id = uuid4().hex, uuid4().hex
        stamp = datetime.now(timezone.utc).isoformat()
        args = {} if arguments is None else arguments
        audit = []
        errors = []
        raw = None
        
        lock_wait_timeout = float(os.environ.get("CRM_LOCK_WAIT_SECONDS", "30.0"))
        acquired = self.lock.acquire(timeout=lock_wait_timeout)
        if not acquired:
            errors = [{"code": "BUSY_TIMEOUT", "message": "Service busy; lock wait timeout exceeded. Retry later."}]
            return self.receipt(tool, args, None, [], errors, request_id, query_id, stamp)
            
        try:
            self.context = None
            self.executor = None
            try:
                if not isinstance(tool, str) or tool not in self.validated:
                    raise LookupError("Unknown reviewed tool")
                if not isinstance(args, dict) or len(json.dumps(args, default=json_default)) > 8192:
                    raise ValueError("Invalid arguments")
                _task_id.validate_python(task_id)
                self._pin(self.default_task if task_id is None else task_id)
                if self.default_task is None and task_id is None:
                    self.default_task = self.context["task_id"]
                self.executor.audit = []
                from quarterly_analysis import evidence_scope
                evidence = self.read_evidence("evidence_path", "private/analysis/order-runtime-evidence.json")
                with evidence_scope(evidence):
                    raw = self.validated[tool](**args)
                audit = list(self.executor.audit)
            except Exception as exc:
                if self.executor is not None:
                    audit = list(self.executor.audit)
                if isinstance(exc, ValidationError):
                    code, message = "INVALID_ARGUMENTS", "Invalid tool arguments; check the published schema"
                elif isinstance(exc, PermissionError):
                    code, message = "READ_ONLY_GUARD", "Expected dedicated reader identity and local READ_ONLY copy"
                elif isinstance(exc, LookupError):
                    code, message = "UNKNOWN_TOOL", "Unknown reviewed tool"
                elif isinstance(exc, RelationshipUnavailable):
                    code, message = "RELATIONSHIP_UNVERIFIED", "Required relationship is not verified; use reviewed line snapshots"
                elif isinstance(exc, (ValueError, FileNotFoundError)):
                    code = getattr(exc, "code", "UNVERIFIED_OR_INVALID")
                    message = {
                        "PERIOD_NOT_APPROVED": "Requested period is outside the reviewed fixed-analytics scope; use full-history or dynamic analysis",
                        "ROW_CAP_REACHED": "The reviewed query hit its completeness guard; refine the scope or use paged history",
                        "ID_UNRESOLVED": "The supplied business identifier was not resolved in this session",
                    }.get(code, "Invalid request or unverified snapshot, relationship, artifact or period")
                else:
                    code, message = "QUERY_UNAVAILABLE", "Reviewed local query unavailable; inspect protected diagnostics"
                error = {"code": code, "message": message}
                details = getattr(exc, "details", None)
                if isinstance(details, dict):
                    error["details"] = details
                errors = [error]
                # Never include values, SQL, credentials or driver text in application logs.
                logging.getLogger("crm.service").warning(json.dumps({"event": "request_failed", "request_id": request_id, "tool": tool if isinstance(tool, str) and tool in self.functions else "unknown", "code": code}))
            return self.receipt(tool, args, raw, audit, errors, request_id, query_id, stamp)
        finally:
            self.lock.release()

    def receipt(self, tool, args, raw, audit, errors, request_id, query_id, stamp):
        ctx = self.context or {}
        sources = {}
        for item in audit:
            for table, fields in item.get("sources", {}).items():
                sources.setdefault(table, set()).update(fields)
        currencies, units = set(), set()
        def walk(value):
            if isinstance(value, dict):
                if isinstance(value.get("currency"), str): currencies.add(value["currency"])
                if isinstance(value.get("quantity_unit"), str): units.add(value["quantity_unit"] or "未填")
                if isinstance(value.get("quantities"), dict): units.update(value["quantities"])
                for k, v in value.items(): walk(v)
            elif isinstance(value, list):
                for v in value: walk(v)
        walk(raw)
        safe_filters = {}
        if isinstance(args, dict):
            for key, bounds in {"year": (2000, 2100), "quarter": (1, 4), "limit": (1, 50), "offset": (0, 2000)}.items():
                if key in args:
                    value = args[key]
                    safe_filters[key] = value if type(value) is int and bounds[0] <= value <= bounds[1] else "invalid"
            if "family" in args:
                value = args["family"]
                safe_filters["family"] = value if isinstance(value, str) and value in {"all", "customer", "quotation", "contract", "product", "procurement", "shipping"} else "invalid"
            safe_filters["protected_filters_present"] = bool(set(args)-set(safe_filters))
        period = None
        analytics = {"get_quarterly_top_customers", "get_customer_factory_distribution", "get_customer_category_orders", "get_category_factory_summary"}
        if isinstance(tool, str) and tool in analytics and isinstance(args, dict):
            from business_queries import quarter_window
            year, quarter = args.get("year", 2026), args.get("quarter", 3)
            if type(year) is int and 2000 <= year <= 2100 and type(quarter) is int and 1 <= quarter <= 4:
                period = list(quarter_window(year, quarter))
        elif isinstance(raw, dict) and "requested_period" in raw:
            requested = raw["requested_period"]
            period = [requested["start"], requested["end_exclusive"]]
        elif isinstance(args, dict) and type(args.get("year")) is int and 2000 <= args["year"] <= 2100:
            from business_queries import quarter_window, window
            if type(args.get("quarter")) is int and 1 <= args["quarter"] <= 4:
                period = list(quarter_window(args["year"], args["quarter"]))
            elif "quarter" not in args: period = list(window(args["year"]))
        warnings = ["Join match/unmatched counts are not measured per request; null is unknown, not zero."]
        if not ctx.get("data_cutoff"): warnings.append("Precise business data cutoff is not established; snapshot identity is authoritative.")
        if any(a.get("limit_reached") and a["tool"] not in {"get_database_status", "get_customer_business_profile"} for a in audit): warnings.append("A SQL row cap was reached; inspect tool pagination/completeness.")
        legacy = dict(raw) if isinstance(raw, dict) else {"result": raw} if isinstance(raw, list) else {}
        if isinstance(raw, dict) and isinstance(raw.get("zero_hit"), bool):
            zero_hit = raw["zero_hit"]
        elif isinstance(raw, list):
            zero_hit = len(raw) == 0
        elif raw is None and not errors:
            zero_hit = True
        else:
            zero_hit = False
        receipt = {
            **legacy, "data": raw, "zero_hit": zero_hit,
            "request_id": request_id, "query_id": query_id,
            "query_time": stamp, "status": "ERROR" if errors else legacy.get("status", "OK"),
            "query_status": "ERROR" if errors else "SUCCESS", "tool": tool if isinstance(tool, str) and tool in self.functions else "unknown",
            "task_id": ctx.get("task_id"), "snapshot_id": ctx.get("snapshot_id"),
            **({"source_snapshot_id": ctx["source_snapshot_id"]} if ctx.get("history") else {}),
            "database_version": ctx.get("database_version"), "data_cutoff": ctx.get("data_cutoff"),
            "business_rule_version": ctx.get("business_rule_version"), "mapping_version": ctx.get("mapping_version"),
            "date_range": {"start": period[0], "end_exclusive": period[1]} if period else None,
            "filters": safe_filters, "currency": sorted(currencies), "units": sorted(units),
            "source_tables": sorted(t for t in sources if t != "metadata"), "source_fields": {t: sorted(v) for t, v in sorted(sources.items())},
            "source_record_count": audit[0]["source_record_count"] if len(audit)==1 else None,
            "matched_count": None, "unmatched_count": None,
            "duplicate_count": audit[0]["duplicate_count"] if len(audit)==1 else None,
            "count_scope": "returned SQL groups or detail page; not full-table audit", "query_reads": audit,
            "validation_status": "FAIL" if errors else "PASS_GUARDED_QUERY",
            "warnings": warnings, "errors": errors,
            "evidence_refs": sorted({a["evidence_ref"] for a in audit} | ({ctx["evidence_path"]} if ctx.get("evidence_path") else set())),
        }
        return json.loads(json.dumps(receipt, ensure_ascii=False, default=json_default))


def local_cli():
    """JSON lines: {tool, arguments?, task_id?}; stdout contains results only."""
    service = DataService()
    for line in sys.stdin:
        try:
            if len(line) > 8192:
                raise ValueError("Request too large")
            request = json.loads(line)
            if not isinstance(request, dict) or set(request) - {"tool", "arguments", "task_id"}:
                raise ValueError("Invalid request")
            result = service.execute(request.get("tool"), request.get("arguments", {}), request.get("task_id"))
        except Exception:
            result = service.execute("invalid_request")
        print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    local_cli()
