"""受控动态业务分析：把结构化分析计划编译为参数化只读 SQLite 查询。

本模块不接受 SQL、Python 代码、表名或列名。Agent 只能组合已审核的业务维度、指标和过滤器；
服务端负责币种/单位隔离、只读连接、执行超时、行数上限与证据回执。
"""
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from enum import Enum
from hashlib import sha256
import json
from time import monotonic
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator, model_validator

from sqlite_backend.repository import add_functions, readonly


TOOL_DESCRIBE = "describe_dynamic_analysis"
TOOL_RUN = "run_dynamic_analysis"
MAX_GROUPS = 200
MAX_FILTER_VALUES = 50
TIMEOUT_SECONDS = 5.0


class Dimension(str, Enum):
    year = "year"
    quarter = "quarter"
    month = "month"
    customer_id = "customer_id"
    customer_name = "customer_name"
    salesperson_code = "salesperson_code"
    supplier_id = "supplier_id"
    supplier_name = "supplier_name"
    product_id = "product_id"
    product_sku = "product_sku"
    product_name = "product_name"
    product_type_id = "product_type_id"
    product_type = "product_type"
    currency = "currency"
    quantity_unit = "quantity_unit"
    country = "country"
    contract_number = "contract_number"
    purchase_number = "purchase_number"
    contract_prefix = "contract_prefix"
    has_purchase_issued = "has_purchase_issued"


class Metric(str, Enum):
    line_count = "line_count"
    order_count = "order_count"
    contract_count = "contract_count"
    customer_count = "customer_count"
    supplier_count = "supplier_count"
    product_count = "product_count"
    sum_quantity = "sum_quantity"
    sum_sales_amount = "sum_sales_amount"
    sum_purchase_amount_rmb = "sum_purchase_amount_rmb"
    avg_sales_unit_price = "avg_sales_unit_price"
    avg_purchase_unit_price_rmb = "avg_purchase_unit_price_rmb"
    first_order_date = "first_order_date"
    last_order_date = "last_order_date"
    active_order_days = "active_order_days"


class FilterField(str, Enum):
    purchase_date = "purchase_date"
    contract_date = "contract_date"
    customer_id = "customer_id"
    salesperson_code = "salesperson_code"
    supplier_id = "supplier_id"
    product_id = "product_id"
    product_type_id = "product_type_id"
    product_sku = "product_sku"
    product_name = "product_name"
    currency = "currency"
    quantity_unit = "quantity_unit"
    country = "country"
    contract_number = "contract_number"
    purchase_number = "purchase_number"
    contract_prefix = "contract_prefix"
    has_purchase_issued = "has_purchase_issued"


class FilterOperator(str, Enum):
    eq = "eq"
    in_ = "in"
    gte = "gte"
    lt = "lt"
    contains = "contains"


Scalar = StrictStr | StrictInt


class AnalysisFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: FilterField
    op: FilterOperator = FilterOperator.eq
    value: Scalar | list[Scalar]

    @model_validator(mode="after")
    def validate_shape(self):
        values = self.value if isinstance(self.value, list) else [self.value]
        if not values or len(values) > MAX_FILTER_VALUES:
            raise ValueError("Filter values must contain 1..50 items")
        if self.op == FilterOperator.in_ and not isinstance(self.value, list):
            raise ValueError("The in operator requires a value list")
        if self.op != FilterOperator.in_ and isinstance(self.value, list):
            raise ValueError("Only the in operator accepts a value list")
        if self.op == FilterOperator.contains and self.field not in {
            FilterField.product_sku, FilterField.product_name,
            FilterField.contract_number, FilterField.purchase_number,
            FilterField.contract_prefix,
        }:
            raise ValueError("contains is limited to approved text dimensions")
        if self.op in {FilterOperator.gte, FilterOperator.lt} and self.field not in {FilterField.purchase_date, FilterField.contract_date}:
            raise ValueError("Range operators are limited to date fields")
        if self.field in {FilterField.purchase_date, FilterField.contract_date}:
            if any(not isinstance(item, str) for item in values):
                raise ValueError(f"{self.field.value} filters require ISO date text")
            for item in values:
                date.fromisoformat(item)
        for item in values:
            if isinstance(item, str) and (not item.strip() or len(item) > 160):
                raise ValueError("Filter text must contain 1..160 characters")
        return self


class OrderBy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    direction: Literal["asc", "desc"] = "desc"


class DynamicAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: Literal["released_customer_orders", "all_sales_contracts"] = "released_customer_orders"
    dimensions: list[Dimension] = Field(default_factory=list, max_length=6)
    metrics: list[Metric] = Field(min_length=1, max_length=10)
    filters: list[AnalysisFilter] = Field(default_factory=list, max_length=12)
    order_by: list[OrderBy] = Field(default_factory=list, max_length=3)
    limit: Annotated[int, Field(strict=True, ge=1, le=MAX_GROUPS)] = 50

    @field_validator("dimensions", "metrics")
    @classmethod
    def unique_items(cls, values):
        if len(values) != len(set(values)):
            raise ValueError("Dimensions and metrics must not repeat")
        return values

    @model_validator(mode="after")
    def validate_order(self):
        selected = {item.value for item in self.dimensions} | {item.value for item in self.metrics}
        if any(item.field not in selected for item in self.order_by):
            raise ValueError("order_by fields must be selected dimensions or metrics")
        if len({item.field for item in self.order_by}) != len(self.order_by):
            raise ValueError("order_by fields must not repeat")
        return self


CONTRACT_PREFIX_SALE_SQL = (
    "CASE "
    "WHEN json_extract(h.payload,'$.document_number') LIKE '%RT%' THEN 'RT' "
    "WHEN json_extract(h.payload,'$.document_number') LIKE '%WY%' THEN 'WY' "
    "WHEN json_extract(h.payload,'$.document_number') LIKE '%HM%' THEN 'HM' "
    "WHEN json_extract(h.payload,'$.document_number') LIKE '%RJ%' THEN 'RJ' "
    "ELSE 'OTHER' END"
)

CONTRACT_PREFIX_PURCHASE_SQL = (
    "CASE "
    "WHEN json_extract(h.payload,'$.sales_contract_number') LIKE '%RT%' THEN 'RT' "
    "WHEN json_extract(h.payload,'$.sales_contract_number') LIKE '%WY%' THEN 'WY' "
    "WHEN json_extract(h.payload,'$.sales_contract_number') LIKE '%HM%' THEN 'HM' "
    "WHEN json_extract(h.payload,'$.sales_contract_number') LIKE '%RJ%' THEN 'RJ' "
    "ELSE 'OTHER' END"
)

HAS_PURCHASE_ISSUED_SALE_SQL = (
    "CASE WHEN CAST(COALESCE(json_extract(h.payload,'$.linked_purchase_lines'),0) AS INTEGER) > 0 "
    "THEN '已下发' ELSE '未下发' END"
)

HAS_PURCHASE_ISSUED_PURCHASE_SQL = "'已下发'"

QUANTITY = "json_extract(h.payload,'$.quantity')"
SALES_AMOUNT_RELEASED = "json_extract(h.payload,'$.allocated_sales_amount')"
SALES_AMOUNT_CONTRACT = "json_extract(h.payload,'$.original_sales_amount')"
PURCHASE_AMOUNT = "json_extract(h.payload,'$.purchase_line_amount_raw')"

FIELD_SEMANTICS = {
    "sum_quantity": "产品数量；自动按 quantity_unit 分组，不跨单位相加",
    "sum_sales_amount": "外销金额（全量签约或已下发采购金额）；自动按 currency 分组",
    "sum_purchase_amount_rmb": "CRM 历史采购行金额，按当前已核实口径作为人民币金额",
    "avg_sales_unit_price": "sum_sales_amount / sum_quantity；自动按 currency 和 quantity_unit 分组",
    "avg_purchase_unit_price_rmb": "sum_purchase_amount_rmb / sum_quantity；自动按 quantity_unit 分组",
    "salesperson_code": "客户档案 operator_code_raw；是账号代码，不是自然人姓名",
    "contract_prefix": "合同编号前缀识别的业务主体（RT/WY/HM/RJ/OTHER）",
    "has_purchase_issued": "外销合同是否已下发工厂采购订单（已下发 / 未下发）",
    "contract_date": "外销合同签订日期（SignDate / signed_at）",
}


def _get_sql_mappings(dataset: str):
    is_contract = dataset == "all_sales_contracts"
    dim = {
        Dimension.year: "substr(h.document_date,1,4)",
        Dimension.quarter: "('Q' || ((CAST(substr(h.document_date,6,2) AS INTEGER)-1)/3+1))",
        Dimension.month: "substr(h.document_date,1,7)",
        Dimension.customer_id: "h.customer_id",
        Dimension.customer_name: "json_extract(h.payload,'$.customer_name')",
        Dimension.salesperson_code: "profile.operator_code_raw",
        Dimension.supplier_id: "h.supplier_id",
        Dimension.supplier_name: "json_extract(h.payload,'$.purchase_supplier_name')",
        Dimension.product_id: "h.product_id",
        Dimension.product_sku: "COALESCE(json_extract(h.payload,'$.product.master_sku'),json_extract(h.payload,'$.product.document_sku'))",
        Dimension.product_name: "json_extract(h.payload,'$.document_product_name')",
        Dimension.product_type_id: "h.product_type_id",
        Dimension.product_type: "json_extract(h.payload,'$.product.product_type')",
        Dimension.currency: "COALESCE(json_extract(h.payload,'$.sales_currency'),json_extract(h.payload,'$.currency'))" if is_contract else "json_extract(h.payload,'$.currency')",
        Dimension.quantity_unit: "json_extract(h.payload,'$.quantity_unit')",
        Dimension.country: "profile.country",
        Dimension.contract_number: "json_extract(h.payload,'$.document_number')" if is_contract else "json_extract(h.payload,'$.sales_contract_number')",
        Dimension.purchase_number: "NULL" if is_contract else "json_extract(h.payload,'$.document_number')",
        Dimension.contract_prefix: CONTRACT_PREFIX_SALE_SQL if is_contract else CONTRACT_PREFIX_PURCHASE_SQL,
        Dimension.has_purchase_issued: HAS_PURCHASE_ISSUED_SALE_SQL if is_contract else HAS_PURCHASE_ISSUED_PURCHASE_SQL,
    }
    filt = {
        FilterField.purchase_date: "h.document_date",
        FilterField.contract_date: "h.document_date",
        FilterField.customer_id: "h.customer_id",
        FilterField.salesperson_code: "profile.operator_code_raw",
        FilterField.supplier_id: "h.supplier_id",
        FilterField.product_id: "h.product_id",
        FilterField.product_type_id: "h.product_type_id",
        FilterField.product_sku: dim[Dimension.product_sku],
        FilterField.product_name: dim[Dimension.product_name],
        FilterField.currency: dim[Dimension.currency],
        FilterField.quantity_unit: dim[Dimension.quantity_unit],
        FilterField.country: "profile.country",
        FilterField.contract_number: dim[Dimension.contract_number],
        FilterField.purchase_number: dim[Dimension.purchase_number],
        FilterField.contract_prefix: dim[Dimension.contract_prefix],
        FilterField.has_purchase_issued: dim[Dimension.has_purchase_issued],
    }
    sales_amt = SALES_AMOUNT_CONTRACT if is_contract else SALES_AMOUNT_RELEASED
    met = {
        Metric.line_count: "COUNT(*)",
        Metric.order_count: "COUNT(DISTINCT h.document_id)",
        Metric.contract_count: "COUNT(DISTINCT h.document_id)" if is_contract else "COUNT(DISTINCT h.sales_contract_id)",
        Metric.customer_count: "COUNT(DISTINCT h.customer_id)",
        Metric.supplier_count: "COUNT(DISTINCT h.supplier_id)",
        Metric.product_count: "COUNT(DISTINCT h.product_id)",
        Metric.sum_quantity: f"decimal_sum({QUANTITY})",
        Metric.sum_sales_amount: f"decimal_sum({sales_amt})",
        Metric.sum_purchase_amount_rmb: "NULL" if is_contract else f"decimal_sum({PURCHASE_AMOUNT})",
        Metric.avg_sales_unit_price: f"decimal_divide(decimal_sum({sales_amt}),decimal_sum({QUANTITY}))",
        Metric.avg_purchase_unit_price_rmb: "NULL" if is_contract else f"decimal_divide(decimal_sum({PURCHASE_AMOUNT}),decimal_sum({QUANTITY}))",
        Metric.first_order_date: "MIN(h.document_date)",
        Metric.last_order_date: "MAX(h.document_date)",
        Metric.active_order_days: "COUNT(DISTINCT h.document_date)",
    }
    return dim, filt, met


def _decimal_divide(numerator, denominator):
    if numerator is None or denominator is None:
        return None
    try:
        with localcontext() as context:
            context.prec = 38
            divisor = Decimal(str(denominator))
            if divisor == 0:
                return None
            return format(Decimal(str(numerator)) / divisor, "f")
    except (InvalidOperation, ValueError):
        return None


def _effective_dimensions(request: DynamicAnalysisRequest):
    dimensions = list(request.dimensions)
    auto = []

    def ensure(item):
        if item not in dimensions:
            dimensions.append(item)
            auto.append(item.value)

    metrics = set(request.metrics)
    if metrics & {Metric.sum_quantity, Metric.avg_sales_unit_price, Metric.avg_purchase_unit_price_rmb}:
        ensure(Dimension.quantity_unit)
    if metrics & {Metric.sum_sales_amount, Metric.avg_sales_unit_price}:
        ensure(Dimension.currency)
    return dimensions, auto


def _compile_filter(item: AnalysisFilter, params: list, filter_sql: dict):
    expression = filter_sql[item.field]
    values = item.value if isinstance(item.value, list) else [item.value]
    if item.op == FilterOperator.eq:
        params.append(values[0])
        return f"{expression}=?"
    if item.op == FilterOperator.in_:
        params.extend(values)
        return f"{expression} IN ({','.join('?' for _ in values)})"
    if item.op == FilterOperator.gte:
        params.append(values[0])
        return f"{expression}>=?"
    if item.op == FilterOperator.lt:
        params.append(values[0])
        return f"{expression}<?"
    if item.op == FilterOperator.contains:
        params.append(values[0])
        return f"instr(COALESCE({expression},''),?)>0"
    raise ValueError("Unsupported filter operator")


def compile_plan(request: DynamicAnalysisRequest):
    dim_sql, filt_sql, met_sql = _get_sql_mappings(request.dataset)
    dimensions, auto = _effective_dimensions(request)
    selected = [f"{dim_sql[item]} AS {item.value}" for item in dimensions]
    selected += [f"{met_sql[item]} AS {item.value}" for item in request.metrics]
    params = []
    if request.dataset == "all_sales_contracts":
        predicates = ["h.kind='sale'"]
    else:
        predicates = ["h.kind='purchase'", "h.released=1"]
    predicates += [_compile_filter(item, params, filt_sql) for item in request.filters]
    group = ",".join(dim_sql[item] for item in dimensions)
    allowed_order = {item.value for item in dimensions} | {item.value for item in request.metrics}
    order = []
    for item in request.order_by:
        if item.field not in allowed_order:
            raise ValueError("Invalid order field")
        order.append(f"{item.field} {item.direction.upper()}")
    if not order:
        order = [f"{request.metrics[0].value} DESC"]
    query = (
        "SELECT " + ",".join(selected) + " FROM business_history h "
        "LEFT JOIN get_customer_business_profile profile ON profile.customer_key=h.customer_id "
        "WHERE " + " AND ".join(predicates)
        + (" GROUP BY " + group if group else "")
        + " ORDER BY " + ",".join(order) + " LIMIT ?"
    )
    params.append(request.limit + 1)
    canonical = request.model_dump(mode="json")
    digest = sha256(json.dumps({"request": canonical, "query": query}, ensure_ascii=False,
                               sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return query, params, dimensions, auto, digest


def describe_contract():
    return {
        "workspace_version": "1.1.0",
        "execution_model": "structured_plan_to_parameterized_readonly_sql",
        "datasets": {
            "released_customer_orders": {
                "definition": "CRM 历史快照中已下发采购、且已核实关联到客户外销合同的采购行",
                "date_basis": "purchase_order_date",
            },
            "all_sales_contracts": {
                "definition": "CRM 历史外销签约全量合同行（基于 Contract_Info/Contract_Product_Info），支持按签约日期、下发采购状态和经营主体透视",
                "date_basis": "sales_contract_signed_date",
            }
        },
        "dimensions": [item.value for item in Dimension],
        "metrics": [item.value for item in Metric],
        "filter_fields": [item.value for item in FilterField],
        "filter_operators": [item.value for item in FilterOperator],
        "field_semantics": FIELD_SEMANTICS,
        "guards": {
            "accepts_sql": False,
            "accepts_python": False,
            "read_only": True,
            "timeout_seconds": TIMEOUT_SECONDS,
            "max_groups": MAX_GROUPS,
            "currency_unit_auto_partition": True,
        },
    }


def execute_plan(service, request: DynamicAnalysisRequest):
    repository = service.executor
    if not hasattr(repository, "path") or not getattr(repository, "descriptor", {}).get("history"):
        raise ValueError("Dynamic analysis requires the audited SQLite history snapshot")
    if repository.identity() != repository.stamp:
        raise ValueError("Pinned SQLite artifact changed")
    query, params, dimensions, auto, plan_hash = compile_plan(request)
    deadline = monotonic() + TIMEOUT_SECONDS
    with readonly(repository.path) as db:
        add_functions(db, repository.metadata)
        db.create_function("decimal_divide", 2, _decimal_divide, deterministic=True)
        db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        cursor = db.execute(query, params)
        raw = cursor.fetchmany(request.limit + 1)
        fields = [item[0] for item in cursor.description]
    if repository.identity() != repository.stamp or monotonic() > deadline:
        raise RuntimeError("Dynamic analysis did not complete safely")
    has_more = len(raw) > request.limit
    rows = [dict(zip(fields, row)) for row in raw[:request.limit]]
    sources = {
        "business_history": ["kind", "released", "line_id", "document_id", "document_date", "customer_id",
                             "supplier_id", "sales_contract_id", "product_id", "product_type_id", "payload"],
        "get_customer_business_profile": ["customer_key", "country", "operator_code_raw"],
    }
    repository.audit.append({
        "tool": TOOL_RUN,
        "sources": sources,
        "returned_sql_rows": len(rows),
        "source_record_count": None,
        "source_count_scope": "dynamic grouped result",
        "duplicate_count": None,
        "limit_reached": has_more,
        "evidence_ref": repository.descriptor["history_evidence_path"],
        "plan_hash": plan_hash,
    })
    is_contract = request.dataset == "all_sales_contracts"
    return {
        "status": "OK",
        "dataset": request.dataset,
        "rows": rows,
        "returned_groups": len(rows),
        "zero_hit": len(rows) == 0,
        "has_more_groups": has_more,
        "dimensions": [item.value for item in dimensions],
        "metrics": [item.value for item in request.metrics],
        "auto_added_dimensions": auto,
        "plan_hash": plan_hash,
        "date_basis": "sales_contract_signed_date" if is_contract else "purchase_order_date",
        "semantics": {item.value: FIELD_SEMANTICS[item.value] for item in [*dimensions, *request.metrics]
                      if item.value in FIELD_SEMANTICS},
        "notes": [
            f"结果仅来自当前固定 SQLite 快照的{'外销签约全量数据' if is_contract else '已下发采购行'}。",
            "币种和数量单位由服务端自动隔离；空值表示未知，不表示零。",
            "plan_hash 可用于确认同一快照上的分析计划未改变；服务不返回内部 SQL。",
        ],
    }


def register(registry, service):
    @registry.tool()
    def describe_dynamic_analysis() -> dict:
        """返回动态分析工作台可组合的审核维度、指标、过滤器、业务口径与安全边界；不读取业务明细。"""
        return describe_contract()

    @registry.tool()
    def run_dynamic_analysis(request: DynamicAnalysisRequest) -> dict:
        """执行动态结构化分析计划。仅接受审核维度、指标和参数化过滤器，不接受 SQL/Python。实际订单限定为已下发采购；币种与数量单位自动隔离；最多返回 200 个分组，并附快照凭证与 plan_hash。"""
        return execute_plan(service, request)


def register_if_available(registry, service):
    if any(snapshot.get("history") for snapshot in service.catalog.published_snapshots()):
        register(registry, service)
