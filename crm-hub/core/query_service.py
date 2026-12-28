"""Shared local read executor and session handles; no SQL or credentials in the API."""
import hashlib
import json
import logging
import re
from pathlib import Path
from contextlib import closing

from data_repository import RelationshipUnavailable, SessionHandles

def __getattr__(name):
    if name == "pyodbc":
        import pyodbc
        return pyodbc
    raise AttributeError(name)


class RealExecutor:
    """One bounded, independently guarded connection per reviewed query."""
    def __init__(self, registry, needs, snapshot, validate_sql, context=None, *, artifacts=None,
                 binding_loader=None, connection=None, guard=None):
        self.registry, self.needs = registry, needs
        self.snapshot, self.validate_sql = snapshot, validate_sql
        self.context = context
        self.artifacts, self.connection, self.guard = artifacts, connection, guard
        self.audit = []
        self.extra = None
        self.order = None
        extra_path = self.artifact("document_bindings_path", "private/v02_queries.py")
        order_path = self.artifact("bindings_path", "private/order_queries.py")
        loader = binding_loader or legacy_binding
        if extra_path.exists():
            self.extra = loader(extra_path)
            self.registry = {**registry, **self.extra.QUERIES}
        if order_path.exists():
            self.order = loader(order_path)
            self.registry={**self.registry,**self.order.QUERIES}

    def artifact(self, key, fallback):
        if self.artifacts is not None:
            return self.artifacts(self.context, key)
        from localdb import ROOT
        path = (ROOT / (self.context.get(key, fallback) if self.context else fallback)).resolve()
        if not path.is_relative_to((ROOT / "private").resolve()):
            raise PermissionError("Bindings must stay in protected local storage")
        if self.context:
            hashes = self.context.get("artifact_hashes", {})
            relative = path.relative_to(ROOT).as_posix()
            if relative not in hashes or hashlib.sha256(path.read_bytes()).hexdigest() != hashes[relative]:
                raise ValueError("Pinned artifact missing or changed")
        return path

    def parameter_count(self, tool):
        return self.registry[tool].count("?")

    def read_evidence(self, key, fallback):
        return json.loads(self.artifact(key, fallback).read_text(encoding="utf-8"))

    def open_copy(self, target, *, login_timeout=5, offline_export=False):
        if self.connection is not None:
            return self.connection(target)
        import pyodbc
        from localdb import CONNECTION, LEGACY_TARGET
        target = target or LEGACY_TARGET
        if target != LEGACY_TARGET and not re.fullmatch(r"CRM_AI_Copy_[0-9a-f]{32}", target):
            raise PermissionError("Only local approved copies are accessible")
        connection = CONNECTION + "DATABASE=" + target
        if offline_export:
            connection += ";APP=CRM AI Bridge SQLite Export"
        return pyodbc.connect(connection, autocommit=True, timeout=login_timeout)

    def check_copy(self, cur, target):
        if self.guard is not None:
            self.guard(cur, target)
            return
        from localdb import check_legacy_reader
        check_legacy_reader(cur, target)

    def read(self, tool, params, limit):
        import pyodbc
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be 1..50")
        sql = self.validate_sql(self.registry, tool)
        if sql.count("?") != len(params):
            raise ValueError("Wrong parameter count")
        try:
            target = self.context["database"] if self.context else None
            with closing(self.open_copy(target)) as db:
                db.timeout = 5
                cur = db.cursor()
                self.check_copy(cur, target)
                order = self.order and tool in self.order.QUERIES
                extra = self.extra and tool in self.extra.QUERIES
                bindings=self.order if order else self.extra
                key, fallback = ("evidence_path", "private/analysis/order-runtime-evidence.json") if order else ("mapping_evidence_path", "private/analysis/v02-runtime-evidence.json") if extra else ("relationship_evidence_path", "private/analysis/relationships-live.json")
                evidence = json.loads(self.artifact(key, fallback).read_text(encoding="utf-8"))
                requirements = bindings.NEEDS[tool] if order or extra else self.needs.get(tool, ())
                actual_snapshot = self.snapshot(cur)
                if actual_snapshot != evidence["snapshot"]:
                    raise ValueError("Unavailable: relationship or snapshot not verified")
                if self.context and actual_snapshot != self.context["snapshot_fingerprint"]:
                    raise ValueError("Pinned database fingerprint changed")
                if self.context and order and any(evidence.get(k) != self.context[k] for k in ("business_rule_version", "mapping_version")):
                    raise ValueError("Pinned rule or mapping version differs")
                if any(evidence["edges"][key]["status"] != "已验证" for key in requirements):
                    raise RelationshipUnavailable("Unavailable: relationship not verified")
                cur.execute(sql, *params)
                fields = [d[0] for d in cur.description]
                if (order or extra) and fields != bindings.OUTPUT_FIELDS[tool]:
                    raise ValueError("Reviewed output fields changed")
                rows = [dict(zip(fields, row)) for row in cur.fetchmany(limit)]
                sources = evidence.get("sources", {}).get(tool, {})
                if not sources:
                    sources = source_fields(sql)
                counts = sum(int(r["line_count"]) for r in rows) if rows and all("line_count" in r for r in rows) else None
                ids = [r["purchase_line_id"] for r in rows if "purchase_line_id" in r]
                self.audit.append({"tool": tool, "sources": sources, "returned_sql_rows": len(rows),
                    "source_record_count": counts, "source_count_scope": "returned groups" if counts is not None else "not measured",
                    "duplicate_count": len(ids)-len(set(ids)) if ids else None,
                    "limit_reached": len(rows) == limit, "evidence_ref": self.context.get(key, fallback) if self.context else fallback})
                return rows
        except (PermissionError, ValueError):
            raise
        except (pyodbc.Error, OSError, KeyError) as exc:
            state = str(exc.args[0]) if isinstance(exc, pyodbc.Error) and exc.args else "LOCAL"
            state = state if re.fullmatch(r"[A-Z0-9]{5}", state) else "LOCAL"
            # No parameters, SQL, driver messages, values or credentials in logs.
            logging.getLogger("crm.query").error(json.dumps({"event": "query_failed", "tool": tool, "state": state}))
            raise RuntimeError("Local query unavailable: verify login, snapshot, audit files and 5-second timeout") from None


SqlServerRepository = RealExecutor


def load_base_bindings(context, artifacts=None, binding_loader=None):
    if artifacts is not None:
        return binding_loader(artifacts(context, "base_bindings_path"))
    from localdb import ROOT
    path = (ROOT / context["base_bindings_path"]).resolve()
    if not path.is_relative_to((ROOT / "private").resolve()):
        raise ValueError("Pinned base bindings must stay in private storage")
    relative = path.relative_to(ROOT).as_posix()
    if hashlib.sha256(path.read_bytes()).hexdigest() != context["artifact_hashes"].get(relative):
        raise ValueError("Pinned base bindings changed")
    return legacy_binding(path)

def create_sql_repository(context, executor_factory=None, artifacts=None, binding_loader=None):
    from query_policy import NEEDS, select_sql, snapshot

    bindings = load_base_bindings(context, artifacts, binding_loader)
    executor_factory = executor_factory or SqlServerRepository
    return executor_factory(bindings.QUERIES, NEEDS, snapshot, select_sql, context=context)


def legacy_binding(path):
    from importlib.util import spec_from_file_location, module_from_spec
    spec = spec_from_file_location("crm_local_binding", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def source_fields(sql):
    """Provenance from fixed, reviewed qualified identifiers; never execute supplied SQL."""
    aliases = {}
    for schema, table, alias in re.findall(r"\b(?:FROM|JOIN)\s+(\w+)\.(\w+)(?:\s+(\w+))?", sql, re.I):
        aliases[alias] = schema + "." + table
    result = {table: [] for table in aliases.values()}
    for alias, field in re.findall(r"\b(\w+)\.(\w+)\b", sql):
        if alias in aliases:
            result[aliases[alias]].append(field)
    return {table: sorted(set(fields)) for table, fields in result.items()}
