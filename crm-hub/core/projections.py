"""Reviewed SQL. The real profile only projects independently approved customer columns."""
from localdb import ident

DEMO_VIEWS = {
    "customer": "SELECT id,name FROM dbo.Customers",
    "quote": "SELECT id,customer_id,product_id,quantity,unit_price FROM dbo.Quotes",
    "contract": "SELECT id,quote_id,signed_on FROM dbo.Contracts",
    "product": "SELECT id,name FROM dbo.Products",
}

QUERIES = {
    "find_customer": "SELECT TOP (50) id,name FROM bridge.customer WHERE CHARINDEX(?,name)>0 ORDER BY id",
    "get_customer_quotes": "SELECT TOP (50) id,quantity,unit_price FROM bridge.quote WHERE customer_id=? ORDER BY id DESC",
    "get_customer_contracts": """SELECT TOP (50) c.id,c.signed_on FROM bridge.contract c
        JOIN bridge.quote q ON q.id=c.quote_id WHERE q.customer_id=? ORDER BY c.id DESC""",
    "get_customer_products": """SELECT DISTINCT TOP (50) p.id,p.name FROM bridge.product p
        JOIN bridge.quote q ON q.product_id=p.id JOIN bridge.contract c ON c.quote_id=q.id
        WHERE q.customer_id=? ORDER BY p.id""",
}


def crm_views(cursor, profile):
    # Only identifiers from an administrator-reviewed private map enter SQL.
    # Require genuine base columns and known types before constructing the projection.
    for entity in ("customer", "contact", "quote", "quote_line", "contract", "contract_line", "product", "spec"):
        schema, table, key = profile[entity]
        if not cursor.execute("""
            SELECT 1 FROM sys.tables t JOIN sys.schemas s ON s.schema_id=t.schema_id
            JOIN sys.columns c ON c.object_id=t.object_id WHERE s.name=? AND t.name=?
            AND c.name=? AND c.system_type_id=56 AND c.is_computed=0""", schema, table, key).fetchone():
            raise ValueError(f"Missing or incompatible {entity} key")
    schema, table, key = profile["customer"]
    label = profile["customer_name"]
    if not cursor.execute("""SELECT 1 FROM sys.columns WHERE object_id=OBJECT_ID(?,'U')
            AND name=? AND system_type_id IN (167,231) AND is_computed=0""",
            ident(schema)+"."+ident(table), label).fetchone():
        raise ValueError("Customer name column mismatch")
    return {"customer": f"SELECT {ident(key)} AS id,{ident(label)} AS name FROM {ident(schema)}.{ident(table)}"}
