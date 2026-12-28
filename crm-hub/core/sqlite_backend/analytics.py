"""Offline views over the approved procurement-release line projection."""
from decimal import Decimal, localcontext


ORDERS = "released_category_lines"
SUMMARY = "get_quarterly_top_customers"
FACTORIES = "get_customer_factory_distribution"
HISTORY = "get_customer_category_orders"
FILTER = "purchase_date>=? AND purchase_date<?"

HISTORY_FIELDS = (
    "purchase_id,purchase_number,purchase_date,factory_id,factory_name,"
    "purchase_line_id,contract_id,contract_number,contract_line_id,customer_id,"
    "customer_name,currency,product_name,specification,quantity,quantity_unit,"
    "original_sales_quantity,original_sales_standard_quantity,released_standard_quantity,"
    "sales_unit_price_original,original_sales_line_amount,sales_amount,"
    "purchase_unit_price_rmb,purchase_amount_rmb"
)

QUERIES = {
    SUMMARY: f"""SELECT customer_id,customer_name,country,business_type,customer_created_at,
        currency,quantity_unit, decimal_sum(quantity) quantity,decimal_sum(sales_amount) sales_amount,
        decimal_sum(purchase_amount_rmb) purchase_amount_rmb,COUNT(*) line_count,
        group_concat(purchase_id) purchase_ids,group_concat(contract_id) contract_ids
        FROM {ORDERS} WHERE {FILTER}
        GROUP BY customer_id,customer_name,country,business_type,customer_created_at,currency,quantity_unit
        ORDER BY currency,customer_id,quantity_unit""",
    FACTORIES: f"""SELECT customer_id,customer_name,factory_id,factory_name,quantity_unit,
        decimal_sum(quantity) quantity,decimal_sum(purchase_amount_rmb) purchase_amount_rmb,
        COUNT(*) line_count,group_concat(purchase_id) purchase_ids,group_concat(contract_id) contract_ids
        FROM {ORDERS} WHERE {FILTER} AND customer_id=?
        GROUP BY customer_id,customer_name,factory_id,factory_name,quantity_unit
        ORDER BY factory_id,quantity_unit""",
    HISTORY: f"""SELECT {HISTORY_FIELDS},COUNT(*) OVER() total_rows FROM {ORDERS}
        WHERE {FILTER} AND customer_id=? ORDER BY purchase_id,purchase_line_id LIMIT ?,?""",
}


class DecimalSum:
    def __init__(self):
        self.total = None

    def step(self, value):
        if value is not None:
            with localcontext() as context:
                context.prec = 50
                self.total = (self.total or Decimal(0)) + Decimal(str(value))

    def finalize(self):
        return None if self.total is None else format(self.total, "f")
