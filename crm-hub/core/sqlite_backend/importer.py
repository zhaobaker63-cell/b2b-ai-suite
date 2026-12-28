"""Convert an audited, locally restored SQL Server snapshot without changing it."""
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
import re
import sqlite3
import subprocess
from tempfile import TemporaryFile
from threading import Timer
from uuid import uuid4

from snapshot_catalog import SnapshotCatalog, _file_lock, _write

from .analytics import FACTORIES, ORDERS, QUERIES, SUMMARY
from .export_checkpoint import ExportCheckpoint, MAX_EVENT_BYTES, canonical, hash_row
from .history import TABLE as HISTORY_TABLE, install as install_history, load_archive, revision_id
from .history_source import archive_path
from .queries import document_plans
from .repository import (FORMAT, ROOT, SQLITE_APPLICATION_ID, SQLiteCatalog,
                         add_functions, database_path, digest, readonly)


def quoted(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError("Unexpected projected identifier")
    return '"' + name + '"'


def compare_aggregate(db, table, tool, params):
    def key(row):
        row = dict(row)
        for name in ("quantity", "sales_amount", "purchase_amount_rmb"):
            if name in row and row[name] is not None:
                row[name] = Decimal(str(row[name]))
        for name in ("purchase_ids", "contract_ids"):
            row[name] = sorted(row[name].split(","))
        return row

    def group_order(row):
        return row.get("currency", ""), row["customer_id"], row.get("factory_id", 0), row["quantity_unit"]

    expected = [key(row) for row in db.execute("SELECT * FROM " + quoted(table))]
    actual = [key(row) for row in db.execute(QUERIES[tool], params)]
    if len(actual) >= 50 or sorted(expected, key=group_order) != sorted(actual, key=group_order):
        raise ValueError("SQLite quarterly aggregation differs from original SQL")


def validate_value(value, kind):
    if value is None:
        return
    if kind == "Decimal":
        try:
            valid = isinstance(value, str) and Decimal(value).is_finite()
        except InvalidOperation:
            valid = False
        if not valid:
            raise ValueError("Decimal must be stored as finite exact text")
    elif kind in {"date", "datetime"}:
        parser = date if kind == "date" else datetime
        if not isinstance(value, str) or parser.fromisoformat(value).isoformat() != value:
            raise ValueError("Projection date is not canonical ISO")


def verify_relationships(db):
    checks = (
        ("get_quote_details", "get_customer_quotes", (("quote_key", "quote_key"),)),
        ("get_contract_details", "get_customer_contracts", (("contract_key", "contract_key"),)),
        ("get_purchase_order_details", "get_purchase_orders", (("purchase_key", "purchase_key"),)),
        (ORDERS, "find_customer", (("customer_id", "customer_key"),)),
        (ORDERS, "find_customer", (("factory_id", "customer_key"),)),
        (ORDERS, "get_contract_details", (("contract_id", "contract_key"), ("contract_line_id", "contract_line_key"))),
        (ORDERS, "get_purchase_order_details", (("purchase_id", "purchase_key"), ("purchase_line_id", "purchase_line_key"))),
    )
    for child, parent, keys in checks:
        predicate = " AND ".join(f"p.{quoted(right)}=c.{quoted(left)}" for left, right in keys)
        missing = db.execute(f"SELECT 1 FROM {quoted(child)} c WHERE NOT EXISTS "
                             f"(SELECT 1 FROM {quoted(parent)} p WHERE {predicate}) LIMIT 1").fetchone()
        if missing:
            raise ValueError(f"Missing audited projection relationship: {child} -> {parent}")


def load_stream(db, stream, source):
    plans = {key: value for key, value in document_plans().items()
             if key not in {"get_customer_overview", "get_customer_profile"}}
    expected = set(plans) | {ORDERS}
    counts, mappings, verified, projection_hashes = {}, {}, set(), {}
    current = metadata = None
    complete = False
    for line in stream:
        if len(line) > 32_000_000 or complete:
            raise ValueError("Invalid source stream")
        event = json.loads(line)
        if "meta" in event and metadata is None:
            metadata = event["meta"]
            if metadata["source"] != source:
                raise ValueError("Source descriptor changed during conversion")
            add_functions(db, metadata)
        elif "table" in event and current is None and metadata is not None:
            name = event["table"]
            if name in counts or name in verified:
                raise ValueError("Repeated source projection")
            if name not in expected and name != "_verify_top" and not re.fullmatch(r"_verify_factory_[1-9][0-9]*", name):
                raise ValueError("Unapproved source projection")
            columns = event["columns"]
            types = event["source_types"]
            if len(set(columns)) != len(columns) or len(types) != len(columns):
                raise ValueError("Invalid source columns")
            definitions = ",".join(quoted(col) + " ANY" for col in columns)
            db.execute(f"CREATE TABLE {quoted(name)} ({definitions}) STRICT")
            placeholders = ",".join("?" for _ in columns)
            insert = f"INSERT INTO {quoted(name)} VALUES ({placeholders})"
            current = name, columns, types, insert, sha256()
        elif "rows" in event and current:
            rows = event["rows"]
            for row in rows:
                for value, kind in zip(row, current[2], strict=True):
                    validate_value(value, kind)
                hash_row(current[4], row)
            db.executemany(current[3], rows)
        elif "end_table" in event and current and current[0] == event["end_table"]:
            name, columns, types, _, transferred = current
            stored = sha256()
            count = 0
            for row in db.execute(f"SELECT * FROM {quoted(name)} ORDER BY rowid"):
                count += 1
                hash_row(stored, row)
            if (count != event["count"] or stored.digest() != transferred.digest()
                    or transferred.hexdigest() != event.get("sha256")):
                raise ValueError("Projection round-trip validation failed")
            if name in expected:
                plan = plans.get(name)
                indexes = (("customer_id", "purchase_id", "purchase_line_id"), ("purchase_date",)) if name == ORDERS else plan.indexes
                unique = (("purchase_line_id",),) if name == ORDERS else getattr(plan, "unique_indexes", ())
                for is_unique, keys in ((False, indexes), (True, unique)):
                    for cols in keys:
                        index = quoted("idx_" + name + "_" + "_".join(cols))
                        db.execute(f"CREATE {'UNIQUE ' if is_unique else ''}INDEX {index} ON {quoted(name)} ({','.join(map(quoted, cols))})")
                counts[name] = count
                mappings[name] = dict(zip(columns, types))
                projection_hashes[name] = stored.hexdigest()
            else:
                period = metadata["order"]["approved_period"]
                tool, args = (SUMMARY, period) if name == "_verify_top" else (FACTORIES, [*period, int(name.rsplit("_", 1)[1])])
                compare_aggregate(db, name, tool, args)
                db.execute("DROP TABLE " + quoted(name))
                verified.add(name)
            current = None
        elif event == {"complete": True} and current is None:
            complete = True
        else:
            raise ValueError("Unexpected source stream record")
    if not complete or set(counts) != expected or "_verify_top" not in verified:
        raise ValueError("Incomplete audited SQL export")
    customers = {row[0] for row in db.execute(f"SELECT DISTINCT customer_id FROM {ORDERS}")}
    if verified != {"_verify_top"} | {f"_verify_factory_{cid}" for cid in customers}:
        raise ValueError("Incomplete factory reconciliation")
    included = metadata["order"]["classification_scope"]["included_lines"]
    if counts[ORDERS] != included:
        raise ValueError("Frozen classification line count differs")
    verify_relationships(db)
    for query in [plan.query for plan in document_plans().values()] + list(QUERIES.values()):
        db.execute("EXPLAIN " + query, [None] * query.count("?")).fetchall()
    db.execute("CREATE TABLE snapshot_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT")
    db.execute("INSERT INTO snapshot_metadata VALUES (?, ?)", ("source", canonical(metadata)))
    db.execute("INSERT INTO snapshot_metadata VALUES (?, ?)", ("projection_sha256", canonical(projection_hashes)))
    return counts, mappings, len(customers)


def integrity_check(path):
    with readonly(path) as db:
        if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
            raise ValueError("SQLite integrity check failed")
    return "PASS"


class SQLExportError(RuntimeError):
    def __init__(self, phase, code, batch=None):
        self.phase, self.code, self.batch = phase, code, batch
        suffix = f", batch {batch}" if batch is not None else ""
        super().__init__(f"Dedicated SQL export failed: {code} at {phase}{suffix}")


def export_failure(exit_code, diagnostics):
    end = diagnostics.seek(0, os.SEEK_END)
    diagnostics.seek(max(0, end - 32768))
    message = diagnostics.read(32768).decode("utf-8", errors="replace")
    stages = list(re.finditer(r"(?m)^export_stage=([A-Za-z0-9_]+)", message))
    phase = stages[-1].group(1) if stages else "launcher"
    detail = message[stages[-1].end():] if stages else message
    batches = re.findall(r"(?m)^export_batch=([1-9][0-9]*)", detail)
    sqlstate = re.search(r"\b(?:HYT00|HYT01|08001|08S01|28000|42000|42S02)\b", message)
    category = re.search(r"(?m)^([A-Za-z_.]+Error):", message)
    code = ("DEADLINE" if exit_code == 124 else sqlstate.group() if sqlstate else
            category.group(1) if category else f"EXIT_{exit_code}")
    return SQLExportError(phase, code, int(batches[-1]) if batches else None)


def collect_export(checkpoint, source_id, state_root):
    command = [str(os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")),
               "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned", "-File",
               str(ROOT / "scripts/start-reader.ps1"), "-Action", "SQLiteExport"]
    with TemporaryFile(dir=state_root) as diagnostics, subprocess.Popen(
            command, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=diagnostics, text=True, encoding="utf-8") as process:
        # The launcher stops its own reader first, then the outer limit applies
        # to the relay. Neither timeout is part of the daily query path.
        timer = Timer(930, process.kill)
        timer.start()
        try:
            request = {"snapshot_id": source_id, "resume": checkpoint.resume()}
            process.stdin.write(canonical(request) + "\n")
            process.stdin.close()
            terminal = False
            first = True
            with checkpoint.path.open("ab") as journal:
                while line := process.stdout.readline(MAX_EVENT_BYTES + 1):
                    if terminal or len(line) > MAX_EVENT_BYTES or not line.endswith("\n"):
                        raise ValueError("Invalid source stream")
                    event = json.loads(line)
                    if first:
                        first = False
                        if set(event) != {"meta"}:
                            raise ValueError("Source stream is missing its identity")
                        if checkpoint.metadata is not None:
                            if event["meta"] != checkpoint.metadata:
                                raise ValueError("Resumed SQL source metadata differs from checkpoint")
                            continue
                    if event == {"complete": True}:
                        terminal = True
                    else:
                        checkpoint.append(journal, event)
                exit_code = process.wait()
                if exit_code != 0:
                    raise export_failure(exit_code, diagnostics)
                if not terminal:
                    raise ValueError("Incomplete audited SQL export")
                checkpoint.append(journal, {"complete": True})
        finally:
            if process.poll() is None:
                process.kill()
            timer.cancel()


def import_snapshot(state_dir, source_catalog=None, *, expected_snapshot=None, require_history=False):
    source_catalog = source_catalog or SnapshotCatalog(ROOT / "private/snapshots")
    if source_catalog.root != (ROOT / "private/snapshots").resolve():
        raise ValueError("The active audited project SQL catalog is the supported conversion source")
    state = SQLiteCatalog(state_dir)
    with _file_lock(state.root / "conversion.lock"):
        marker = state.root / "format.json"
        if not marker.exists():
            if any((state.root / name).exists() for name in ("active.json", "databases")) or any(state.manifests.iterdir()):
                raise ValueError("Unexpected files in uninitialized SQLite catalog")
            _write(marker, {"backend": "sqlite", "format": FORMAT}, exclusive=True)
        source = source_catalog.active()
        source_id = source["snapshot_id"]
        if expected_snapshot is not None and source_id != expected_snapshot:
            raise ValueError("Active source changed before conversion")
        previous = state.active() if (state.root / "active.json").exists() else None
        history_path = archive_path(state.root, source_id)
        has_history = history_path.is_file()
        if (require_history or (previous and previous.get("history"))) and not has_history:
            raise ValueError("The source backup requires a complete local history export before publication")
        target_id = revision_id(source_id) if has_history else source_id
        if previous and previous["snapshot_id"] == target_id:
            validate_snapshot(state, previous)
            return dict(previous, publication_status="ALREADY_ACTIVE")
        published = state.published_snapshots()
        if any(item["snapshot_id"] == target_id for item in published):
            raise ValueError("A previously published source requires explicit SQLite rollback")
        is_history_revision = bool(has_history and previous and previous["snapshot_id"] == source_id
                                   and previous["snapshot_fingerprint"] == source["snapshot_fingerprint"])
        dated = [datetime.fromisoformat(item["backup_finished_at"]) for item in published if item.get("backup_finished_at")]
        if dated:
            source_date = source.get("backup_finished_at")
            latest = max(dated)
            if not source_date or datetime.fromisoformat(source_date) < latest or (
                datetime.fromisoformat(source_date) == latest and not is_history_revision
            ):
                raise ValueError("SQLite publication refused a non-newer backup")

        directory = state.root / "databases"
        directory.mkdir(exist_ok=True)
        if directory.resolve().parent != state.root:
            raise ValueError("SQLite artifact directory escaped catalog")
        exports = state.root / "exports"
        exports.mkdir(exist_ok=True)
        if exports.resolve().parent != state.root:
            raise ValueError("Export checkpoint directory escaped catalog")
        journal_path = exports / (source_id + ".jsonl")
        report_path = exports / (source_id + ".progress.json")
        if journal_path.is_symlink() or report_path.is_symlink():
            raise ValueError("Export checkpoint files cannot be links")
        started = datetime.now(timezone.utc)
        checkpoint = ExportCheckpoint(journal_path, source, validate_value)
        phase = "sql_export"
        result = {"status": "FAILED", "source_snapshot_id": source_id, "started_at": started.isoformat(),
                  "checkpoint": journal_path.name}
        try:
            if not checkpoint.complete:
                collect_export(checkpoint, source_id, state.root)
            phase = "sqlite_validation"
            path = directory / (target_id + "-" + uuid4().hex + ".sqlite3")
            db = sqlite3.connect(path)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA application_id=" + str(SQLITE_APPLICATION_ID))
                db.execute("PRAGMA user_version=" + str(FORMAT))
                db.execute("BEGIN")
                counts, mappings, reconciled_customers = load_stream(db, checkpoint.replay(), source)
                history = None
                if has_history:
                    phase = "history_validation"
                    archive, archive_digest = load_archive(history_path)
                    history = install_history(db, archive, source, archive_digest)
                db.commit()
            finally:
                db.close()
            phase = "sqlite_publication"
            if source_catalog.active() != source:
                raise ValueError("SQL source changed before SQLite publication")
            finished = datetime.now(timezone.utc)
            descriptor = dict(source, snapshot_id=target_id, backend="sqlite", sqlite_format=FORMAT, source_snapshot_id=source_id,
                              sqlite_file=path.name, sqlite_sha256=digest(path), sqlite_bytes=path.stat().st_size,
                              generated_at=finished.isoformat(), conversion_seconds=(finished - started).total_seconds(),
                              integrity_check=integrity_check(path), validation_status="PASS",
                              row_counts=counts, field_types=mappings, reconciled_factory_customers=reconciled_customers,
                              previous_snapshot=previous["snapshot_id"] if previous else None)
            if history:
                descriptor.update(history=history, history_evidence_path=history_path.relative_to(ROOT).as_posix())
                validate_snapshot(state, descriptor)
            path.chmod(0o444)
            state.publish(descriptor, expected_active=previous["snapshot_id"] if previous else None)
            result["status"] = "PUBLISHED"
        except Exception as error:
            result["error"] = {"phase": getattr(error, "phase", phase),
                               "code": getattr(error, "code", type(error).__name__),
                               "batch": getattr(error, "batch", None)}
            raise
        finally:
            # The report reflects the journal on disk, including a failure
            # while recording a batch. Avoid leaking any source row values.
            try:
                durable = ExportCheckpoint(journal_path, source, validate_value)
                result["progress"] = durable.progress()
            except (ValueError, OSError):
                result["progress"] = {"unreadable": True}
            result["finished_at"] = datetime.now(timezone.utc).isoformat()
            _write(report_path, result)
        return dict(descriptor, publication_status="PUBLISHED")


def validate_snapshot(catalog, descriptor):
    path = database_path(catalog.root, descriptor)
    if digest(path) != descriptor["sqlite_sha256"]:
        raise ValueError("SQLite SHA-256 mismatch")
    with readonly(path) as db:
        verify_relationships(db)
        if history := descriptor.get("history"):
            metadata = db.execute("SELECT value FROM snapshot_metadata WHERE key='history'").fetchone()
            counts = dict(db.execute(f"SELECT kind,COUNT(*) FROM {HISTORY_TABLE} GROUP BY kind").fetchall())
            if not metadata or json.loads(metadata[0]) != history or counts != {k: v for k, v in history["counts"].items() if v}:
                raise ValueError("SQLite full history validation differs from the snapshot manifest")
            evidence = archive_path(catalog.root, descriptor["source_snapshot_id"])
            if descriptor["history_evidence_path"] != evidence.relative_to(ROOT).as_posix() or digest(evidence) != history["archive_sha256"]:
                raise ValueError("SQLite history source evidence does not match the snapshot manifest")
    return integrity_check(path)


def rollback(state_dir, snapshot_id=None):
    catalog = SQLiteCatalog(state_dir)
    with _file_lock(catalog.root / "conversion.lock"):
        current = catalog.active()
        target_id = snapshot_id or current.get("previous_snapshot")
        target = next((row for row in catalog.published_snapshots() if row["snapshot_id"] == target_id), None)
        if target is None or target_id == current["snapshot_id"]:
            raise ValueError("No different validated SQLite snapshot to roll back to")
        validate_snapshot(catalog, target)
        return catalog.publish(target, expected_active=current["snapshot_id"])
