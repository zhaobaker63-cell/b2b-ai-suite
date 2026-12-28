"""Read product knowledge from the operator's Excel workbook."""
from datetime import date, datetime
from math import isfinite
from pathlib import Path
import re

from data_sources.knowledge import validate_attributes, validate_offer


DETAIL_SHEET = "填写区"
QUOTE_SHEET = "报价选填"
HEADER_ROW = 7
AUTHOR_CELL = "B5"
DETAIL_HEADERS = (
    "产品编号", "人工补充说明", "依据", "功能标签", "场景标签", "CRM 产品ID", "缓震评分", "脚感软硬",
)
QUOTE_HEADERS = (
    "产品编号", "工厂名称", "单价", "币种", "计价单位", "报价口径", "核实日期", "报价依据", "起订量", "CRM 产品ID",
)


def as_text(value):
    return "" if value is None else str(value).strip()


def as_number(value, label):
    try:
        if not isinstance(value, bool):
            number = float(value)
            if isfinite(number):
                return number
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError(f"{label}请填写数字")


def product_lookup(sku, external_id, source_id):
    if not as_text(sku):
        raise ValueError("请填写产品编号")
    lookup = {"sku": as_text(sku), "source_id": source_id}
    if as_text(external_id):
        lookup["external_id"] = as_text(external_id)
    return lookup


def detail_entry(values, source_id):
    sku, note, evidence, function, scenario, external_id, cushioning, softness = values
    entry = product_lookup(sku, external_id, source_id)
    if not as_text(note):
        raise ValueError("请填写人工补充说明")
    entry["text"] = as_text(note)
    if as_text(evidence):
        entry["evidence"] = as_text(evidence)

    attributes = {}
    for field, value in (("Function_Tags", function), ("Scenario_Tags", scenario)):
        if as_text(value):
            attributes[field] = [tag.strip() for tag in re.split(r"[,，、\n]", as_text(value)) if tag.strip()]
    performance = {key: as_number(value, label) for key, label, value in (
        ("Cushioning", "缓震评分", cushioning), ("Softness", "脚感软硬", softness),
    ) if as_text(value)}
    if performance:
        attributes["Performance_Attributes"] = performance
    if attributes:
        if "evidence" not in entry:
            raise ValueError("填写标签或评分时，请填写依据")
        try:
            validate_attributes(attributes)
        except ValueError:
            raise ValueError("标签请按下拉选项填写，评分请填 1 到 5 的数字") from None
        entry["attributes"] = attributes
    return entry


def quote_entry(values, source_id):
    sku, factory, price, currency, unit, term, verified_at, evidence, moq, external_id = values
    entry = product_lookup(sku, external_id, source_id)
    if not all(as_text(value) for value in (factory, price, currency, unit, term, verified_at, evidence)):
        raise ValueError("请填齐工厂、单价、币种、单位、报价口径、核实日期和报价依据")
    if isinstance(verified_at, datetime):
        verified_at = verified_at.date()
    try:
        filled_date = verified_at if isinstance(verified_at, date) else date.fromisoformat(as_text(verified_at))
    except ValueError:
        raise ValueError("核实日期示例 2026-11-15") from None
    offer = {"Factory_Name": as_text(factory), "Price": as_number(price, "单价"),
             "Currency": as_text(currency).upper(), "Unit": as_text(unit), "Price_Term": as_text(term),
             "Verified_At": filled_date.isoformat()}
    if as_text(moq):
        quantity = as_number(moq, "起订量")
        if not quantity.is_integer() or quantity <= 0:
            raise ValueError("起订量请填写正整数")
        offer["MOQ"] = int(quantity)
    try:
        validate_offer(offer)
    except ValueError:
        raise ValueError("请核对报价格式，单价要大于 0，币种用三位字母，例如 USD 或 CNY") from None
    return {**entry, "offer": offer, "evidence": as_text(evidence)}


def workbook_entries(path: Path, source_id: str):
    from openpyxl import load_workbook

    if path.suffix.lower() != ".xlsx" or not path.is_file():
        raise ValueError("请选择保存后的 .xlsx 产品知识补充表")
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if DETAIL_SHEET not in book.sheetnames:
            raise ValueError("缺少「填写区」，请使用项目提供的产品知识补充表")
        author = book[DETAIL_SHEET][AUTHOR_CELL]
        changes, locations = [], []
        for name, headers, convert in (
            (DETAIL_SHEET, DETAIL_HEADERS, detail_entry), (QUOTE_SHEET, QUOTE_HEADERS, quote_entry),
        ):
            if name not in book.sheetnames:
                continue
            sheet = book[name]
            rows = sheet.iter_rows(min_row=HEADER_ROW, max_col=len(headers))
            if tuple(cell.value for cell in next(rows, ())) != headers:
                raise ValueError(f"「{name}」的列名有变化，请从原表复制空白模板")
            for row, cells in enumerate(rows, start=HEADER_ROW + 1):
                values = [cell.value for cell in cells]
                if not any(as_text(value) for value in values):
                    continue
                where = f"「{name}」第 {row} 行"
                try:
                    if any(cell.data_type in ("f", "e") for cell in cells):
                        raise ValueError("请直接填写内容，或将公式结果粘贴为值")
                    changes.append(convert(values, source_id))
                except ValueError as exc:
                    raise ValueError(f"{where} {exc}") from None
                locations.append(where)
        if not changes:
            raise ValueError("表里还没有填报记录，请在「填写区」或「报价选填」填写并保存后再次导入")
        if author.data_type in ("f", "e") or not as_text(author.value):
            raise ValueError("请在「填写区」上方的黄色格里写填写人")
        return as_text(author.value), changes, locations
    finally:
        book.close()
