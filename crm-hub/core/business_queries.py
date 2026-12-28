"""Verified document queries. Unconfirmed sales/factory mappings stay disabled."""
import json
from datetime import date
from enum import Enum
from typing import Annotated, Any

from pydantic import Field

DOCUMENT_TOOLS = {
    "get_database_status", "list_business_tables", "get_customer_contracts_in_year",
    "get_contract_details", "get_quote_details", "get_customer_contract_items",
    "find_product_specifications", "get_purchase_orders", "get_purchase_order_details",
}
LIMIT = Annotated[int, Field(strict=True, ge=1, le=50)]
YEAR = Annotated[int, Field(strict=True, ge=2000, le=2100)]
SEARCH = Annotated[str, Field(min_length=1, max_length=100)]
ID_VALUE = Annotated[int, Field(strict=True, ge=1, le=2147483647)] | Annotated[str, Field(strict=True, min_length=1, max_length=100)]


class Family(str, Enum):
    all = "all"
    customer = "customer"
    quotation = "quotation"
    contract = "contract"
    product = "product"
    procurement = "procurement"
    shipping = "shipping"


def window(year):
    if type(year) is not int or not 2000 <= year <= 2100:
        raise ValueError("year must be 2000..2100")
    return date(year, 1, 1).isoformat(), date(year + 1, 1, 1).isoformat()


def register_documents(app, read, resolve, annotations=None, evidence_loader=None):
    def evidence():
        if evidence_loader:
            return evidence_loader()
        from localdb import ROOT
        return json.loads((ROOT / "private/analysis/v02-runtime-evidence.json").read_text(encoding="utf-8"))
    def result(tool, params, limit, scope):
        rows = read(tool, params, limit)
        audit = evidence()
        return {"status": "OK", "scope": scope, "rows": rows,
                "returned": len(rows), "zero_hit": len(rows) == 0,
                "limit": limit, "limit_reached": len(rows) == limit,
                "sources": audit["sources"][tool],
                "notes": ["数量、单位、币种编码及金额保留源字段口径；未换汇或推算收入。",
                          "实际订单按采购下达定义；合同原始值与工厂采购金额独立。"],
                "sales_order_source": "procurement_release", "factory_allocation": "purchase_supplier_user_confirmed"}

    @app.tool(annotations=annotations)
    def get_database_status() -> dict[str, Any]:
        """检查固定本地副本、专用只读身份及已验证功能；不接受服务器或SQL参数。"""
        row = read("get_database_status", [], 1)[0]
        return {"status": "OK", **row, "mode": "real",
                "full_history_queries": "ENABLED_ACTIVE_SNAPSHOT",
                "verified_fixed_analytics": {"approved_periods": ["2026Q3"], "scope": "reviewed primary-category classification"},
                "dynamic_analysis": "ENABLED_FULL_HISTORY_RELEASED_ORDERS",
                "factory_allocation": "PURCHASE_SUPPLIER_USER_CONFIRMED", "unverified_master_product_join": "BLOCKED"}

    @app.tool(annotations=annotations)
    def list_business_tables(family: Family = Family.all, limit: LIMIT = 20,
                             offset: Annotated[int, Field(strict=True, ge=0, le=2000)] = 0) -> dict[str, Any]:
        """已审核业务表目录及固定只读快照行数。不是任意表查询接口。"""
        read("get_database_status", [], 1)
        data = evidence()
        tables = [t for t in data["business_tables"] if family == Family.all or t["family"] == family.value]
        return {"status": "OK", "total": len(tables), "tables": tables[offset:offset + limit],
                "row_count_scope": "immutable audited snapshot, not live sales count"}

    @app.tool(annotations=annotations)
    def get_customer_contracts_in_year(customer_id: ID_VALUE, year: YEAR, limit: LIMIT = 20) -> dict[str, Any]:
        """按签订日期查询客户外销合同快照及原始金额；不表示实际销售订单或确认收入。"""
        begin, end = window(year)
        return result("get_customer_contracts_in_year", [resolve("customer", customer_id), begin, end], limit, "export_contracts")

    @app.tool(annotations=annotations)
    def get_contract_details(contract_id: ID_VALUE, limit: LIMIT = 20) -> dict[str, Any]:
        """合同产品、规格文本、数量和价格快照。接受真实ID或兼容别名，不跨接未验证产品主档。"""
        return result("get_contract_details", [resolve("contract", contract_id)], limit, "contract_line_snapshot")

    @app.tool(annotations=annotations)
    def get_quote_details(quote_id: ID_VALUE, limit: LIMIT = 20) -> dict[str, Any]:
        """报价产品及规格、数量、价格快照，不推断报价到成交的转换。"""
        return result("get_quote_details", [resolve("quote", quote_id)], limit, "quotation_line_snapshot")

    @app.tool(annotations=annotations)
    def get_customer_contract_items(customer_id: ID_VALUE, year: YEAR, limit: LIMIT = 20) -> dict[str, Any]:
        """客户某年签约产品及规格快照；不据此认定实际购买、交付或收款。"""
        begin, end = window(year)
        return result("get_customer_contract_items", [resolve("customer", customer_id), begin, end], limit, "contracted_items_not_proven_purchases")

    @app.tool(annotations=annotations)
    def find_product_specifications(specification: SEARCH, limit: LIMIT = 20) -> dict[str, Any]:
        """独立查询规格主表；不推断规格与合同/订单产品的未验证关联。"""
        term = specification.strip()
        if not term:
            raise ValueError("Invalid specification search")
        return result("find_product_specifications", [term, term], limit, "specification_master_only")

    @app.tool(annotations=annotations)
    def get_purchase_orders(counterparty_id: ID_VALUE, year: YEAR, limit: LIMIT = 20) -> dict[str, Any]:
        """按对方主体别名及签订日期查询采购合同；主体不自动认定为生产工厂。"""
        begin, end = window(year)
        return result("get_purchase_orders", [resolve("customer", counterparty_id), begin, end], limit, "purchase_contracts_not_sales")

    @app.tool(annotations=annotations)
    def get_purchase_order_details(purchase_id: ID_VALUE, limit: LIMIT = 20) -> dict[str, Any]:
        """采购合同明细快照及原始金额；不表示工厂分配金额。"""
        return result("get_purchase_order_details", [resolve("purchase", purchase_id)], limit, "purchase_line_snapshot_not_factory_allocation")



ANALYTIC_TOOLS = {
    "get_quarterly_top_customers", "get_customer_category_orders",
    "get_customer_factory_distribution", "get_customer_business_profile", "get_category_factory_summary",
}
Year = Annotated[int, Field(strict=True, ge=2000, le=2100)]
Quarter = Annotated[int, Field(strict=True, ge=1, le=4)]
Top = Annotated[int, Field(strict=True, ge=1, le=10)]
Page = Annotated[int, Field(strict=True, ge=1, le=50)]
Offset = Annotated[int, Field(strict=True, ge=0, le=2000)]


def quarter_window(year, quarter):
    begin = date(year, (quarter - 1) * 3 + 1, 1)
    end = date(year + 1, 1, 1) if quarter == 4 else date(year, quarter * 3 + 1, 1)
    return begin.isoformat(), end.isoformat()


def register_analytics(app, read_rows, resolve_customer, annotations=None):
    from quarterly_analysis import summary,factory_distribution,customer_orders

    @app.tool(annotations=annotations)
    def get_quarterly_top_customers(year: Year = 2026, quarter: Quarter = 3, limit: Top = 10) -> dict[str, Any]:
        """按采购下达日期查示例品类实际订单客户TOP10；USD/EUR/CNY分别排名，销售额按已下发份额计算。已验收2026Q3。"""
        return summary(read_rows,*quarter_window(year,quarter),limit)

    @app.tool(annotations=annotations)
    def get_customer_category_orders(customer_id: ID_VALUE, year: Year = 2026, quarter: Quarter = 3, limit: Page=50, offset: Offset=0) -> dict[str, Any]:
        """客户示例品类实际采购下发明细及对应客户订单、产品、数量、销售份额和工厂采购金额。此工具按已验收的 2026Q3 口径查询，其他期间使用 query_business_history。"""
        return customer_orders(read_rows,resolve_customer(customer_id),*quarter_window(year,quarter),limit,offset)

    @app.tool(annotations=annotations)
    def get_customer_factory_distribution(customer_id: ID_VALUE, year: Year = 2026, quarter: Quarter = 3) -> dict[str, Any]:
        """客户示例品类订单工厂TOP3：采购金额人民币独立统计，显示采购单数、原单位数量及客户采购额占比。"""
        return factory_distribution(read_rows,resolve_customer(customer_id),*quarter_window(year,quarter))

    @app.tool(annotations=annotations)
    def get_customer_business_profile(customer_id: ID_VALUE) -> list[dict]:
        """客户公司业务摘要，不返回联系人、电话、邮箱、地址或认证信息。"""
        rows = read_rows("get_customer_business_profile", [resolve_customer(customer_id)], 1)
        for row in rows:
            row["customer_type_semantics"] = "unconfirmed"
            row["responsible_salesperson"] = None
        return rows

    @app.tool(annotations=annotations)
    def get_category_factory_summary(year: Year = 2026, quarter: Quarter = 3) -> dict[str, Any]:
        """各币种示例品类TOP10客户与其工厂TOP3汇总，客户销售额与工厂采购额分开统计。"""
        begin,end=quarter_window(year,quarter)
        ranks=summary(read_rows,begin,end)
        customers={r['customer_id'] for values in ranks['rankings'].values() for r in values}
        return {'status':'OK','zero_hit':ranks.get('zero_hit',False),'rankings':ranks,
            'factory_distributions':[factory_distribution(read_rows,c,begin,end) for c in sorted(customers)]}
