"""CRM MCP adapter. The generic synchronization engine contains no CRM SQL."""
import asyncio
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class CRMMCPSource:
    def __init__(self, config):
        if isinstance(config, (str, Path)):
            config = json.loads(Path(config).read_text(encoding="utf-8-sig"))
        allowed = {"source_id", "command", "args", "cwd"}
        if set(config) - allowed or not config.get("source_id"):
            raise ValueError("Invalid local source configuration")
        self.config = config

    async def fetch(self):
        cfg = self.config
        params = StdioServerParameters(command=cfg["command"], args=cfg.get("args", []), cwd=cfg.get("cwd"))
        receipts, task, snapshot = [], None, None
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
            await session.initialize()
            required = {"get_product_source_status", "list_product_catalog", "list_product_source_specifications"}
            if not required <= {t.name for t in (await session.list_tools()).tools}:
                raise RuntimeError("Required product source tools are unavailable")

            async def call(tool, arguments):
                nonlocal task, snapshot
                if task:
                    arguments = {**arguments, "task_id": task}
                result = await session.call_tool(tool, arguments)
                payload = getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)
                is_error = getattr(result, "isError", False) or getattr(result, "is_error", False)
                if is_error or not payload or payload.get("query_status") != "SUCCESS":
                    raise RuntimeError("Product source call failed: " + tool)
                if snapshot is not None and payload["snapshot_id"] != snapshot:
                    raise ValueError("Source mixed database snapshots")
                task, snapshot = payload["task_id"], payload["snapshot_id"]
                receipts.append({key: payload.get(key) for key in ("request_id", "query_id", "snapshot_id",
                    "task_id", "query_time", "source_tables", "source_fields", "validation_status")})
                return payload["data"]

            status = await call("get_product_source_status", {})

            async def pages(tool, id_field, expected):
                rows, cursor, ids = [], 0, set()
                while True:
                    page = await call(tool, {"after_id": cursor, "limit": 50})
                    values = page["records"]
                    if any(type(row.get(id_field)) is not int or row[id_field] <= cursor for row in values):
                        raise ValueError("Source cursor order is invalid")
                    keys = [row[id_field] for row in values]
                    if keys != sorted(keys) or len(set(keys)) != len(keys) or ids.intersection(keys):
                        raise ValueError("Duplicate or unordered source IDs")
                    rows.extend(values)
                    ids.update(keys)
                    next_cursor = page["next_cursor"]
                    if next_cursor is None:
                        if not page["is_complete"] or len(ids) != expected:
                            raise ValueError("Source page completeness or row count failed")
                        return rows
                    if not values or next_cursor != keys[-1] or next_cursor <= cursor:
                        raise ValueError("Source pagination made no progress")
                    cursor = next_cursor

            products = await pages("list_product_catalog", "source_product_id", status["total_products"])
            specs = await pages("list_product_source_specifications", "source_specification_id", status["linked_specifications"])
        by_product = defaultdict(list)
        product_ids = {row["source_product_id"] for row in products}
        for row in specs:
            if row["source_product_id"] not in product_ids:
                raise ValueError("Specification references a missing product")
            by_product[row["source_product_id"]].append(row)
        normalized = []
        for row in products:
            ident = row["source_product_id"]
            normalized.append({"external_id": str(ident), "sku": row["product_code"],
                "name": row["product_name"] or row["english_name"], "image": row["image"],
                "specifications": by_product[ident],
                "raw_status": {k: row[k] for k in ("active_raw", "status_raw", "shop_deleted_raw")},
                "base": {k: v for k, v in row.items() if k != "image"},
                "verified_offers": []})
        return {"source_id": cfg["source_id"], "snapshot_id": snapshot, "schema_version": "crm-product-source-2",
            "mapping_version": "2.0.0", "products": normalized, "total_products": status["total_products"],
            "complete": True, "capabilities": status["capabilities"], "source_status": status, "receipts": receipts}
