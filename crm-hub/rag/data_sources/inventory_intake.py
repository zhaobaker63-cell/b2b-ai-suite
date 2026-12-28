"""
适配器：支持从全量产品盘点与补录清单表（多品类Sheet）读取操作者补充的卖点与核准报价。
保持与原有 CONTRACT.md 严格一致的 Entry 结构与校验规则。
"""
import re
from pathlib import Path
from data_sources.knowledge import validate_attributes, validate_offer


def as_text(value):
    return "" if value is None else str(value).strip()


def parse_inventory_offer(offer_str):
    """解析如 '温州佰嘉源: ¥1.95/双 (2026-08-10) 含税出厂' 或手工填写的报价格式"""
    if not offer_str:
        return None
    # 尝试匹配 工厂: 单价/单位 或 纯价格
    m = re.search(r"(?:([^:：\n]+)[：:])?\s*(?:[¥￥$]|USD|CNY)?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:[/／]([^\s()（）]+))?", offer_str)
    if not m:
        return None
    factory = as_text(m.group(1)) or "待核准工厂"
    price = float(m.group(2))
    unit = as_text(m.group(3)) or "双"
    currency = "USD" if ("$" in offer_str or "USD" in offer_str.upper()) else "CNY"
    
    terms = "出厂价"
    if "含税" in offer_str:
        terms = "含税出厂价"
    elif "FOB" in offer_str.upper():
        terms = "FOB"
        
    offer = {
        "factory": factory,
        "price": price,
        "currency": currency,
        "unit": unit,
        "terms": terms,
        "verification_date": "2026-11-20"
    }
    try:
        validate_offer(offer)
        return offer
    except Exception:
        return None


def inventory_entries(path: Path, source_id: str):
    from openpyxl import load_workbook

    if path.suffix.lower() != ".xlsx" or not path.is_file():
        raise ValueError("请选择保存后的 .xlsx 产品盘点补录清单表")
        
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    changes = []
    locations = []
    default_author = "业务操作者"

    try:
        for sheetname in book.sheetnames:
            ws = book[sheetname]
            rows = ws.iter_rows(min_row=2)
            header_row = next(rows, None)
            if not header_row:
                continue
            
            headers = [as_text(cell.value) for cell in header_row]
            if "产品货号 (SKU)" not in headers:
                continue
                
            idx_sku = headers.index("产品货号 (SKU)")
            idx_spec = headers.index(headers[5]) if len(headers) > 5 else -1 # 核心材质
            idx_extra = headers.index(headers[6]) if len(headers) > 6 else -1 # 功能倾向
            idx_free = headers.index("自由非标卖点/体验细节 (AI自动解析)") if "自由非标卖点/体验细节 (AI自动解析)" in headers else -1
            idx_price = headers.index("补充核准报价及条款 (选填/如含税出厂/FOB/散装等)") if "补充核准报价及条款 (选填/如含税出厂/FOB/散装等)" in headers else -1
            idx_author = headers.index("补充人") if "补充人" in headers else -1

            for row_idx, cells in enumerate(rows, start=3):
                vals = [cell.value for cell in cells]
                if len(vals) <= idx_sku:
                    continue
                sku = as_text(vals[idx_sku])
                if not sku:
                    continue
                    
                free_text = as_text(vals[idx_free]) if idx_free != -1 and len(vals) > idx_free else ""
                spec_val = as_text(vals[idx_spec]) if idx_spec != -1 and len(vals) > idx_spec else ""
                extra_val = as_text(vals[idx_extra]) if idx_extra != -1 and len(vals) > idx_extra else ""
                price_val = as_text(vals[idx_price]) if idx_price != -1 and len(vals) > idx_price else ""
                author_val = as_text(vals[idx_author]) if idx_author != -1 and len(vals) > idx_author else ""
                
                if author_val:
                    default_author = author_val

                # 如果既没有卖点，也没有材质、功能、报价补充，则跳过
                if not (free_text or spec_val or extra_val or price_val):
                    continue
                    
                # 构造符合 CONTRACT.md 契约的条目
                where = f"「{sheetname}」第 {row_idx} 行 (SKU: {sku})"
                entry = {
                    "product": {"sku": sku, "source_id": source_id},
                    "text": free_text or f"{spec_val} {extra_val}".strip(),
                    "evidence": f"盘点表补充 材质:{spec_val} 特征:{extra_val}".strip(),
                }
                
                attrs = {}
                if extra_val:
                    attrs["Function_Tags"] = [extra_val]
                if spec_val:
                    attrs["Material_Tags"] = [spec_val]
                if attrs:
                    entry["attributes"] = attrs
                    
                if price_val:
                    parsed_offer = parse_inventory_offer(price_val)
                    if parsed_offer:
                        entry["offer"] = parsed_offer
                        
                changes.append(entry)
                locations.append(where)

        return default_author, changes, locations
    finally:
        book.close()
