"""Actual, versioned source mapping and lossless value normalization.

The original contract module stores the customer sales source. An issued purchase
line is the actual-order event; these concepts must not be substituted for one another.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

MAPPING_VERSION = "1.0.0"
SOURCE_MAPPING = {
    "customer": {"table": "csidbo.Cust_Info", "key": "ID", "fields": {
        "customer_id": "ID", "customer_name": "CustName", "country": "Country",
        "business_type": "BussType", "customer_created_at": "CreateDate"}},
    "sales_source": {"table": "csidbo.Contract_Info", "key": "ID", "fields": {
        "contract_id": "ID", "contract_number": "ContractNo", "customer_id": "CustID",
        "sales_currency_id": "MoneyKindID", "contract_date": "SignDate", "source_status": "Status"}},
    "sales_line": {"table": "csidbo.Contract_Product_Info", "key": "ContractProductID", "fields": {
        "contract_line_id": "ContractProductID", "contract_id": "ContractID", "product_id": "ProductID",
        "spec_id": "SpecID", "product_name": "GoodsCName", "product_name_en": "GoodsEName",
        "product_description": "GoodsCDesc", "specification": "GoodsSpec",
        "original_sales_quantity": "GoodsNum", "sales_quantity_unit": "GoodsUnit"}},
    "sales_price": {"table": "csidbo.Contract_Product_InfoEx", "key": "ContractProductID", "fields": {
        "contract_line_id": "ContractProductID", "original_sales_line_amount": "FCTotalPrice",
        "sales_unit_price_original": "FCUnitPrice", "original_sales_standard_quantity": "StdNum",
        "sales_standard_unit": "StdUnit", "sales_standard_rate": "UnitRate"}},
    "actual_order": {"table": "csidbo.Stock_Info", "key": "ID", "fields": {
        "purchase_id": "ID", "purchase_number": "StockNo", "purchase_date": "SignDate",
        "factory_id": "CustID", "purchase_header_amount_rmb": "TotalPrice",
        "purchase_status": "Status", "stock_type": "StockType"}},
    "execution": {"table": "csidbo.Stock_InfoBase", "key": "StockID", "fields": {
        "purchase_id": "StockID", "approval_status": "ApproveStatus", "execution_status": "ExecStatus"}},
    "actual_order_line": {"table": "csidbo.Stock_Product_Info", "key": "StockProductID", "fields": {
        "purchase_line_id": "StockProductID", "purchase_id": "StockID", "product_id": "ProductID",
        "spec_id": "SpecID", "product_name": "GoodsCName", "product_name_en": "GoodsEName",
        "specification": "GoodsSpec", "quantity": "GoodsNum", "quantity_unit": "GoodsUnit"}},
    "customer_factory_allocation": {"table": "csidbo.Stock_Product_InfoBase", "key": "StockProductID", "fields": {
        "purchase_line_id": "StockProductID", "contract_id": "ContractID", "contract_line_id": "ContractProductID",
        "source_type": "ContractType", "line_factory_id": "SupplyerID", "purchase_amount_rmb": "TotalPrice",
        "purchase_unit_price_rmb": "UnitPrice", "released_standard_quantity": "StdNum",
        "released_standard_unit": "StdUnit", "released_standard_rate": "UnitRate",
        "parts_plan_id": "PartsInfoPlanID", "line_type": "TypeID"}},
    "factory": {"table": "csidbo.Cust_Info", "key": "ID", "fields": {"factory_id": "ID", "factory_name": "CustName"}},
    "currency": {"table": "csidbo.Dict_Currency", "key": "ID", "fields": {"currency_id": "ID", "currency": "EMoneyName"}},
}

BUSINESS_MEANINGS = {
    "sales_source": "Customer-side contract/sales trace; its complete header is not a quarter's actual-order sales amount.",
    "actual_order": "Issued procurement header; its date defines the actual-order reporting period.",
    "customer_factory_allocation": "Procurement line carries its own source sales line, customer attribution and RMB procurement amount.",
    "sales_amount": "Original foreign-currency sales-line total times released standard quantity divided by original standard quantity.",
    "purchase_amount_rmb": "Original procurement-line TotalPrice, RMB; never duplicate a full multi-customer procurement header.",
    "quantity_unit": "Keep raw unit; blank remains unspecified. Do not combine unlike units.",
}


def normalize_decimal(value: Any, *, allow_none: bool = True) -> Decimal | None:
    if value is None or value == "":
        if allow_none:
            return None
        raise ValueError("Required numeric value missing")
    if isinstance(value, bool):
        raise ValueError("Boolean is not a numeric business value")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid numeric business value") from exc
    if not result.is_finite():
        raise ValueError("Finite numeric business value required")
    return result


def normalize_currency(value: Any) -> str | None:
    if value is None or not str(value).strip():
        return None
    result = str(value).strip().upper()
    return "CNY" if result == "RMB" else result


def normalize_date(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return datetime.fromisoformat(str(value)).isoformat()


def normalize_record(entity: str, source: Mapping[str, Any]) -> dict[str, Any]:
    """Map source fields without filling missing values or looking up unrelated records."""
    if entity not in SOURCE_MAPPING:
        raise ValueError("Unknown mapping entity")
    result = {key: source.get(field) for key, field in SOURCE_MAPPING[entity]["fields"].items()}
    for key, value in result.items():
        if key == "currency":
            result[key] = normalize_currency(value)
        elif key.endswith("_date") or key.endswith("_at"):
            result[key] = normalize_date(value)
        elif any(term in key for term in ("quantity", "amount", "price", "rate")) and not key.endswith("_unit"):
            result[key] = normalize_decimal(value)
    return result


def normalize_query_record(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize reviewed SQL aliases without adding fields or filling missing values.

    The immutable private SQL bundle supplies the field mapping. Currency IDs
    stay IDs; source units stay unchanged. Financial values retain Decimal precision.
    """
    result = dict(row)
    numeric = {"quantity", "sales_amount", "purchase_amount_rmb", "original_sales_quantity",
               "original_sales_standard_quantity", "released_standard_quantity",
               "sales_unit_price_original", "original_sales_line_amount", "purchase_unit_price_rmb"}
    for key, value in row.items():
        if isinstance(value, (date, datetime)):
            result[key] = normalize_date(value)
        elif key == "currency" and isinstance(value, str):
            result[key] = normalize_currency(value)
        elif key in numeric:
            result[key] = normalize_decimal(value)
    return result
