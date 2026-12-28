"""Compatible entrypoint: real stdio adapter or isolated historical synthetic fixture."""
import json
from contextlib import closing
from typing import Annotated
import pyodbc
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field
from localdb import ROOT, connect
from projections import QUERIES
from v02_tools import ID_VALUE
from query_policy import TARGET, NEEDS, snapshot, select_sql
LIMIT = Annotated[int, Field(strict=True, ge=1, le=50)]
SEARCH = Annotated[str, Field(min_length=1, max_length=100)]
SYN = {**QUERIES,
    "find_customer":"SELECT TOP (50) id,name FROM bridge.customer WHERE CHARINDEX(?,name)>0 OR CONVERT(varchar(20),id)=? ORDER BY id",
    "find_product":"SELECT TOP (50) id,name FROM bridge.product WHERE CHARINDEX(?,name)>0 OR CONVERT(varchar(20),id)=? ORDER BY id",
    "get_customer_quotes":"SELECT TOP (50) id,product_id,quantity,unit_price FROM bridge.quote WHERE customer_id=? ORDER BY id DESC",
    "get_customer_contracts":"""SELECT TOP (50) c.id,c.signed_on,q.product_id,q.quantity FROM bridge.contract c
        JOIN bridge.quote q ON q.id=c.quote_id WHERE q.customer_id=? ORDER BY c.id DESC""",
    "get_customer_overview":"""SELECT COUNT(DISTINCT q.id) quotes, COUNT(DISTINCT c.id) contracts,
        COUNT(DISTINCT CASE WHEN c.id IS NOT NULL THEN q.product_id END) contracted_products
        FROM bridge.quote q LEFT JOIN bridge.contract c ON c.quote_id=q.id WHERE q.customer_id=?""",
}
SYN["get_customer_profile"]=SYN["get_customer_overview"]

def server(mode):
    if mode not in ("real", "synthetic"):
        raise ValueError("Invalid mode")
    if mode == "real":
        from mcp_adapter import build_server
        return build_server()
    app = FastMCP("CRM AI Bridge V1 Synthetic")
    registry = SYN
    from query_service import SessionHandles
    handles = SessionHandles()
    def resolve_customer(value):
        return handles.resolve("customer",value)

    def query(tool, value, limit):
        if type(limit) is not int or not 1<=limit<=50:
            raise ValueError("limit must be 1..50")
        search=tool.startswith("find_")
        if search:
            if not isinstance(value,str) or not 1<=len(value.strip())<=100:
                raise ValueError("Invalid search term")
            value=value.strip()
        elif type(value) is not int or not 1<=value<=2147483647:
            raise ValueError("Expected a positive synthetic customer ID")
        stmt=select_sql(registry,tool)
        return read_rows(tool,[value]*stmt.count("?"),limit)

    def read_rows(tool, params, limit):
        stmt=select_sql(registry,tool)
        try:
            state=json.loads((ROOT/"private/synthetic-active.json").read_text(encoding="utf-8-sig"))
            if state.get("demo") is not True:
                raise ValueError("Synthetic pointer required")
            db=connect(state["database"])
            with closing(db):
                db.timeout=5
                cur=db.cursor()
                guard=cur.execute("""SELECT CASE WHEN SERVERPROPERTY('InstanceName')='SQLEXPRESS'
                    AND DB_NAME()=? AND DATABASEPROPERTYEX(DB_NAME(),'Updateability')='READ_ONLY' THEN 1 ELSE 0 END""",state["database"]).fetchval()
                if guard!=1:
                    raise PermissionError("Expected local read-only copy")
                if cur.execute("SELECT tag FROM dbo.DemoIdentity").fetchval()!="CRM-AI-Bridge-fixture-v1":
                    raise PermissionError("Synthetic fixture required")
                cur.execute(stmt,*params)
                keys=[d[0] for d in cur.description]
                result=[dict(zip(keys,row)) for row in cur.fetchmany(limit)]
                return result
        except (PermissionError,ValueError):
            raise
        except (pyodbc.Error,OSError,KeyError):
            raise RuntimeError("Local query unavailable: verify login, snapshot, audit files and 5-second timeout") from None

    read_only=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False)

    @app.tool(annotations=read_only)
    def find_customer(name: SEARCH,limit: LIMIT=20)->list[dict]:
        """按名称或编号查询客户，真实模式返回已授权公司名称、国家、真实ID和兼容别名。"""
        return query("find_customer",name,limit)

    @app.tool(annotations=read_only)
    def find_product(name: SEARCH,limit: LIMIT=20)->list[dict]:
        """本地真实产品名称、产品编号和ID查询；未确认的规格关联不自动开放。"""
        return query("find_product",name,limit)

    def register(name,description):
        def lookup(customer_id:ID_VALUE,limit: LIMIT=20)->list[dict]:
            return query(name,customer_id,limit)
        app.tool(name=name,description=description,annotations=read_only)(lookup)
    for name,desc in {"get_customer_quotes":"历史报价及明细摘要","get_customer_contracts":"历史合同及明细摘要",
                      "get_customer_products":"已签约产品","get_customer_overview":"客户业务概览",
                      "get_customer_profile":"客户业务档案（统计摘要）"}.items():
        register(name,desc)
    return app
