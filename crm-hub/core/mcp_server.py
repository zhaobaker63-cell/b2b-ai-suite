"""Local stdio MCP. No SQL input, filesystem tools or network listener."""
import argparse
import json
from contextlib import closing

from mcp.server.fastmcp import FastMCP
from projections import QUERIES


def check_reader(cur, reader):
    ok = cur.execute("""SELECT CASE WHEN SUSER_SNAME()=? AND USER_NAME()='bridge_reader'
        AND IS_SRVROLEMEMBER('sysadmin')=0 AND IS_MEMBER('db_owner')=0
        AND HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','CONTROL')=0
        AND DATABASEPROPERTYEX(DB_NAME(),'Updateability')='READ_ONLY' THEN 1 ELSE 0 END""", reader).fetchval()
    if ok != 1:
        raise PermissionError("Dedicated read-only identity required")


def make_server(cfg, validate=check_reader):
    server = FastMCP("CRM AI Bridge")

    def query(tool, value):
        from localdb import connect

        active = json.loads((cfg["state_dir"] / "active.json").read_text(encoding="utf-8"))
        if active.get("demo") is not True:
            raise ValueError("Unavailable: CRM relationship awaits validation")
        try:
            with closing(connect(active["database"])) as conn:
                conn.timeout = 5
                cur = conn.cursor()
                validate(cur, cfg.get("reader_login"))
                cur.execute(QUERIES[tool], value)
                keys = [d[0] for d in cur.description]
                return [dict(zip(keys,row)) for row in cur.fetchall()]
        except Exception:
            raise RuntimeError("Read-only query failed; check reader identity and active copy") from None

    @server.tool()
    def find_customer(name: str) -> list[dict]:
        """按客户名称片段查找，最多 50 行。"""
        if not 1 <= len(name.strip()) <= 100:
            raise ValueError("Name must be 1-100 characters")
        return query("find_customer", name.strip())

    @server.tool()
    def get_customer_quotes(customer_id: int) -> list[dict]:
        """客户历史报价。真实 CRM 关联待验证，当前仅虚构库可用。"""
        return query("get_customer_quotes", customer_id)

    @server.tool()
    def get_customer_contracts(customer_id: int) -> list[dict]:
        """客户历史合同。真实 CRM 关联待验证，当前仅虚构库可用。"""
        return query("get_customer_contracts", customer_id)

    @server.tool()
    def get_customer_products(customer_id: int) -> list[dict]:
        """客户已签约产品。真实 CRM 关联待验证，当前仅虚构库可用。"""
        return query("get_customer_products", customer_id)
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--config")
    group.add_argument("--mode", choices=["synthetic", "real"])
    args = parser.parse_args()
    if args.config:
        from localdb import config

        if config(args.config)["source_database"] != "demo":
            parser.error("Use --mode real for the SQLite CRM service")
        make_server(config(args.config)).run(transport="stdio")
    elif args.mode == "synthetic":
        from crm_service import server

        server("synthetic").run(transport="stdio")
    else:
        from sqlite_backend.__main__ import main

        raise SystemExit(main(["serve"]))
