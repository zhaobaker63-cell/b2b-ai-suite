"""SQL Server conversion input. Runs only under the existing CRM reader."""
import json
from datetime import date, datetime
from decimal import Decimal
import sys
from contextlib import closing, contextmanager

from .analytics import FACTORIES, HISTORY_FIELDS, ORDERS, SUMMARY
from .export_checkpoint import EMPTY_CHAIN, PAGE_SIZE, batch_digest, extend_chain
from .queries import SEARCH_COLLATION, document_plans


def encode(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError("Unsupported source type")


def emit(record):
    print(json.dumps(record, ensure_ascii=False, allow_nan=False, default=encode), flush=True)


def stage(name):
    print("export_stage=" + name, file=sys.stderr, flush=True)


@contextmanager
def export_connection(repo, database):
    """One local reader session for the complete offline export."""
    import pyodbc
    for attempt in range(2):
        try:
            db = repo.open_copy(database, login_timeout=15, offline_export=True)
            break
        except pyodbc.Error as error:
            if attempt or not error.args or error.args[0] not in {"HYT00", "HYT01", "08001"}:
                raise
    with closing(db):
        # Offline extraction includes full projections and reconciliation.
        # Online SQL queries retain their separate five-second limit.
        db.timeout = 30
        yield db


def run_read(read):
    """Retry a bounded offline SELECT only before transmitting its results."""
    import pyodbc

    try:
        return read()
    except pyodbc.Error as error:
        if not error.args or error.args[0] not in {"HYT00", "HYT01"}:
            raise
        return read()


def source_fingerprint(cursor, phase="snapshot"):
    # Use the same four fingerprint components as the SQL backend. Keep
    # system catalog reads separate so the failing component is observable.
    stage(phase + "_dbid")
    dbid = run_read(lambda: cursor.execute("SELECT DB_ID(),CONVERT(varchar(20),@@DBTS,2)").fetchone())
    stage(phase + "_guid")
    ids = run_read(lambda: cursor.execute("""SELECT CONVERT(varchar(36),database_guid),CONVERT(varchar(36),recovery_fork_guid)
        FROM sys.database_recovery_status WHERE database_id=?""", dbid[0]).fetchone())
    stage(phase + "_creation")
    created = run_read(lambda: cursor.execute("SELECT CONVERT(varchar(33),create_date,126) FROM sys.databases WHERE name=DB_NAME()").fetchval())
    if not ids or not all((*ids, dbid[1], created)):
        raise ValueError("Snapshot identity unavailable")
    return "/".join((*ids, dbid[1], created))


def export_main():
    from localdb import ROOT
    from query_policy import NEEDS, select_sql
    from snapshot_catalog import SnapshotCatalog, _identifier, _read

    request = json.loads(sys.stdin.readline(262_144))
    if set(request) != {"snapshot_id", "resume"}:
        raise ValueError("Invalid export request")
    source_id = _identifier(request["snapshot_id"])
    resumed = request["resume"]["tables"]
    customers = set(request["resume"]["customers"])
    catalog = SnapshotCatalog(ROOT / "private/snapshots")
    context = catalog.descriptor(_read(catalog.manifests / (source_id + ".json")))
    if source_id != catalog.active()["snapshot_id"]:
        raise ValueError("Only the active validated SQL copy can be exported")
    # Reuse the guarded SQL repository, without creating a new SQL task pin.
    from query_service import create_sql_repository

    repo = create_sql_repository(context)
    order = repo.read_evidence("evidence_path", "")
    document = repo.read_evidence("mapping_evidence_path", "")
    relationship = repo.read_evidence("relationship_evidence_path", "")
    plans = document_plans(repo.registry)
    database = context["database"]
    stage("connection")
    with export_connection(repo, database) as db:
        cur = db.cursor()
        stage("reader_guard")
        run_read(lambda: repo.check_copy(cur, database))
        stage("snapshot_identity")
        fingerprint = source_fingerprint(cur)
        if any(item["snapshot"] != fingerprint for item in (order, document, relationship)) or fingerprint != context["snapshot_fingerprint"]:
            raise ValueError("Source fingerprint or evidence changed")
        if any(order[k] != context[k] for k in ("business_rule_version", "mapping_version")):
            raise ValueError("Source classification or mapping version changed")
        status = select_sql(repo.registry, "get_database_status")
        stage("source_status")
        status_row = run_read(lambda: cur.execute(status).fetchone())
        server_status = dict(zip([col[0] for col in cur.description], status_row))
        sources = {}
        for tool in plans.keys() | {SUMMARY, FACTORIES, "get_customer_category_orders", "get_database_status"}:
            layer = repo.order if tool in repo.order.QUERIES else repo.extra if tool in repo.extra.QUERIES else None
            evidence = order if layer is repo.order else document if layer is repo.extra else relationship
            edges = layer.NEEDS[tool] if layer is not None else NEEDS.get(tool, ())
            if any(evidence["edges"][edge]["status"] != "已验证" for edge in edges):
                raise ValueError("Source relation has not been verified")
            from query_service import source_fields
            sources[tool] = evidence.get("sources", {}).get(tool) or source_fields(repo.registry[tool])
        emit({"meta": {"source": context, "status": server_status, "order": order,
                       "document": document, "sources": sources, "search_collation": SEARCH_COLLATION}})

        def transfer(table, query, params, fields=None, key=None):
            previous = resumed.get(table, {})
            if previous.get("done"):
                return
            phase = table if not table.startswith("_verify_factory_") else "verify_factory"
            stage(phase)
            count = previous.get("count", 0)
            batches = previous.get("batches", 0)
            last = previous.get("last_key")
            chain = previous.get("chain", EMPTY_CHAIN)
            schema = (previous["columns"], previous["source_types"]) if previous else None
            # The aggregate SELECTs fit in one page. Its checksum-verified
            # rows can be kept when a run ended just before its end marker.
            while True:
                if not key and batches:
                    break
                print(f"export_stage={phase}\nexport_batch={batches + 1}", file=sys.stderr, flush=True)
                if key:
                    where = " WHERE " + key + ">?" if last is not None else ""
                    sql = f"SELECT TOP ({PAGE_SIZE}) WITH TIES * FROM (" + query + ") source" + where + " ORDER BY " + key
                    args = (*params, last) if last is not None else params
                else:
                    sql, args = query, params
                rows = run_read(lambda: cur.execute(sql, *args).fetchall())
                columns = [col[0] for col in cur.description]
                types = [col[1].__name__ for col in cur.description]
                if schema is None:
                    if fields is not None and [column for column in columns if not column.startswith("_")] != fields:
                        raise ValueError("Reviewed source projection fields changed")
                    emit({"table": table, "columns": columns, "source_types": types})
                    schema = (columns, types)
                elif (columns, types) != schema:
                    raise ValueError("Source projection schema changed between batches")
                if len(rows) > PAGE_SIZE:
                    raise ValueError("Source pagination returned duplicate keys at the batch boundary")
                if key and rows:
                    key_index = columns.index(key)
                    for row in rows:
                        value = row[key_index]
                        if type(value) is not int or (last is not None and value <= last):
                            raise ValueError("Source pagination key is not strictly increasing")
                        last = value
                if rows:
                    values = [[encode(value) if isinstance(value, (Decimal, date)) else value
                               for value in row] for row in rows]
                    digest = batch_digest(values)
                    chain = extend_chain(chain, digest)
                    emit({"rows": values, "sha256": digest})
                    count += len(rows)
                    batches += 1
                    if table == ORDERS:
                        customer_index = columns.index("customer_id")
                        customers.update(row[customer_index] for row in rows)
                if not key or len(rows) < PAGE_SIZE:
                    break
            emit({"end_table": table, "count": count, "batches": batches, "chain": chain})

        for tool, plan in plans.items():
            if plan.source is not None:
                transfer(tool, select_sql({tool: plan.source}, tool), plan.params,
                         repo.extra.OUTPUT_FIELDS.get(tool), key=plan.unique_indexes[0][0])
        period = order["approved_period"]
        base = select_sql({SUMMARY: repo.order.BASE}, SUMMARY)
        transfer(ORDERS, "SELECT " + HISTORY_FIELDS + ",country,business_type,customer_created_at FROM (" + base + ") source",
                 period, key="purchase_line_id")
        transfer("_verify_top", select_sql(repo.registry, SUMMARY), period)
        # Execute each factory aggregate through the original SQL path for comparison.
        for customer in sorted(customers):
            transfer("_verify_factory_" + str(customer), select_sql(repo.registry, FACTORIES), [*period, customer])
        stage("final_source_identity")
        if source_fingerprint(cur, "final_snapshot") != fingerprint or catalog.active()["snapshot_id"] != source_id:
            raise ValueError("Source changed while exporting")
        emit({"complete": True})
