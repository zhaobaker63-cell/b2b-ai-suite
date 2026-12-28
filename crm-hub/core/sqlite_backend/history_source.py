"""Read the additional business keys from an audited local SQL backup copy."""

from contextlib import closing, nullcontext
from datetime import datetime, timezone
import json
from pathlib import Path

from snapshot_catalog import SnapshotCatalog, _file_lock, _write

from .history import HISTORY_VERSION, load_archive
from .repository import ROOT, state_root
from .source import encode, run_read, source_fingerprint, stage

SALES = """SELECT d.ContractProductID contract_line_id,d.ContractID contract_id,
 d.ProductID product_id,d.SpecID specification_id,d.GoodsCode document_sku,d.Status line_status,
 e.ContractProductID extension_line_id,e.ContractID extension_contract_id,e.StdNum standard_quantity,e.StdUnit standard_unit,
 e.QuotedID origin_quote_id,e.QuotedProductID origin_quote_line_id
 FROM csidbo.Contract_Product_Info d
 LEFT JOIN csidbo.Contract_Product_InfoEx e ON e.ContractProductID=d.ContractProductID
 ORDER BY d.ContractProductID OPTION(MAXDOP 1)"""

PURCHASES = """SELECT s.StockProductID purchase_line_id,s.StockID purchase_id,s.ProductID product_id,
 s.SpecID specification_id,s.GoodsCode document_sku,s.Status line_status,
 h.Status header_status,h.StockType stock_type,h.CustID header_supplier_id,h.MoneyKind currency_code,
 h.SaleContractID header_sale_id,he.ApproveStatus approval_status,he.ExecStatus execution_status,
 b.StockProductID extension_line_id,b.ContractType source_type,b.DetailType detail_type,b.TypeID line_type,
 b.ContractID source_contract_id,b.ContractProductID source_contract_line_id,
 b.HandContractProductID manual_source_line_id,b.SupplyerID line_supplier_id,
 b.StdNum standard_quantity,b.StdUnit standard_unit,b.PartsInfoPlanID parts_plan_id,
 p.ContractID parts_plan_contract_id,p.PartsSpecID parts_plan_spec_id,px.ID parts_snapshot_id,
 px.ModuleID parts_snapshot_module_id,px.SourceMainID parts_snapshot_contract_id,
 px.PartsSpecID parts_snapshot_spec_id
 FROM csidbo.Stock_Product_Info s LEFT JOIN csidbo.Stock_Info h ON h.ID=s.StockID
 LEFT JOIN csidbo.Stock_InfoBase he ON he.StockID=h.ID
 LEFT JOIN csidbo.Stock_Product_InfoBase b ON b.StockProductID=s.StockProductID
 LEFT JOIN csidbo.Contract_Parts_InfoPlan p ON p.ID=b.PartsInfoPlanID
 LEFT JOIN csidbo.Product_PartsEx px ON px.ID=p.PEXID
 ORDER BY s.StockProductID OPTION(MAXDOP 1)"""

QUOTES = """SELECT q.QuotedProductID quote_line_id,q.QuotedID quote_id,q.ProductID product_id,
 q.SpecID specification_id,q.GoodsCode document_sku,q.Status line_status
 FROM csidbo.Quoted_Product_Info q ORDER BY q.QuotedProductID OPTION(MAXDOP 1)"""

PROJECTIONS = {
    "sales": ("Contract_Product_Info", "contract_line_id", SALES),
    "purchases": ("Stock_Product_Info", "purchase_line_id", PURCHASES),
    "quotes": ("Quoted_Product_Info", "quote_line_id", QUOTES),
    "product_types": ("Product_Info", "product_id", "SELECT ProductID product_id,TypeID product_type_id FROM csidbo.Product_Info ORDER BY ProductID"),
    "types": ("Product_Type", "type_id", "SELECT ProductTypeID type_id,ParentID parent_id,TypeName name FROM csidbo.Product_Type ORDER BY ProductTypeID"),
    "specifications": ("Product_Spec", "specification_id", "SELECT ProductSpecID specification_id,ProductID product_id FROM csidbo.Product_Spec ORDER BY ProductSpecID"),
    "currencies": ("Dict_Currency", "currency_id", "SELECT ID currency_id,EMoneyName currency FROM csidbo.Dict_Currency ORDER BY ID"),
}


def archive_path(state, source_id):
    from snapshot_catalog import _identifier

    state = Path(state).resolve()
    folder = state / "exports"
    path = folder / (_identifier(source_id) + f".history-v{HISTORY_VERSION}.json")
    if folder.resolve().parent != state or path.is_symlink():
        raise ValueError("History export path escaped the SQLite catalog")
    return path


def _read(cur, base, key, statement):
    from query_policy import select_sql

    # These table names and statements are fixed in the maintenance code.
    count_sql = select_sql({"find_customer": f"SELECT COUNT_BIG(*) FROM csidbo.{base}"}, "find_customer")
    count = run_read(lambda: cur.execute(count_sql).fetchval())
    query = select_sql({"find_customer": statement}, "find_customer")
    rows = run_read(lambda: cur.execute(query).fetchall())
    columns = [column[0] for column in cur.description]
    key_index = columns.index(key)
    keys = [row[key_index] for row in rows]
    if len(rows) != count or len(set(keys)) != count or keys != sorted(keys) or any(type(k) is not int or k <= 0 for k in keys):
        raise ValueError("Full source projection keys or row count differ: " + base)
    return [dict(zip(columns, row, strict=True)) for row in rows]


def read_history(context):
    import pyodbc
    import win32api

    from localdb import CONNECTION

    catalog = SnapshotCatalog(ROOT / "private/snapshots")
    if catalog.active() != context:
        raise ValueError("History extraction requires the active audited SQL copy")
    with closing(pyodbc.connect(CONNECTION + "DATABASE=" + context["database"], autocommit=True, timeout=15)) as db:
        db.timeout = 45
        cursor = db.cursor()
        identity = run_read(lambda: cursor.execute("""SELECT DB_NAME(),CONVERT(nvarchar(128),SERVERPROPERTY('MachineName')),
            CONVERT(varchar(40),SERVERPROPERTY('InstanceName')),CONNECTIONPROPERTY('net_transport'),
            CONVERT(varchar(20),DATABASEPROPERTYEX(DB_NAME(),'Updateability'))""").fetchone())
        if (not identity or str(identity[1]).casefold() != win32api.GetComputerName().casefold()
                or (identity[0], *identity[2:]) != (context["database"], "SQLEXPRESS", "Shared memory", "READ_ONLY")
                or source_fingerprint(cursor) != context["snapshot_fingerprint"]):
            raise ValueError("Expected the audited local READ_ONLY database and fingerprint")
        projections = {}
        for name, query in PROJECTIONS.items():
            stage("history_" + name)
            projections[name] = _read(cursor, *query)
        if source_fingerprint(cursor, "snapshot_after") != context["snapshot_fingerprint"] or catalog.active() != context:
            raise ValueError("History extraction source changed")
    result = {"version": HISTORY_VERSION, "source_snapshot_id": context["snapshot_id"],
              "source_fingerprint": context["snapshot_fingerprint"],
              "backup_finished_at": context.get("backup_finished_at"), "access_mode": "READ_ONLY",
              "transport": "Shared memory", "exported_at": datetime.now(timezone.utc).isoformat(),
              "projections": projections}
    return json.loads(json.dumps(result, default=encode, allow_nan=False))


def export_history(state, *, expected_source=None, manage_service=False):
    from .update import sql_service_for_update

    state = state_root(state)
    catalog = SnapshotCatalog(ROOT / "private/snapshots")
    source = catalog.active()
    if expected_source is not None and source["snapshot_id"] != expected_source:
        raise ValueError("Active audited SQL source changed before history extraction")
    path = archive_path(state, source["snapshot_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    service_report = {}
    with _file_lock(state / "conversion.lock"):
        if catalog.active() != source:
            raise ValueError("The audited SQL source changed before history extraction")
        if path.is_file():
            data, _ = load_archive(path)
            if (data.get("version"), data.get("source_snapshot_id"), data.get("source_fingerprint")) != (
                HISTORY_VERSION, source["snapshot_id"], source["snapshot_fingerprint"]
            ):
                raise ValueError("Existing history archive does not match the active SQL source")
            status = "ALREADY_EXPORTED"
        else:
            lifecycle = sql_service_for_update(service_report, lambda _: None) if manage_service else nullcontext()
            with lifecycle:
                data = read_history(source)
            _write(path, data)
            status = "EXPORTED"
    return {"status": status, "source_snapshot_id": source["snapshot_id"],
            "counts": {table: len(rows) for table, rows in data["projections"].items()},
            "evidence": path.relative_to(ROOT).as_posix(), **service_report}
