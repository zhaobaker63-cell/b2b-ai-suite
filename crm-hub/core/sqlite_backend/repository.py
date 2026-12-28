"""Local immutable SQLite storage and the reviewed query repository."""
from contextlib import contextmanager
from hashlib import file_digest
import json
from pathlib import Path
import sqlite3
from time import monotonic

from data_repository import RelationshipUnavailable
from snapshot_catalog import SnapshotCatalog, _identifier, _read

from .analytics import DecimalSum, QUERIES
from .history import QUERY as HISTORY_QUERY, SOURCES as HISTORY_SOURCES, TOOL as HISTORY_TOOL, revision_id
from .queries import document_plans, register_functions


ROOT = next(p for p in Path(__file__).resolve().parents if (p / "AGENTS.md").is_file())
DEFAULT_STATE = ROOT / "private/sqlite-v1"
FORMAT = 1
SQLITE_APPLICATION_ID = 0x43524D42


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def state_root(path):
    path = Path(path).resolve()
    private = (ROOT / "private").resolve()
    if path.parent != private or not path.name.startswith("sqlite-") or not path.is_relative_to(private):
        raise ValueError("Use a dedicated private/sqlite-* state directory")
    return path


class SQLiteCatalog(SnapshotCatalog):
    def __init__(self, path):
        root = state_root(path)
        if (root / "active.json").exists():
            if _read(root / "format.json") != {"backend": "sqlite", "format": FORMAT}:
                raise ValueError("This directory is not a SQLite catalog")
        super().__init__(root, allow_database=lambda name: isinstance(name, str) and bool(name))

    def descriptor(self, value):
        result = super().descriptor(value)
        if result.get("backend") != "sqlite" or result.get("sqlite_format") != FORMAT:
            raise ValueError("Unsupported SQLite snapshot format")
        source_id = _identifier(result.get("source_snapshot_id"))
        expected_id = revision_id(source_id) if result.get("history") else source_id
        if expected_id != result["snapshot_id"]:
            raise ValueError("SQLite source snapshot ID mismatch")
        return result


def database_path(state, descriptor):
    base = state / "databases"
    if base.resolve().parent != state.resolve():
        raise ValueError("SQLite database directory escaped its catalog")
    name = descriptor["sqlite_file"]
    if Path(name).name != name or not name.endswith(".sqlite3"):
        raise ValueError("Invalid SQLite artifact name")
    path = (base / name).resolve()
    if path.parent != base.resolve() or not path.is_file():
        raise FileNotFoundError("SQLite artifact unavailable")
    return path


@contextmanager
def readonly(path, *, immutable=True):
    uri = path.as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        yield connection
    finally:
        connection.close()


def add_functions(connection, metadata=None):
    register_functions(connection, metadata)
    connection.create_aggregate("decimal_sum", 1, DecimalSum)


class SQLiteRepository:
    def __init__(self, state, descriptor):
        self.path = database_path(Path(state), descriptor)
        self.stamp = self.identity()
        if digest(self.path) != descriptor["sqlite_sha256"] or self.identity() != self.stamp:
            raise ValueError("SQLite artifact hash changed")
        with readonly(self.path) as db:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if app_id != SQLITE_APPLICATION_ID or version != FORMAT:
                raise ValueError("SQLite file format mismatch")
            self.metadata = json.loads(db.execute("SELECT value FROM snapshot_metadata WHERE key='source'").fetchone()[0])
            history = db.execute("SELECT value FROM snapshot_metadata WHERE key='history'").fetchone()
        if (json.loads(history[0]) if history else None) != descriptor.get("history"):
            raise ValueError("SQLite history metadata mismatch")
        source = self.metadata["source"]
        if source["snapshot_id"] != descriptor["source_snapshot_id"]:
            raise ValueError("SQLite source snapshot mismatch")
        for field in ("snapshot_fingerprint", "business_rule_version", "mapping_version"):
            if source[field] != descriptor[field]:
                raise ValueError("SQLite source identity mismatch")
        self.audit = []
        self.descriptor = descriptor
        self.queries = {name: plan.query for name, plan in document_plans().items()} | QUERIES
        if history:
            self.queries[HISTORY_TOOL] = HISTORY_QUERY

    def identity(self):
        info = self.path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def read_evidence(self, key, fallback):
        return self.metadata[{"evidence_path": "order", "mapping_evidence_path": "document"}[key]]

    def parameter_count(self, tool):
        if tool == "get_customer_products":
            return 1
        return self.queries[tool].count("?")

    def read(self, tool, params, limit):
        if tool == "get_customer_products":
            raise RelationshipUnavailable("Historical product master relationship is unverified")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be 1..50")
        if self.identity() != self.stamp:
            raise ValueError("Pinned SQLite artifact changed")
        deadline = monotonic() + 5
        if tool == "get_database_status":
            rows = [dict(self.metadata["status"], reader_name="sqlite_readonly",
                         engine_version=sqlite3.sqlite_version, access_mode="READ_ONLY", is_sysadmin=False)]
        else:
            query = self.queries[tool]
            if query.count("?") != len(params):
                raise ValueError("Wrong parameter count")
            with readonly(self.path) as db:
                add_functions(db, self.metadata)
                db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
                rows = [{key: row[key] for key in row.keys() if not key.startswith("_")}
                        for row in db.execute(query, params).fetchmany(limit)]
        if self.identity() != self.stamp or monotonic() > deadline:
            raise RuntimeError("Pinned SQLite read did not complete safely")
        counts = sum(int(r["line_count"]) for r in rows) if rows and all("line_count" in r for r in rows) else None
        ids = [r["purchase_line_id"] for r in rows if "purchase_line_id" in r]
        audit_sources = HISTORY_SOURCES if tool == HISTORY_TOOL else self.metadata["sources"][tool]
        self.audit.append({"tool": tool, "sources": audit_sources,
            "returned_sql_rows": len(rows), "source_record_count": counts,
            "source_count_scope": "returned groups" if counts is not None else "not measured",
            "duplicate_count": len(ids) - len(set(ids)) if ids else None,
            "limit_reached": rows[0]["remaining_rows"] > len(rows) if tool == HISTORY_TOOL else len(rows) == limit,
            "evidence_ref": self.descriptor["history_evidence_path"] if tool == HISTORY_TOOL else self.descriptor["evidence_path"]})
        return rows
