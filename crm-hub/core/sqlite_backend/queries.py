"""Reviewed document projections and their SQLite parameterized queries."""

from dataclasses import dataclass
import ctypes
import re


@dataclass(frozen=True)
class Plan:
    source: str | None
    params: tuple
    query: str
    indexes: tuple = ()
    unique_indexes: tuple = ()


def _source(registry, tool, predicate, *, extra=None, grouped=False):
    """Lift a known predicate from its pinned, reviewed SQL Server template.

    The importer has already checked the bundle and source identity. Keep the
    exact source joins, SELECT aliases and group expressions. Refuse an unknown
    shape rather than treating a future template as automatically reviewed.
    """
    if registry is None:
        return None
    from query_policy import select_sql

    sql = re.sub(r"\s+", " ", select_sql(registry, tool)).strip()
    sql, top_count = re.subn(r"^SELECT TOP\s*\((?:50|1)\) ", "SELECT ", sql)
    before, marker, after = sql.rpartition(" WHERE " + predicate)
    if top_count != 1 or not marker or not re.fullmatch(r"(?: GROUP BY [\w.,]+)?(?: ORDER BY [\w., ]+)?", after):
        raise ValueError(f"Unsupported pinned document projection: {tool}")
    if not grouped and after.startswith(" GROUP BY "):
        raise ValueError(f"Unexpected pinned document grouping: {tool}")
    if extra:
        # The first FROM may be a correlated line-count subquery. Insert the
        # reviewed key at the start of the outer SELECT list instead.
        before = "SELECT " + extra + "," + before.removeprefix("SELECT ")
    if grouped:
        group_by, _, _ = after.partition(" ORDER BY ")
        if not group_by.startswith(" GROUP BY ") or extra != "h.CustID _party_id":
            raise ValueError(f"Unsupported pinned document grouping: {tool}")
        before += group_by + ",h.CustID"
    if "?" in before:
        raise ValueError(f"Unexpected remaining parameters in source projection: {tool}")
    return before


def document_plans(registry=None):
    """Daily queries require only the local projections and no source driver."""
    plans = {}

    def add(tool, predicate, where, order, unique, *, extra=None, grouped=False, indexes=()):
        plans[tool] = Plan(
            _source(registry, tool, predicate, extra=extra, grouped=grouped),
            (),
            f"SELECT * FROM {tool} WHERE {where} ORDER BY {order}",
            indexes=indexes,
            unique_indexes=(unique,),
        )

    add("find_customer", "CHARINDEX(?,CustName)>0 OR CustNo=?",
        "crm_contains(company_name, ?) OR crm_text_equal(_lookup_code, ?)",
        "customer_key", ("customer_key",), extra="CustNo _lookup_code")
    add("find_product", "CHARINDEX(?,GoodsCName)>0 OR GoodsCode=?",
        "crm_contains(product_name, ?) OR crm_text_equal(product_code, ?)",
        "product_key", ("product_key",))
    add("find_product_specifications", "CHARINDEX(?,GoodsSpec)>0 OR SKUCode=?",
        "crm_contains(specification, ?) OR crm_text_equal(sku_key, ?)",
        "specification_key", ("specification_key",))

    add("get_customer_quotes", "h.CustID=?", "_party_id=?", "quote_key DESC",
        ("quote_key",), extra="h.CustID _party_id", grouped=True,
        indexes=(("_party_id", "quote_key"),))
    add("get_customer_contracts", "h.CustID=?", "_party_id=?", "contract_key DESC",
        ("contract_key",), extra="h.CustID _party_id", grouped=True,
        indexes=(("_party_id", "contract_key"),))
    add("get_customer_contracts_in_year", "h.CustID=? AND h.SignDate>=? AND h.SignDate<?",
        "_party_id=? AND signed_at>=? AND signed_at<?", "signed_at DESC,contract_key DESC",
        ("contract_key",), extra="h.CustID _party_id",
        indexes=(("_party_id", "signed_at", "contract_key"),))
    add("get_customer_contract_items", "h.CustID=? AND h.SignDate>=? AND h.SignDate<?",
        "_party_id=? AND signed_at>=? AND signed_at<?", "signed_at DESC,contract_key DESC,contract_line_key",
        ("contract_line_key",), extra="h.CustID _party_id",
        indexes=(("_party_id", "signed_at", "contract_key", "contract_line_key"),))
    add("get_purchase_orders", "h.CustID=? AND h.SignDate>=? AND h.SignDate<?",
        "_party_id=? AND signed_at>=? AND signed_at<?", "signed_at DESC,purchase_key DESC",
        ("purchase_key",), extra="h.CustID _party_id",
        indexes=(("_party_id", "signed_at", "purchase_key"),))

    for tool, document in (("get_contract_details", "contract"), ("get_quote_details", "quote"),
                           ("get_purchase_order_details", "purchase")):
        parent, line = f"{document}_key", f"{document}_line_key"
        add(tool, "h.ID=?", f"{parent}=?", line, (line,), indexes=((parent, line),))
    add("get_customer_business_profile", "ID=?", "customer_key=?", "customer_key", ("customer_key",))

    overview = """SELECT (SELECT count(*) FROM get_customer_quotes WHERE _party_id=?) quotes,
        (SELECT count(*) FROM get_customer_contracts WHERE _party_id=?) contracts,
        'unverified' product_link_status"""
    plans["get_customer_overview"] = plans["get_customer_profile"] = Plan(None, (), overview)
    return plans


SEARCH_COLLATION = "Chinese_PRC_CI_AS"


def check_search_collation(cursor):
    """Confirm the reviewed SQL Server collation on this restored copy."""
    # Casts between character types retain the source column's collation.
    # COALESCE retains that implicit collation even when the sampled value is
    # NULL. This checks the column expression without enumerating sys.columns.
    for table, first, second in (
        ("csidbo.Cust_Info", "CustName", "CustNo"),
        ("csidbo.Product_Info", "GoodsCName", "GoodsCode"),
        ("csidbo.Product_Spec", "GoodsSpec", "SKUCode"),
    ):
        expressions = ", ".join(
            f"SQL_VARIANT_PROPERTY(CONVERT(sql_variant,COALESCE(CONVERT(nvarchar(1),{column}),N'')),'Collation')"
            for column in (first, second)
        )
        row = cursor.execute(f"SELECT TOP (1) {expressions} FROM {table}").fetchone()
        if row is None or tuple(row) != (SEARCH_COLLATION, SEARCH_COLLATION):
            raise ValueError("Source search collation differs from the reviewed Chinese_PRC_CI_AS mapping")
    return SEARCH_COLLATION


def register_functions(connection, metadata=None):
    """Use Windows zh-CN linguistic matching for the reviewed CRM collation.

    SQL Server and the host may use different Unicode weight table versions.
    See the acceptance report for comparisons and the remaining edge cases.
    """
    if metadata is not None and metadata.get("search_collation", SEARCH_COLLATION) != SEARCH_COLLATION:
        raise ValueError("Unsupported snapshot search collation")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    find, compare = kernel.FindNLSStringEx, kernel.CompareStringEx
    base = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_wchar_p, ctypes.c_int]
    find.argtypes = base + [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t]
    compare.argtypes = base + [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t]
    find.restype = compare.restype = ctypes.c_int
    flags = 0x1 | 0x10000 | 0x20000  # Ignore case, kana type and character width.
    find_from_start = 0x00400000

    def length(value):
        return len(value) if value.isascii() else len(value.encode("utf-16-le")) // 2

    def contains(haystack, needle):
        if haystack is None or needle is None:
            return None
        # Checked against CHARINDEX in Chinese_PRC_CI_AS. NUL carries no search
        # weight in the reviewed legacy collation and an empty needle misses.
        haystack, needle = haystack.replace("\0", ""), needle.replace("\0", "")
        if not haystack or not needle:
            return 0
        ctypes.set_last_error(0)
        position = find("zh-CN", flags | find_from_start, haystack, length(haystack),
                        needle, length(needle), None, None, None, 0)
        if position < 0 and ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
        return int(position >= 0)

    def equal(left, right):
        if left is None or right is None:
            return None
        # SQL Server pads with ordinary spaces, equivalent here to U+3000.
        left, right = left.rstrip(" \u3000"), right.rstrip(" \u3000")
        result = compare("zh-CN", flags, left, length(left), right, length(right), None, None, 0)
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(result == 2)

    connection.create_function("crm_contains", 2, contains, deterministic=True)
    connection.create_function("crm_text_equal", 2, equal, deterministic=True)
