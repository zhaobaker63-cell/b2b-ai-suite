"""
Role-Based Access Control (RBAC) definition & enforcement matrix for the CRM Data Block.
Aligned strictly with config/crm_mcp_schema.json (24 tools) and config/rag_mcp_schema.json (2 tools).

Note: Personal email/IM channels (WeChat, QQ/TIM, DingTalk, IMAP) run locally on each
user's machine via local-info-hub and are intentionally excluded from this shared CRM gateway.
"""
from typing import Any, Dict, Optional, Set, Tuple

RAG_TOOLS: Set[str] = {
    "search_products",
    "get_product_knowledge",
}

ADMIN_ONLY_TOOLS: Set[str] = {
    "get_database_status",
    "list_business_tables",
    # Exposes both sales share and factory procurement cost in one record
    "get_customer_category_orders",
}

SHARED_TOOLS: Set[str] = {
    "find_product",
    "find_product_specifications",
    "describe_dynamic_analysis",
    "run_dynamic_analysis",
    "query_business_history",
}

SALES_TOOLS: Set[str] = {
    "find_customer",
    "get_customer_business_profile",
    "get_customer_profile",
    "get_customer_overview",
    "get_customer_quotes",
    "get_quote_details",
    "get_customer_contracts",
    "get_customer_contracts_in_year",
    "get_contract_details",
    "get_customer_contract_items",
    "get_customer_products",
    "get_quarterly_top_customers",
}

PURCHASE_TOOLS: Set[str] = {
    "get_purchase_orders",
    "get_purchase_order_details",
    "get_customer_factory_distribution",
    "get_category_factory_summary",
}

ROLE_PERMISSIONS: Dict[str, Set[str]] = {
    "ADMIN": RAG_TOOLS | ADMIN_ONLY_TOOLS | SHARED_TOOLS | SALES_TOOLS | PURCHASE_TOOLS,
    "SALES": RAG_TOOLS | SHARED_TOOLS | SALES_TOOLS,
    "PURCHASE": RAG_TOOLS | SHARED_TOOLS | PURCHASE_TOOLS,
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
        if role_upper == "PURCHASE" and tool_name in SALES_TOOLS:
            return False, f"FORBIDDEN: PURCHASE role cannot access sales/quotation tool '{tool_name}'."
        if role_upper == "SALES" and tool_name in PURCHASE_TOOLS:
            return False, f"FORBIDDEN: SALES role cannot access procurement/factory tool '{tool_name}'."
        return False, f"FORBIDDEN: Role '{role_upper}' is not authorized to invoke tool '{tool_name}'."

    if tool_name == "query_business_history" and arguments and isinstance(arguments, dict):
        domain = str(arguments.get("domain", arguments.get("record_type", ""))).lower()
        if role_upper == "PURCHASE" and domain in ("sales", "sale", "quote", "quotation", "contract"):
            return False, f"FORBIDDEN: PURCHASE role cannot query '{domain}' history domain."
        if role_upper == "SALES" and domain in ("purchase", "procurement", "factory") and not arguments.get("released_only"):
            return False, f"FORBIDDEN: SALES role cannot query raw procurement history domain '{domain}'."

    if tool_name == "run_dynamic_analysis" and arguments and isinstance(arguments, dict):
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
