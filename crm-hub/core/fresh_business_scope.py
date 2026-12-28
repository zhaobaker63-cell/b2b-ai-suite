"""Check whether a restored snapshot can reuse the reviewed 2026 Q3 scope.

Both cursors must already point at local, read-only SQL Server copies. Only the
same complete quarter and unchanged evidence qualify. This module reads SELECTs
and returns counts and signatures. It does not activate snapshots or write evidence.
"""
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json

from business_rules import BUSINESS_RULE_VERSION, PRIMARY_CATEGORY_SCOPE, approved_quarter, is_released_procurement


_IDENTITY_SQL = """SELECT CONVERT(varchar(36),r.database_guid),
 CONVERT(varchar(36),r.recovery_fork_guid),CONVERT(varchar(20),@@DBTS,2),
 CONVERT(varchar(33),d.create_date,126),d.is_read_only,
 CONVERT(nvarchar(128),SERVERPROPERTY('InstanceName')),
 CONVERT(varchar(40),CONNECTIONPROPERTY('net_transport'))
 FROM sys.databases d JOIN sys.database_recovery_status r ON r.database_id=d.database_id
 WHERE d.database_id=DB_ID()"""

# Start from all Q3 purchase headers. LEFT JOIN makes missing source, eligibility
# and attribution records visible. The reviewed source-ID list is never a filter.
_SCOPE_SQL = """SELECT h.ID purchase_id,h.StockNo purchase_number,h.SignDate purchase_date,
 h.Status header_status,h.StockType stock_type,h.CustID factory_id,fc.ID factory_target_id,
 fc.CustName factory_name,h.MoneyKind purchase_currency,h.TotalPrice purchase_header_amount,
 h.RMBRate purchase_rmb_rate,h.USDRate purchase_usd_rate,
 he.StockID execution_target_id,he.ApproveStatus approval_status,he.ExecStatus execution_status,
 s.StockProductID purchase_line_id,s.Status line_status,s.ProductID purchase_product_id,s.SpecID purchase_spec_id,
 s.GoodsCode purchase_goods_code,s.GoodsCName purchase_name,s.GoodsEName purchase_english,
 s.GoodsSpec purchase_spec,s.GoodsNum quantity,s.GoodsUnit quantity_unit,
 s.StockUnit stock_unit,s.StockUnitQty stock_unit_quantity,s.UnitRate line_unit_rate,s.FeeAmt fee_amount,
 b.StockProductID purchase_extension_target_id,b.ContractType source_type,b.TypeID line_type,b.DetailType detail_type,
 b.PartsInfoPlanID parts_plan_id,b.ContractID source_contract_id,b.ContractProductID source_line_id,
 b.HandContractProductID hand_contract_product_id,b.SupplyerID line_factory_id,
 b.UnitPrice purchase_unit_price,b.TotalPrice purchase_amount,b.StdUnit purchase_std_unit,
 b.StdNum purchase_std_quantity,b.UnitRate purchase_std_rate,b.TaxTotal purchase_tax_total,
 b.DiscountTotal purchase_discount_total,
 d.ContractProductID contract_line_id,d.ContractID contract_id,d.Status sales_line_status,
 d.ProductID product_id,d.SpecID spec_id,d.GoodsCode goods_code,d.GoodsCName name,d.GoodsEName english_name,
 d.GoodsCDesc description,d.GoodsEDesc english_description,d.GoodsSpec specification,
 d.GoodsNum sales_quantity,d.GoodsUnit sales_unit,d.PieceNum sales_piece_count,d.NumPerPiece sales_number_per_piece,
 de.ContractProductID sales_extension_target_id,de.FCTotalPrice sales_fc_total,de.FCUnitPrice sales_fc_unit_price,
 de.StdNum sales_std_quantity,de.StdUnit sales_std_unit,de.UnitRate sales_std_rate,
 de.TotalPrice sales_local_amount,de.UnitPrice sales_local_unit_price,de.TaxTotal sales_tax_total,
 de.DiscountTotal sales_discount_total,
 ch.ID sales_header_target_id,ch.Status sales_header_status,ch.ContractNo contract_number,ch.SignDate contract_date,
 ch.CustID customer_id,ch.MoneyKindID sales_currency_id,ch.ExchangeRate sales_rmb_rate,ch.USDRate sales_usd_rate,
 ce.ContractID sales_header_extension_target_id,ce.ContractMoney sales_header_amount,
 ce.ExecStatus sales_execution_status,ce.ApproveStatus sales_approval_status,
 cu.ID customer_target_id,cu.CustName customer_name,cu.Country customer_country,
 cu.BussType customer_business_type,cu.CreateDate customer_created_at,
 currency.ID currency_target_id,currency.EMoneyName sales_currency,currency.CMoneyName sales_currency_name
 FROM csidbo.Stock_Info h LEFT JOIN csidbo.Stock_InfoBase he ON he.StockID=h.ID
 LEFT JOIN csidbo.Stock_Product_Info s ON s.StockID=h.ID
 LEFT JOIN csidbo.Stock_Product_InfoBase b ON b.StockProductID=s.StockProductID
 LEFT JOIN csidbo.Contract_Product_Info d ON d.ContractProductID=b.ContractProductID
 LEFT JOIN csidbo.Contract_Product_InfoEx de ON de.ContractProductID=d.ContractProductID
 LEFT JOIN csidbo.Contract_Info ch ON ch.ID=d.ContractID
 LEFT JOIN csidbo.Contract_InfoEx ce ON ce.ContractID=ch.ID
 LEFT JOIN csidbo.Cust_Info cu ON cu.ID=ch.CustID LEFT JOIN csidbo.Cust_Info fc ON fc.ID=h.CustID
 LEFT JOIN csidbo.Dict_Currency currency ON currency.ID=ch.MoneyKindID
 WHERE h.SignDate>=? AND h.SignDate<? OPTION(MAXDOP 1)"""

# Separate supplementary projection so extra catalogue/description rows are
# compared without multiplying the order-line counts. Product master fields
# serve as reviewed classification evidence only, not a general sales-product JOIN.
_CLASSIFICATION_SQL = """SELECT s.StockProductID purchase_line_id,d.ContractProductID contract_line_id,
 p.GoodsCDesc purchase_description,m.ProductID catalogue_product_id,m.GoodsCode catalogue_goods_code,
 m.GoodsCName catalogue_name,m.GoodsEName catalogue_english_name,m.TypeID catalogue_type_id,
 t.ProductTypeID catalogue_type_target_id,t.TypeName catalogue_category,
 CASE WHEN 1=0 THEN
  (SELECT COUNT_BIG(*) FROM csidbo.Product_Info u WHERE u.GoodsCode=d.GoodsCode) END catalogue_code_count
 FROM csidbo.Stock_Info h JOIN csidbo.Stock_Product_Info s ON s.StockID=h.ID
 LEFT JOIN csidbo.Stock_Product_InfoBase b ON b.StockProductID=s.StockProductID
 LEFT JOIN csidbo.Contract_Product_Info d ON d.ContractProductID=b.ContractProductID AND d.ContractID=b.ContractID
 LEFT JOIN csidbo.Stock_Product_Info_Desc p ON p.StockProductID=s.StockProductID
 LEFT JOIN csidbo.Product_Info m ON m.ProductID=d.ProductID
 LEFT JOIN csidbo.Product_Type t ON t.ProductTypeID=m.TypeID
 WHERE h.SignDate>=? AND h.SignDate<? OPTION(MAXDOP 1)"""

_EDGE_NAMES = ("approved_procurement_source", "sales_detail_extension", "customer_source", "factory_source")
_ROW_LIMIT = 10000
_SIGNATURE_VERSION = "1"


class _Blocked(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise _Blocked(reason)


def _snapshot(cursor, expected_instance=None):
    row = cursor.execute(_IDENTITY_SQL).fetchone()
    _require(row and len(row) == 7 and all(row[:4]), "SNAPSHOT_IDENTITY_UNAVAILABLE")
    _require(row[4] == 1 and (expected_instance is None or str(row[5]).casefold() == expected_instance.casefold())
             and str(row[6]).casefold() == "shared memory", "LOCAL_READ_ONLY_REQUIRED")
    return "/".join(row[:4])


def _read(cursor, statement, period):
    cursor.execute(statement, *period)
    names = [column[0] for column in cursor.description]
    _require(len(names) == len(set(names)), "AMBIGUOUS_PROJECTION")
    rows = cursor.fetchmany(_ROW_LIMIT + 1)
    _require(len(rows) <= _ROW_LIMIT, "QUARTER_ROW_LIMIT_EXCEEDED")
    return [dict(zip(names, row, strict=True)) for row in rows]


def _encode(value):
    if isinstance(value, Decimal) and value.is_finite():
        digits = format(value, "f")
        if "." in digits:
            digits = digits.rstrip("0").rstrip(".")
        return {"decimal": digits}
    if isinstance(value, (date, datetime)):
        return {"date": value.isoformat()}
    raise TypeError("Unexpected SQL evidence type")


def _row_hashes(rows):
    return Counter(sha256(json.dumps(row, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":"), default=_encode).encode()).hexdigest() for row in rows)


def _signature(hashes):
    return sha256(json.dumps(sorted(hashes.items()), separators=(",", ":")).encode()).hexdigest()


def _is_candidate(row):
    if row["purchase_line_id"] is None or row["line_type"] != 0:
        return False
    return (is_released_procurement(header_status=row["header_status"], line_status=row["line_status"],
                approval_status=row["approval_status"], execution_status=row["execution_status"],
                stock_type=row["stock_type"], source_type=row["source_type"],
                parts_plan_id=row["parts_plan_id"], quantity=row["quantity"])
            and row["source_contract_id"] == row["contract_id"]
            and row["sales_line_status"] == "0" and row["sales_header_status"] == "0")


def _verify_reference(rows, evidence, approved):
    candidates = [row for row in rows if _is_candidate(row)]
    reviewed = evidence["classification_scope"]["reviewed_lines"]
    _require(len(candidates) == reviewed == len({r["purchase_line_id"] for r in candidates}),
             "FROZEN_REVIEW_COUNT_MISMATCH")
    included = [row for row in candidates if row["contract_line_id"] in approved]
    _require({row["contract_line_id"] for row in included} == approved and len(included) == len(approved),
             "FROZEN_APPROVED_LINES_MISMATCH")
    for row in included:
        _require(row["sales_extension_target_id"] == row["contract_line_id"]
                 and row["source_line_id"] == row["contract_line_id"]
                 and row["factory_id"] == row["factory_target_id"] == row["line_factory_id"]
                 and row["customer_id"] == row["customer_target_id"]
                 and row["sales_currency_id"] == row["currency_target_id"]
                 and row["sales_currency"] in {"USD", "EUR", "RMB", "CNY"}
                 and row["sales_std_quantity"] is not None and row["sales_std_quantity"] > 0
                 and row["purchase_std_quantity"] is not None and row["sales_fc_total"] is not None
                 and row["purchase_amount"] is not None, "FROZEN_APPROVED_RELATION_MISMATCH")
    return len(candidates), len(included)


def classification_query(ids):
    """Carry targeted catalogue checks as bound values from reviewed evidence."""
    _require(isinstance(ids, (tuple, list)) and len(ids) <= 100 and
             all(type(value) is int and 0 < value <= 2147483647 for value in ids), "INVALID_TARGETED_CATALOGUE_IDS")
    if not ids:
        return _CLASSIFICATION_SQL
    return _CLASSIFICATION_SQL.replace("WHEN 1=0", "WHEN d.ContractProductID IN(" + ",".join("?" for _ in ids) + ")")


def targeted_catalogue_ids(workspace, evidence):
    """Read reviewed targeted catalogue IDs from the protected legacy evidence."""
    from pathlib import Path

    root = Path(workspace).resolve()
    relative = evidence.get("independent_sql", {}).get("checks")
    if not relative:
        return []
    path = (root / relative).resolve().with_name("targeted-catalog-corroboration.json")
    _require(path.is_relative_to((root / "private").resolve()), "INVALID_TARGETED_CATALOGUE_PATH")
    review = json.loads(path.read_text(encoding="utf-8-sig"))
    ids = review["summary"]["targeted_sales_lines"]
    classification_query(ids)
    return ids


def validate_scope(old_cursor, new_cursor, order_module, evidence, *, classification_ids=None):
    """Return PASS/reusable only for exact frozen-quarter evidence equivalence.

    `order_module` and `evidence` are the trusted frozen binding and manifest.
    A PASS is scoped to these rule versions, this quarter and the reported new
    snapshot. The caller must separately validate and publish its snapshot bundle.
    No product, customer, amount, raw SQL error or row hash leaves this function.
    """
    result = {"status": "BLOCKED", "reusable": False, "signature_version": _SIGNATURE_VERSION}
    try:
        period = approved_quarter(*evidence["approved_period"])
        period_strings = [value.isoformat() for value in period]
        approved_ids = evidence["approved_source_line_ids"]
        _require(isinstance(approved_ids, list) and approved_ids and
                 all(type(value) is int and value > 0 for value in approved_ids)
                 and approved_ids == sorted(set(approved_ids)), "INVALID_APPROVED_SCOPE")
        digest = sha256(",".join(map(str, approved_ids)).encode()).hexdigest()
        scope = evidence["classification_scope"]
        _require(evidence["business_rule_version"] == order_module.BUSINESS_RULE_VERSION == BUSINESS_RULE_VERSION
                 and evidence["mapping_version"] == order_module.MAPPING_VERSION == "1.0.0"
                 and evidence["snapshot"] == order_module.SNAPSHOT
                 and list(order_module.APPROVED_PERIOD) == period_strings
                 and digest == evidence["scope_sha256"] == order_module.SCOPE_SHA256
                 and list(order_module.APPROVED_SOURCE_LINE_IDS) == approved_ids
                 and scope["scope"] == order_module.CLASSIFICATION_SCOPE == PRIMARY_CATEGORY_SCOPE
                 and scope["included_lines"] == len(approved_ids)
                 and scope["reviewed_lines"] == scope["included_lines"] + scope["excluded_lines"]
                 and scope["uncertain_lines"] == 0
                 and evidence["independent_sql"]["status"] == "PASS"
                 and all(evidence["edges"][key]["status"] == "已验证" for key in _EDGE_NAMES),
                 "FROZEN_BINDING_MISMATCH")
        old_snapshot, new_snapshot = _snapshot(old_cursor), _snapshot(new_cursor)
        _require(old_snapshot == evidence["snapshot"], "FROZEN_SNAPSHOT_MISMATCH")
        result.update(old_snapshot=old_snapshot, new_snapshot=new_snapshot, approved_period=period_strings,
                      business_rule_version=BUSINESS_RULE_VERSION, mapping_version=order_module.MAPPING_VERSION,
                      scope_sha256=digest)
        old_rows = _read(old_cursor, _SCOPE_SQL, period)
        reviewed, included = _verify_reference(old_rows, evidence, set(approved_ids))
        new_rows = _read(new_cursor, _SCOPE_SQL, period)
        old_scope, new_scope = _row_hashes(old_rows), _row_hashes(new_rows)
        result.update(reviewed_lines=reviewed, included_lines=included,
                      old_quarter_rows=len(old_rows), new_quarter_rows=len(new_rows),
                      old_scope_signature=_signature(old_scope), new_scope_signature=_signature(new_scope))
        _require(old_scope == new_scope, "QUARTER_DATA_CHANGED")
        if classification_ids is None:
            from localdb import ROOT

            classification_ids = targeted_catalogue_ids(ROOT, evidence)
        statement = classification_query(classification_ids)
        params = (*classification_ids, *period)
        old_classification = _row_hashes(_read(old_cursor, statement, params))
        new_classification = _row_hashes(_read(new_cursor, statement, params))
        result.update(old_classification_signature=_signature(old_classification),
                      new_classification_signature=_signature(new_classification))
        _require(old_classification == new_classification, "CLASSIFICATION_EVIDENCE_CHANGED")
        _require(_snapshot(old_cursor) == old_snapshot and _snapshot(new_cursor) == new_snapshot,
                 "SNAPSHOT_CHANGED_DURING_VALIDATION")
        result.update(status="PASS", reusable=True, reason="FROZEN_QUARTER_UNCHANGED")
    except _Blocked as exc:
        result["reason"] = str(exc)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        result["reason"] = "INVALID_FROZEN_EVIDENCE"
    except Exception:
        # Drivers can include connection metadata and source text in exceptions.
        result["reason"] = "SCOPE_READ_FAILED"
    return result
