"""Reviewed SELECT-only product source extension; no current offer is inferred."""
import base64
import hashlib
from contextlib import closing
from typing import Annotated

from pydantic import Field
from query_policy import snapshot
from query_service import source_fields

PAGE = Annotated[int, Field(strict=True, ge=1, le=50)]
CURSOR = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
QUERIES = {
    "products": """SELECT TOP (?) p.ProductID AS source_product_id,p.GoodsCode AS product_code,
        p.GoodsCName AS product_name,p.GoodsEName AS english_name,p.TypeID AS category_id_raw,
        p.CreateDate AS created_at,p.EditDate AS edited_at,p.LastEditTime AS modified_at,
        p.ProductActive AS active_raw,p.Status AS status_raw,p.ShopSyncDeleted AS shop_deleted_raw,
        p.DefaultImageID AS default_image_id,i.ProductImageID AS image_id,
        CASE WHEN DATALENGTH(i.ThumbImage)<=32768 THEN i.ThumbImage ELSE NULL END AS thumbnail_bytes
        FROM csidbo.Product_Info p LEFT JOIN csidbo.Product_Image i
        ON i.ProductImageID=p.DefaultImageID AND i.ProductID=p.ProductID
        WHERE p.ProductID>? ORDER BY p.ProductID""",
    "specifications": """SELECT TOP (?) s.ProductSpecID AS source_specification_id,s.ProductID AS source_product_id,
        s.SpecNo AS specification_code,s.SKUCode AS specification_sku,s.GoodsSpec AS specification,
        s.GoodsCDesc AS description,s.GoodsEDesc AS english_description,s.GoodsUnit AS unit_raw,
        s.MinOrder AS minimum_order_raw,s.CostPrice AS cost_price_raw,s.FOBPrice AS fob_price_raw,
        s.FoBMoneyKind AS fob_currency_id_raw,s.StockMoneyKind AS cost_currency_id_raw,
        s.SupplyerId AS supplier_id_raw,s.SupplyerName AS supplier_name_raw,
        s.SpecActive AS active_raw,s.Status AS status_raw,s.LastEditTime AS modified_at
        FROM csidbo.Product_Spec s JOIN csidbo.Product_Info p ON p.ProductID=s.ProductID
        WHERE s.ProductSpecID>? ORDER BY s.ProductSpecID""",
    "summary": """SELECT COUNT_BIG(*) AS total_products,COUNT(DISTINCT p.ProductID) AS unique_product_ids,
        COUNT(DISTINCT NULLIF(LTRIM(RTRIM(p.GoodsCode)),'')) AS distinct_nonblank_codes,
        MIN(p.ProductID) AS minimum_id,MAX(p.ProductID) AS maximum_id,
        MAX(p.EditDate) AS last_edited_at FROM csidbo.Product_Info p""",
    "spec_summary": """SELECT COUNT_BIG(*) AS total_specifications,
        SUM(CASE WHEN p.ProductID IS NOT NULL THEN 1 ELSE 0 END) AS linked_specifications,
        SUM(CASE WHEN p.ProductID IS NULL THEN 1 ELSE 0 END) AS unlinked_specifications
        FROM csidbo.Product_Spec s LEFT JOIN csidbo.Product_Info p ON p.ProductID=s.ProductID""",
}


def register_product_source(registry, service):
    """Opt-in only: the original 21 tools and desktop build remain unchanged."""
    def read(query, params=()):
        executor, context = service.executor, service.context
        with closing(executor.open_copy(context["database"])) as db:
            db.timeout = 5
            cur = db.cursor()
            executor.check_copy(cur, context["database"])
            if snapshot(cur) != context["snapshot_fingerprint"]:
                raise ValueError("Product source snapshot changed")
            statement = QUERIES[query]
            cur.execute(statement, *params)
            names = [d[0] for d in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchmany(51)]
        executor.audit.append({"tool": "product_source_" + query, "sources": source_fields(statement),
            "returned_sql_rows": len(rows), "source_record_count": len(rows), "duplicate_count": 0,
            "limit_reached": False, "evidence_ref": "product-source-v2-reviewed-selects"})
        return rows

    @registry.tool()
    def get_product_source_status() -> dict:
        """产品来源计数与能力；编号不是唯一身份；规格商业字段和停用代码尚未确认。"""
        counts = read("summary")[0]
        counts.update(read("spec_summary")[0])
        return {"source": "crm-local-copy", **counts,
            "capabilities": {"stable_product_id": True, "keyset_pagination": True,
                "specification_link": "positive master IDs only; unlinked rows excluded",
                "image": "database thumbnail bytes, not original image files",
                "change_detection": "complete_snapshot_diff", "status_semantics": "unverified",
                "current_factory_offers": False, "verified_moq": False,
                "price_mapping": False, "material_mapping": False},
            "warnings": ["Do not interpret raw cost/FOB/minimum-order fields as approved current offers.",
                         "No verified current factory quotation or status-code policy is configured."]}

    @registry.tool()
    def list_product_catalog(after_id: CURSOR = 0, limit: PAGE = 50) -> dict:
        """按稳定主键分页读取完整产品主档与默认缩略图；同一task_id固定副本。"""
        rows = read("products", [limit + 1, after_id])
        more = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            blob = row.pop("thumbnail_bytes")
            row["image"] = None
            if blob:
                blob = bytes(blob)
                fmt = "jpeg" if blob.startswith(b"\xff\xd8\xff") else "png" if blob.startswith(b"\x89PNG\r\n\x1a\n") else None
                if fmt:
                    row["image"] = {"image_id": row["image_id"], "kind": "database_thumbnail", "format": fmt,
                        "sha256": hashlib.sha256(blob).hexdigest(), "base64": base64.b64encode(blob).decode("ascii")}
        return {"records": rows, "next_cursor": rows[-1]["source_product_id"] if more else None,
                "is_complete": not more, "returned": len(rows)}

    @registry.tool()
    def list_product_source_specifications(after_id: CURSOR = 0, limit: PAGE = 50) -> dict:
        """读取已有产品对应的规格原文；价格、供应商及MOQ仅为未核定原始字段。"""
        rows = read("specifications", [limit + 1, after_id])
        more = len(rows) > limit
        rows = rows[:limit]
        return {"records": rows, "next_cursor": rows[-1]["source_specification_id"] if more else None,
                "is_complete": not more, "returned": len(rows), "commercial_verification": "unverified"}
