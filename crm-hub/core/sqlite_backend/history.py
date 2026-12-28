"""Build and query audited historical document relations in an immutable SQLite copy."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from enum import Enum
from hashlib import sha256
import json
from typing import Annotated, Literal

from pydantic import Field

from business_queries import ID_VALUE, LIMIT
from business_rules import allocated_sales_amount, is_released_procurement
from data_mapping import normalize_currency
from data_repository import RelationshipUnavailable


HISTORY_VERSION = 1
TOOL = "query_business_history"
TABLE = "business_history"
SOURCE_ID = "crm-local-products"
PAGE_ROW_BYTES = 9_000  # Reserve space for the receipt and MCP framing in the client's context.
SUMMARY_PRODUCT_FIELDS = (
    "status", "document_product_id", "document_specification_id", "document_sku", "master_sku",
    "product_type_id", "product_type", "rag_source",
)
SUMMARY_FIELDS = (
    "document_kind", "document_id", "document_number", "document_date", "line_id", "customer_id", "customer_name",
    "sales_contract_id", "sales_contract_number", "sales_contract_line_id", "relation_status", "part_status",
    "purchase_supplier_id", "purchase_supplier_name", "supplier_source", "supplier_disagrees_with_header",
    "document_product_name", "product", "quantity", "quantity_unit", "currency", "released_as_customer_order",
    "allocated_sales_amount", "sales_amount_status", "purchase_line_amount_raw", "purchase_currency_code_raw",
    "original_sales_amount", "quoted_amount_original_currency", "origin_quote", "released_purchase_lines",
)
SOURCES = {
    "Contract_Info": "ID CustID ContractNo SignDate MoneyKindID Status",
    "Contract_Product_Info": "ContractProductID ContractID ProductID SpecID GoodsCode GoodsCName GoodsSpec GoodsNum GoodsUnit Status",
    "Contract_Product_InfoEx": "ContractProductID ContractID QuotedID QuotedProductID StdNum StdUnit FCTotalPrice",
    "Stock_Info": "ID StockNo CustID SignDate Status StockType MoneyKind SaleContractID",
    "Stock_InfoBase": "StockID ApproveStatus ExecStatus",
    "Stock_Product_Info": "StockProductID StockID ProductID SpecID GoodsCode GoodsCName GoodsSpec GoodsNum GoodsUnit Status",
    "Stock_Product_InfoBase": "StockProductID ContractID ContractProductID HandContractProductID ContractType DetailType TypeID SupplyerID PartsInfoPlanID StdNum StdUnit TotalPrice",
    "Contract_Parts_InfoPlan": "ID ContractID PartsSpecID PEXID",
    "Product_PartsEx": "ID ModuleID SourceMainID PartsSpecID",
    "Quoted_Info": "ID CustID QuotedNo QuotedDate MoneyKindID",
    "Quoted_Product_Info": "QuotedProductID QuotedID ProductID SpecID GoodsCode GoodsCName GoodsSpec GoodsNum GoodsUnit Status",
    "Quoted_Product_InfoEx": "QuotedProductID TotalQuotePrice FCTotalQuotePrice",
    "Product_Info": "ProductID GoodsCode TypeID",
    "Product_Spec": "ProductSpecID ProductID",
    "Product_Type": "ProductTypeID ParentID TypeName",
    "Cust_Info": "ID CustName",
    "Dict_Currency": "ID EMoneyName",
}
SOURCES = {f"csidbo.{table}": columns.split() for table, columns in SOURCES.items()}

QUERY = f"""WITH scope AS (
    SELECT line_id,product_id,product_type_id,document_date FROM {TABLE} WHERE kind=?
      AND (customer_id=? OR ? IS NULL) AND (supplier_id=? OR ? IS NULL)
      AND (document_id=? OR ? IS NULL) AND (line_id=? OR ? IS NULL) AND (sales_contract_id=? OR ? IS NULL)
      AND (document_date>=? OR ? IS NULL) AND (document_date<? OR ? IS NULL)
      AND (?=0 OR released=1)
), matched AS (
    SELECT line_id FROM scope WHERE (product_id=? OR ? IS NULL)
      AND (? IS NULL OR EXISTS (SELECT 1 FROM business_product_type_path t
                                WHERE t.type_id=scope.product_type_id AND t.ancestor_id=?))
), page AS (
    SELECT line_id FROM matched WHERE line_id>? ORDER BY line_id LIMIT ?
)
SELECT page.line_id,details.payload,(SELECT COUNT(*) FROM matched) AS total_rows,
    (SELECT COUNT(*) FROM matched WHERE line_id>?) AS remaining_rows,
    (SELECT COUNT(*) FROM scope) AS scope_rows,
    (SELECT COUNT(*) FROM scope WHERE product_id IS NULL) AS scope_unresolved_product_rows,
    (SELECT COUNT(*) FROM scope WHERE product_type_id IS NULL) AS scope_unresolved_type_rows,
    (SELECT COUNT(*) FROM scope WHERE document_date IS NULL) AS scope_undated_rows,
    (SELECT COUNT(*) FROM {TABLE} WHERE kind='purchase' AND release_unresolved=1 AND customer_id=?
        AND (document_date>=? OR ? IS NULL) AND (document_date<? OR ? IS NULL)) AS buyer_unresolved_release_rows,
    (SELECT COUNT(*) FROM {TABLE} WHERE kind='purchase' AND customer_id IS NULL AND release_unresolved=1
        AND (document_date>=? OR ? IS NULL) AND (document_date<? OR ? IS NULL)) AS unattributed_candidate_rows
FROM (SELECT 1) LEFT JOIN page ON 1=1
LEFT JOIN {TABLE} details ON details.kind=? AND details.line_id=page.line_id
ORDER BY page.line_id"""


def revision_id(source_id):
    return source_id + f"-history-v{HISTORY_VERSION}"


def keyed(rows, field):
    result = {row[field]: dict(row) for row in rows}
    if len(result) != len(rows) or any(type(k) is not int or k <= 0 for k in result):
        raise ValueError("Missing or repeated history key: " + field)
    return result


def same_keys(expected, actual, label):
    if expected.keys() != actual.keys():
        raise ValueError(f"History keys differ for {label}: {len(expected.keys() - actual.keys())} missing, "
                         f"{len(actual.keys() - expected.keys())} additional")


def product_reference(row, products, specifications, types, type_paths):
    pid, sid, sku = row["product_id"], row["specification_id"], row["document_sku"]
    master = products.get(pid)
    specification = specifications.get(sid)
    spec_status = "missing_source_key" if not sid else "master_missing"
    if specification is not None:
        spec_status = "matched" if specification["product_id"] == pid and master else "product_conflict"
    state = "missing_source_key" if not pid else "master_missing"
    if master:
        document_code = (sku or "").strip().casefold()
        master_code = (master["product_code"] or "").strip().casefold()
        if document_code and master_code and document_code != master_code:
            state = "document_sku_differs"
        elif spec_status == "product_conflict":
            state = "specification_product_conflict"
        else:
            state = "matched"
    category = types.get(master["product_type_id"]) if state == "matched" else None
    return {"status": state, "document_product_id": pid, "document_specification_id": sid,
            "document_sku": sku, "master_sku": master["product_code"] if master else None,
            "specification_status": spec_status, "specification_product_id": specification["product_id"] if specification else None,
            "product_type_id": category["type_id"] if category else None,
            "product_type": category["name"] if category else None,
            "product_type_path": type_paths[category["type_id"]] if category else [],
            "rag_source": {"source_id": SOURCE_ID, "external_id": str(pid)} if state == "matched" else None}


def quote_reference(line, quotes, customer_id, extension_status):
    qid, qline = line["origin_quote_id"], line["origin_quote_line_id"]
    match = quotes.get(qline)
    if not qid and not qline:
        state = "no_source_reference"
    elif extension_status != "matched" or not match or (qid and qid != match["document_id"]) or match["customer_id"] != customer_id:
        state = "unresolved_source"
    else:
        state = "matched"
    return {"status": state, "source_quote_id": qid, "source_quote_line_id": qline,
            "quote_id": match["document_id"] if state == "matched" else None,
            "quote_line_id": qline if state == "matched" else None}


def purchase_reference(raw, sales, header, document, parties, currencies):
    source_id = raw["source_contract_line_id"] or raw["manual_source_line_id"]
    sale = sales.get(source_id)
    linked = (raw["source_type"] == 0 and sale is not None
              and sale["document_id"] == raw["source_contract_id"]
              and raw["extension_line_id"] == raw["purchase_line_id"]
              and (not raw["manual_source_line_id"] or raw["manual_source_line_id"] == source_id))
    relation = "matched" if linked else "unresolved_source"
    if raw["source_type"] == 2 and not source_id and not raw["source_contract_id"]:
        relation = "other_procurement_source"
    if not linked:
        sale = None
    part_status = "not_a_component"
    if raw["parts_plan_id"] or raw["line_type"] == 1 or raw["stock_type"] == 1:
        part_status = "matched" if (linked and raw["parts_plan_id"] and raw["parts_snapshot_id"]
                       and raw["parts_snapshot_module_id"] == 1700
                       and raw["parts_plan_contract_id"] == raw["parts_snapshot_contract_id"] == raw["source_contract_id"]
                       and raw["parts_plan_spec_id"] == raw["parts_snapshot_spec_id"] == raw["specification_id"]) else "unresolved"
    release_fields = {key: raw[key] for key in ("header_status", "line_status", "approval_status",
                      "execution_status", "stock_type", "source_type", "parts_plan_id")}
    release_fields["quantity"] = document["quantity_raw"]
    complete_status = raw["line_type"] is not None and all(value is not None for value in release_fields.values())
    qualifies = complete_status and raw["line_type"] == 0 and is_released_procurement(**release_fields)
    if qualifies and (not linked or raw["source_contract_line_id"] != source_id):
        release_status = "source_unresolved"
    elif qualifies and sale["line_status"] == sale["header_status"] == "0":
        release_status = "released"
    else:
        release_status = "not_released_under_rule" if complete_status else "status_unresolved"
    released = release_status == "released"
    allocation = None
    if (released and sale["sales_extension_status"] == "matched" and sale["sales_currency"]
            and sale["original_sales_amount"] is not None and sale["standard_quantity"] is not None
            and raw["standard_quantity"] is not None):
        if Decimal(sale["standard_quantity"]) > 0 and Decimal(raw["standard_quantity"]) >= 0:
            allocation = str(allocated_sales_amount(sale["original_sales_amount"], raw["standard_quantity"], sale["standard_quantity"]))
    supplier_id = raw["line_supplier_id"] or raw["header_supplier_id"]
    supplier = parties.get(supplier_id)
    return {
        "document_kind": "purchase", "line_id": raw["purchase_line_id"], "document_id": raw["purchase_id"],
        "document_number": header["purchase_number"], "document_date": header["signed_at"],
        "relation_status": relation, "source_contract_id_raw": raw["source_contract_id"],
        "source_contract_line_id_raw": raw["source_contract_line_id"], "manual_source_line_id_raw": raw["manual_source_line_id"],
        "purchase_header_sales_contract_id_raw": raw["header_sale_id"],
        "source_type_raw": raw["source_type"], "stock_type_raw": raw["stock_type"],
        "line_type_raw": raw["line_type"], "detail_type_raw": raw["detail_type"],
        "customer_id": sale["customer_id"] if sale else None, "customer_name": sale["customer_name"] if sale else None,
        "sales_contract_id": sale["document_id"] if sale else None,
        "sales_contract_number": sale["document_number"] if sale else None,
        "sales_contract_line_id": sale["line_id"] if sale else None,
        "purchase_supplier_id": supplier_id if supplier else None, "purchase_supplier_name": supplier["company_name"] if supplier else None,
        "supplier_source": "purchase_line" if raw["line_supplier_id"] else "purchase_header",
        "supplier_status": "matched" if supplier else "unresolved",
        "header_supplier_id_raw": raw["header_supplier_id"], "line_supplier_id_raw": raw["line_supplier_id"],
        "supplier_disagrees_with_header": bool(raw["line_supplier_id"] and raw["line_supplier_id"] != raw["header_supplier_id"]),
        "part_status": part_status, "parts_plan_id_raw": raw["parts_plan_id"],
        "parts_snapshot_id": raw["parts_snapshot_id"], "parts_plan_specification_id": raw["parts_plan_spec_id"],
        "parts_snapshot_specification_id": raw["parts_snapshot_spec_id"],
        "document_product_name": document["product_name_snapshot"], "document_specification": document["specification_snapshot"],
        "quantity": document["quantity_raw"], "quantity_unit": document["unit_raw"],
        "standard_quantity": raw["standard_quantity"], "standard_unit": raw["standard_unit"],
        "line_status": raw["line_status"], "header_status": raw["header_status"],
        "approval_status": raw["approval_status"], "execution_status": raw["execution_status"],
        "released_as_customer_order": bool(released), "allocated_sales_amount": allocation,
        "sales_amount_status": "calculated" if allocation is not None else "source_incomplete" if released else "outside_release_scope",
        "release_status": release_status,
        "original_sales_amount": sale["original_sales_amount"] if sale else None,
        "original_sales_standard_quantity": sale["standard_quantity"] if sale else None,
        "sales_currency": sale["sales_currency"] if sale else None, "currency": sale["sales_currency"] if sale else None,
        "purchase_line_amount_raw": document["line_amount_raw"], "purchase_currency_code_raw": raw["currency_code"],
        "purchase_currency_dictionary_label": currencies.get(raw["currency_code"]),
    }


def install(db, data, source, archive_sha256):
    if (data["version"] != HISTORY_VERSION or data["source_snapshot_id"] != source["snapshot_id"]
            or data["source_fingerprint"] != source["snapshot_fingerprint"]
            or data["backup_finished_at"] != source.get("backup_finished_at")
            or (data["access_mode"], data["transport"]) != ("READ_ONLY", "Shared memory")):
        raise ValueError("History archive does not match the audited source")
    proj = data["projections"]

    def table(name, key):
        return keyed(db.execute("SELECT * FROM " + name).fetchall(), key)

    parties = table("find_customer", "customer_key")
    products = table("find_product", "product_key")
    specs = keyed(proj["specifications"], "specification_id")
    same_keys(table("find_product_specifications", "specification_key"), specs, "specifications")
    product_types = keyed(proj["product_types"], "product_id")
    same_keys(products, product_types, "product categories")
    for pid, product in products.items():
        product.update(product_types[pid])
    types = keyed(proj["types"], "type_id")
    type_paths = {}
    for type_id in types:
        seen, path, current = set(), [], type_id
        while current in types and current not in seen:
            item = types[current]
            path.append({"id": current, "name": item["name"]})
            seen.add(current)
            current = item["parent_id"]
        type_paths[type_id] = list(reversed(path))
    db.execute("CREATE TABLE business_product_type_path (type_id INTEGER NOT NULL, ancestor_id INTEGER NOT NULL, PRIMARY KEY (type_id,ancestor_id)) STRICT")
    db.executemany("INSERT INTO business_product_type_path VALUES (?,?)",
                   ((type_id, node["id"]) for type_id, path in type_paths.items() for node in path))
    currencies = {row["currency_id"]: normalize_currency(row["currency"]) for row in proj["currencies"]}

    def document_rows(kind, head, lines, raw, line_key, parent_key):
        same_keys(lines, raw, kind)
        result = {}
        for line_id, details in raw.items():
            line = lines[line_id]
            doc_id = details[parent_key]
            header = head.get(doc_id)
            prefix = parent_key.removesuffix("_id")
            date_field = "quoted_at" if kind == "quote" else "signed_at"
            if not header or line[prefix + "_key"] != doc_id:
                raise ValueError("History document parent differs for " + kind)
            party = parties.get(header["_party_id"])
            if not party:
                raise ValueError("History customer key has no audited master")
            row = {"document_kind": kind, "line_id": details[line_key], "document_id": doc_id,
                   "document_number": header[prefix + "_number"], "document_date": line[date_field],
                   "customer_id": header["_party_id"], "customer_name": party["company_name"],
                   "document_product_name": line["product_name_snapshot"], "document_specification": line["specification_snapshot"],
                   "quantity": line["quantity_raw"], "quantity_unit": line["unit_raw"],
                   "line_status": details["line_status"], "currency_code_raw": line["currency_code_raw"],
                   "currency": currencies.get(line["currency_code_raw"]),
                   "product": product_reference(details, products, specs, types, type_paths)}
            if kind == "sale":
                row["sales_extension_contract_id_raw"] = details["extension_contract_id"]
                row["sales_extension_status"] = "matched" if details["extension_line_id"] == line_id else "unresolved"
                row["sales_extension_contract_disagrees"] = bool(details["extension_contract_id"] and details["extension_contract_id"] != doc_id)
                row.update(header_status=header["status_raw"], original_sales_amount=line["fc_line_amount_raw"],
                           sales_currency=row["currency"], standard_quantity=details["standard_quantity"], standard_unit=details["standard_unit"])
            else:
                row["quoted_amount_raw"] = line["quote_line_amount_raw"]
                row["quoted_amount_original_currency"] = line["fc_quote_line_amount_raw"]
            result[line_id] = row
        return result

    quotes = document_rows("quote", table("get_customer_quotes", "quote_key"), table("get_quote_details", "quote_line_key"),
                           keyed(proj["quotes"], "quote_line_id"), "quote_line_id", "quote_id")
    sale_raw = keyed(proj["sales"], "contract_line_id")
    sales = document_rows("sale", table("get_customer_contracts_in_year", "contract_key"), table("get_contract_details", "contract_line_key"),
                          sale_raw, "contract_line_id", "contract_id")
    for key, sale in sales.items():
        sale["origin_quote"] = quote_reference(sale_raw[key], quotes, sale["customer_id"], sale["sales_extension_status"])

    purchase_headers = table("get_purchase_orders", "purchase_key")
    purchase_details = table("get_purchase_order_details", "purchase_line_key")
    purchase_raw = keyed(proj["purchases"], "purchase_line_id")
    same_keys(purchase_details, purchase_raw, "purchases")
    purchases = []
    by_contract_line = defaultdict(list)
    for key, raw in purchase_raw.items():
        line = purchase_details[key]
        header = purchase_headers.get(raw["purchase_id"])
        if (not header or line["purchase_key"] != raw["purchase_id"] or header["_party_id"] != raw["header_supplier_id"]
                or header["status_raw"] != raw["header_status"] or line["currency_code_raw"] != raw["currency_code"]):
            raise ValueError("History purchase parent or currency differs")
        row = purchase_reference(raw, sales, header, line, parties, currencies)
        row["purchase_product"] = product_reference(raw, products, specs, types, type_paths)
        sale = sales.get(row["sales_contract_line_id"])
        row["sales_product"] = sale["product"] if sale else None
        use_sales = sale is not None and row["part_status"] == "not_a_component" and raw["line_type"] == raw["stock_type"] == 0
        row["product"] = row["sales_product"] if use_sales else row["purchase_product"]
        row["product_basis"] = "source_sales_line" if use_sales else "purchase_line"
        other_id = row["purchase_product"]["document_product_id"]
        if use_sales and other_id and other_id != row["sales_product"]["document_product_id"]:
            row["product"] = {**row["product"], "status": "purchase_sales_product_conflict", "rag_source": None}
        if sale is not None:
            by_contract_line[sale["line_id"]].append(row)
        purchases.append(row)

    for line_id, sale in sales.items():
        linked = by_contract_line[line_id]
        released = [row for row in linked if row["released_as_customer_order"]]
        sale["linked_purchase_lines"] = len(linked)
        sale["released_purchase_lines"] = len(released)
        sale["last_purchase_date"] = max((row["document_date"] for row in released if row["document_date"]), default=None)

    by_purchase = {row["line_id"]: row for row in purchases}
    approved = db.execute("""SELECT purchase_line_id,purchase_id,contract_line_id,customer_id,factory_id,
            quantity,quantity_unit,sales_amount,purchase_amount_rmb,currency FROM released_category_lines""").fetchall()
    for approved_row in approved:
        row = by_purchase[approved_row["purchase_line_id"]]
        if (not row["released_as_customer_order"]
                or (row["document_id"], row["sales_contract_line_id"], row["customer_id"], row["purchase_supplier_id"],
                    row["quantity_unit"], row["sales_currency"])
                != (approved_row["purchase_id"], approved_row["contract_line_id"], approved_row["customer_id"],
                    approved_row["factory_id"], approved_row["quantity_unit"], approved_row["currency"])
                or any(row[a] is None or Decimal(row[a]) != Decimal(approved_row[b]) for a, b in (
                    ("quantity", "quantity"), ("allocated_sales_amount", "sales_amount"), ("purchase_line_amount_raw", "purchase_amount_rmb")))):
            raise ValueError("Historical linkage does not match the audited Q3 purchase lines")

    db.execute(f"""CREATE TABLE {TABLE} (
        kind TEXT NOT NULL, line_id INTEGER NOT NULL, document_id INTEGER NOT NULL, document_date TEXT,
        customer_id INTEGER, supplier_id INTEGER, sales_contract_id INTEGER, product_id INTEGER,
        product_type_id INTEGER, released INTEGER NOT NULL, release_unresolved INTEGER NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY (kind,line_id)
    ) STRICT""")
    statuses = Counter()
    rows = [*quotes.values(), *sales.values(), *purchases]

    def values(row):
        product = row["product"]
        statuses[(row["document_kind"], product["status"])] += 1
        return (row["document_kind"], row["line_id"], row["document_id"], row["document_date"], row["customer_id"],
                row.get("purchase_supplier_id"), row.get("sales_contract_id") or (row["document_id"] if row["document_kind"] == "sale" else None),
                product["document_product_id"] if product["rag_source"] else None,
                product["product_type_id"] if product["rag_source"] else None,
                int(row.get("released_as_customer_order", False)),
                int(row.get("release_status") in {"source_unresolved", "status_unresolved"}),
                json.dumps(row, ensure_ascii=False, allow_nan=False))

    db.executemany(f"INSERT INTO {TABLE} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", map(values, rows))
    coverage = {"version": HISTORY_VERSION, "archive_sha256": archive_sha256, "exported_at": data["exported_at"],
                "counts": {"sale": len(sales), "purchase": len(purchases), "quote": len(quotes)},
                "purchase_relations": dict(Counter(row["relation_status"] for row in purchases)),
                "component_relations": dict(Counter(row["part_status"] for row in purchases)),
                "quote_relations": dict(Counter(row["origin_quote"]["status"] for row in sales.values())),
                "sales_extension_relations": dict(Counter(row["sales_extension_status"] for row in sales.values())),
                "product_relations": {kind: {status: count for (k, status), count in statuses.items() if k == kind}
                                      for kind in ("sale", "purchase", "quote")},
                "released_customer_order_lines": sum(row["released_as_customer_order"] for row in purchases),
                "purchase_release_statuses": dict(Counter(row["release_status"] for row in purchases)),
                "purchase_sales_amount_statuses": dict(Counter(row["sales_amount_status"] for row in purchases)),
                "q3_control_lines": len(approved),
                "undated_rows": dict(Counter(row["document_kind"] for row in rows if row["document_date"] is None)),
                "supplier_relations": dict(Counter(row["supplier_status"] for row in purchases)),
                "backup_finished_at": data["backup_finished_at"]}
    db.execute("INSERT INTO snapshot_metadata VALUES ('history', ?)", (json.dumps(coverage, ensure_ascii=False),))
    db.execute("EXPLAIN " + QUERY, [None] * QUERY.count("?")).fetchall()
    return coverage


def load_archive(path):
    content = path.read_bytes()
    return json.loads(content), sha256(content).hexdigest()


class DocumentKind(str, Enum):
    purchase = "purchase"
    sale = "sale"
    quote = "quote"


RecordID = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
Cursor = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
DateText = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]


def register(registry, service):
    @registry.tool()
    def query_business_history(kind: DocumentKind = DocumentKind.purchase, customer_id: ID_VALUE | None = None,
                               supplier_id: ID_VALUE | None = None, product_id: RecordID | None = None,
                               product_type_id: RecordID | None = None, document_id: RecordID | None = None,
                               line_id: RecordID | None = None, sales_contract_id: RecordID | None = None, start: DateText | None = None,
                               end_exclusive: DateText | None = None, released_only: Annotated[bool, Field(strict=True)] = False,
                               after_line_id: Cursor = 0, limit: LIMIT = 20,
                               detail: Literal["full", "summary"] | None = None) -> dict:
        """查询CRM 快照全部期间的采购、销售或报价明细。条件可组合。客户实购用 purchase + released_only，日期为采购单据日期。按产品来源 ID 或CRM 品类（含子类）过滤。RAG 用 product.rag_source 的 source_id 和 external_id 查档。默认返回摘要，按 line_id 查询时默认返回原始明细。limit 为 1 到 50 的行数上限，长明细会提前分页。将 next_after_line_id 传给 after_line_id，直到 has_more 为 false。"""
        if (released_only or supplier_id is not None) and kind != DocumentKind.purchase:
            raise ValueError("Release and supplier filters apply to purchase history")
        if kind == DocumentKind.quote and sales_contract_id is not None:
            raise ValueError("Sales contract filters apply to sales and purchase history")
        if start is not None:
            date.fromisoformat(start)
        if end_exclusive is not None:
            date.fromisoformat(end_exclusive)
        if start and end_exclusive and start >= end_exclusive:
            raise ValueError("The start date must precede the exclusive end date")
        detail = detail or ("full" if line_id is not None else "summary")
        coverage = service.context.get("history")
        if not coverage:
            raise RelationshipUnavailable("The pinned SQLite snapshot has no full history projection")
        resolve = service.handles.resolve
        buyer = resolve("customer", customer_id) if customer_id is not None else None
        supplier = resolve("customer", supplier_id) if supplier_id is not None else None
        scope_filters = [value for value in (buyer, supplier, document_id, line_id, sales_contract_id, start, end_exclusive) for _ in range(2)]
        period_filters = [start, start, end_exclusive, end_exclusive]
        result = service.read(TOOL, [kind.value, *scope_filters, int(released_only), product_id, product_id,
                                    product_type_id, product_type_id, after_line_id, limit, after_line_id,
                                    buyer, *period_filters, *period_filters, kind.value], limit)
        if not result:
            return {"status": "OK", "kind": kind.value, "detail": detail, "rows": [], "total": 0,
                    "returned": 0, "zero_hit": True, "next_after_line_id": None, "has_more": False,
                    "released_only": released_only,
                    "requested_period": {"start": start, "end_exclusive": end_exclusive},
                    "snapshot_coverage": coverage,
                    "scope_rows_before_product_filters": 0,
                    "scope_unresolved_product_rows": 0,
                    "scope_unresolved_type_rows": 0,
                    "scope_undated_rows": 0,
                    "buyer_unresolved_release_rows_in_period": 0 if buyer is not None and kind == DocumentKind.purchase else None,
                    "unattributed_purchase_candidates_in_period": 0 if kind == DocumentKind.purchase else None,
                    "notes": ["全量指当前快照记录。采购单日期用于查询采购下达范围。",
                              "零命中仅表示当前筛选在当前快照中没有匹配记录，不表示服务故障。"]}
        total, remaining = result[0]["total_rows"], result[0]["remaining_rows"]
        rows, page_bytes = [], 0
        for record in result:
            if record["line_id"] is None:
                continue
            row = json.loads(record["payload"])
            if detail == "summary":
                row = {field: row[field] for field in SUMMARY_FIELDS if row.get(field) is not None}
                row["product"] = {field: row["product"][field] for field in SUMMARY_PRODUCT_FIELDS
                                  if row["product"].get(field) is not None}
            size = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
            if rows and page_bytes + size > PAGE_ROW_BYTES:
                break
            rows.append(row)
            page_bytes += size
        cursor = rows[-1]["line_id"] if rows and remaining > len(rows) else None
        return {"status": "OK", "kind": kind.value, "detail": detail, "rows": rows, "total": total, "returned": len(rows),
                "zero_hit": total == 0, "next_after_line_id": cursor, "has_more": cursor is not None, "released_only": released_only,
                "requested_period": {"start": start, "end_exclusive": end_exclusive},
                "snapshot_coverage": coverage,
                "scope_rows_before_product_filters": result[0]["scope_rows"],
                "scope_unresolved_product_rows": result[0]["scope_unresolved_product_rows"],
                "scope_unresolved_type_rows": result[0]["scope_unresolved_type_rows"],
                "scope_undated_rows": result[0]["scope_undated_rows"],
                "buyer_unresolved_release_rows_in_period": result[0]["buyer_unresolved_release_rows"] if buyer is not None and kind == DocumentKind.purchase else None,
                "unattributed_purchase_candidates_in_period": result[0]["unattributed_candidate_rows"] if kind == DocumentKind.purchase else None,
                "notes": ["全量指当前快照记录。采购单日期用于查询采购下达范围。",
                          "已下达采购用于实际订单口径。供应商为采购承接方。",
                          "原始采购金额保留源币种编码。产品未核实的记录保留原单依据。"]}


def register_if_available(registry, service):
    if any(snapshot.get("history") for snapshot in service.catalog.published_snapshots()):
        register(registry, service)
