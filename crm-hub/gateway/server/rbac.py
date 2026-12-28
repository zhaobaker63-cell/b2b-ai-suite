"""
Role-Based Access Control (RBAC) definition & enforcement matrix for the CRM Data Block.

Note: Personal email/IM channels (WeChat, QQ/TIM, DingTalk, IMAP) run locally on each
user's machine via local-info-hub and are intentionally excluded from this shared CRM gateway.
"""
from typing import Any, Dict, Optional, Set, Tuple

RAG_TOOLS: Set[str] = {
    "product_kb_search",
    "product_kb_get_product",
    "product_kb_get_bundle",
    "product_kb_lookup_manual_fact",
    "product_kb_list_missing_fields",
    "product_kb_get_schema",
    "product_kb_refresh_status",
    "product_kb_resolve_media",
}

ROLE_PERMISSIONS: Dict[str, Set[str]] = {
    "ADMIN": {
        "check_environment",
        "search_customers",
        "search_products",
        "get_customer_history",
        "get_product_history",
        "get_order_details",
        "get_quote_details",
        "get_quarterly_sales_summary",
        "get_quarterly_top_customers",
        "get_quarterly_top_customers",
        "describe_dynamic_analysis",
        "run_dynamic_analysis",
        "compare_periods",
        "get_data_update_status",
        "get_purchase_orders",
        "search_suppliers",
        "get_customer_summary",
        "get_order_history",
        "get_supplier_orders",
        "search_quotes",
        "get_monthly_sales",
        "get_top_customers",
        "get_product_sales_summary",
        "get_quarterly_category_summary",
        "get_annual_comparison",
        "list_snapshots",
        *RAG_TOOLS,
    },
    "SALES": {
        "search_customers",
        "search_products",
        "get_customer_history",
        "get_product_history",
        "get_order_details",
        "get_quote_details",
        "get_quarterly_sales_summary",
        "get_quarterly_top_customers",
        "get_quarterly_top_customers",
        "describe_dynamic_analysis",
        "run_dynamic_analysis",
        "compare_periods",
        "get_customer_summary",
        "get_order_history",
        "search_quotes",
        "get_monthly_sales",
        "get_top_customers",
        "get_product_sales_summary",
        "get_quarterly_category_summary",
        "get_annual_comparison",
        *RAG_TOOLS,
    },
    "PURCHASE": {
        "search_products",
        "get_product_history",
        "get_purchase_orders",
        "search_suppliers",
        "get_supplier_orders",
        "describe_dynamic_analysis",
        "run_dynamic_analysis",
        "compare_periods",
        *RAG_TOOLS,
    },
}

ADMIN_ONLY_TOOLS = {
    "check_environment",
    "get_data_update_status",
    "list_snapshots",
}

PURCHASE_FORBIDDEN_DYNAMIC_FIELDS = {
    "sales_amount", "sales_price", "unit_price", "margin", "profit",
    "profit_margin", "customer_quote", "selling_price", "gross_profit", "revenue",
}

SALES_FORBIDDEN_DYNAMIC_FIELDS = {
    "purchase_amount", "purchase_price", "factory_amount", "factory_price",
    "cost", "supplier_price", "supplier_cost", "purchase_cost", "unit_cost",
    "supplier_id", "supplier_name",
}


def is_tool_allowed(role: str, tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    role_upper = role.upper()
    if role_upper not in ROLE_PERMISSIONS:
        return False, f"INVALID_ROLE:{role}"

    if tool_name.startswith("mail_"):
        return False, "FORBIDDEN: Personal mail tools are local-only (use local-info-hub), not served by CRM gateway."

    if tool_name in ADMIN_ONLY_TOOLS and role_upper != "ADMIN":
        return False, f"FORBIDDEN: Tool '{tool_name}' requires ADMIN privilege."

    allowed = ROLE_PERMISSIONS[role_upper]
    if tool_name not in allowed:
        if role_upper == "PURCHASE" and tool_name in ("get_quote_details", "search_quotes", "get_quarterly_sales_summary"):
            return False, f"FORBIDDEN: PURCHASE role cannot access sales quotes or commercial margin tool '{tool_name}'."
        if role_upper == "SALES" and tool_name in ("get_purchase_orders", "search_suppliers", "get_supplier_orders"):
            return False, f"FORBIDDEN: SALES role cannot access procurement tool '{tool_name}'."
        return False, f"FORBIDDEN: Role '{role_upper}' is not authorized to invoke tool '{tool_name}'."

    if tool_name in ("run_dynamic_analysis", "compare_periods") and arguments and isinstance(arguments, dict):
        req = arguments.get("request", arguments)
        if isinstance(req, dict):
            fields_to_check: Set[str] = set()
            for key in ("metrics", "dimensions", "group_by"):
                items = req.get(key)
                if isinstance(items, list):
                    fields_to_check.update(str(x).lower() for x in items)
            filters = req.get("filters")
            if isinstance(filters, list):
                for flt in filters:
                    if isinstance(flt, dict) and flt.get("field"):
                        fields_to_check.add(str(flt["field"]).lower())

            if role_upper == "PURCHASE":
                leaked = [f for f in fields_to_check if any(p in f for p in PURCHASE_FORBIDDEN_DYNAMIC_FIELDS)]
                if leaked:
                    return False, f"FORBIDDEN: PURCHASE role cannot query sales pricing/margin fields: {leaked}"
            elif role_upper == "SALES":
                leaked = [f for f in fields_to_check if any(s in f for s in SALES_FORBIDDEN_DYNAMIC_FIELDS)]
                if leaked:
                    return False, f"FORBIDDEN: SALES role cannot query procurement/cost fields: {leaked}"

    return True, "ALLOWED"


def filter_tool_list(role: str, all_tools: list) -> list:
    role_upper = role.upper()
    if role_upper not in ROLE_PERMISSIONS:
        return []
    allowed = ROLE_PERMISSIONS[role_upper]
    return [t for t in all_tools if t.get("name") in allowed]
