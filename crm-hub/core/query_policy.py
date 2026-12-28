"""Technical SELECT policy and immutable SQL Server copy identity. No MCP dependency."""
import re

def __getattr__(name):
    if name == "TARGET":
        from localdb import LEGACY_TARGET
        return LEGACY_TARGET
    raise AttributeError(name)

NEEDS = {"find_customer": (), "find_product": (),
    "get_customer_quotes": ("quote_customer", "quote_lines"),
    "get_customer_contracts": ("contract_customer", "contract_lines"),
    "get_customer_products": ("contract_customer", "contract_lines", "contract_product"),
    "get_customer_overview": ("quote_customer", "contract_customer"),
    "get_customer_profile": ("quote_customer", "contract_customer")}


def snapshot(cur):
    ids = cur.execute("""SELECT CONVERT(varchar(36),database_guid),CONVERT(varchar(36),recovery_fork_guid)
        FROM sys.database_recovery_status WHERE database_id=DB_ID()""").fetchone()
    stamp = cur.execute("SELECT CONVERT(varchar(20),@@DBTS,2)").fetchval()
    created = cur.execute("SELECT CONVERT(varchar(33),create_date,126) FROM sys.databases WHERE database_id=DB_ID()").fetchval()
    if not ids or not all((*ids, stamp, created)):
        raise ValueError("Snapshot identity unavailable")
    return "/".join((*ids, stamp, created))


def select_sql(registry, tool):
    from v02_tools import TOOL_NAMES as DOCUMENTS
    from v16_tools import TOOL_NAMES as ANALYTICS
    if tool not in set(NEEDS) | DOCUMENTS | ANALYTICS or tool not in registry:
        raise ValueError("Unknown tool")
    sql = registry[tool]
    if not re.match(r"^SELECT\s", sql, re.I) or re.search(
        r";|--|/\*|\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|MERGE|CREATE|GRANT|REVOKE|DENY|BACKUP|RESTORE|DBCC|WAITFOR|KILL|SHUTDOWN|EXEC(?:UTE)?|INTO|OPENROWSET|OPENQUERY|OPENDATASOURCE)\b", sql, re.I):
        raise ValueError("Unapproved query")
    return sql
