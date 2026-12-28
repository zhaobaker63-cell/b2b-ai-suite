"""Versioned business rules, independent of SQL, transports and AI intent.

Classification requires product evidence. Unknown descriptions stay uncertain;
classifying a product never invents a price, quantity or a component allocation.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable

BUSINESS_RULE_VERSION = "1.0.0"
PRIMARY_CATEGORY_SCOPE = "primary_product_category_and_bundles"

# A heel grip protects the foot; a crease protector protects the shoe toe box.
_INCLUDE = (
    ("primary_category", r"示例品类|示例品类|后半垫|後半墊|七分垫|七分墊|半掌垫|全掌垫|\bsample_category?\b|\bplantillas?\b|\bfootbeds?\b"),
    ("forefoot_cushion", r"前掌垫|前掌墊|跖骨垫|前脚掌|\b(?:ball[ -]of[ -](?:the[ -])?foot|forefoot|metatarsal)\s+(?:pads?|cushions?|supports?)\b"),
    ("heel_cushion", r"后跟垫|後跟墊|后跟杯|后跟贴|后跟帖|後跟貼|\bheel\s+(?:pads?|cushions?|cups?|grips?|shields?|liners?)\b"),
    ("arch_support", r"足弓(?:支撑|支撐|垫|墊)|\barch\s+(?:pads?|cushions?|supports?)\b"),
    ("foot_protection", r"鸡眼贴|雞眼貼|\bcorn\s+(?:pads?|cushions?|protectors?)\b|\b(?:foot|toe)\s+(?:pads?|cushions?|protectors?)\b"),
)
_EXCLUDE = (
    ("shoe_protector", r"鞋盾|\bcrease\s+protectors?\b"),
    ("manufacturing_material", r"中底|\bmiddle\s+sole\b|\bmidsole\s+(?:sheet|roll|material)\b"),
    ("accessory", r"鞋带|鞋帶|\bshoe\s*laces?\b|\blaces?\b|鞋拔|鞋抽|鞋楦|靴撑|靴撐|靴脱|鞋扣|\bshoe\s+(?:horn|tree|buckle)|\bboot\s*(?:tree|jack)\b"),
    ("care_or_household", r"鞋油|鞋蜡|鞋蠟|亮鞋|鞋净|鞋淨|清洁|清潔|上光|去污|增白剂|增白劑|防水喷|防水噴|绒皮|絨皮|翻毛|磨砂|鞋擦|海绵擦|\bpolish\b|\bcleaner\b|\brenovator\b|\bwaterproof\s+spray\b|\bshoe\s+(?:shine\s+)?sponge\b|刷|\bbrush\b|橡皮|\beraser\b|干燥|乾燥|竹炭|香包|\bdesiccant\b|\bsachet\b"),
    ("unrelated", r"拖鞋|鞋底|鞋大底|\bslippers?\b|\boutsole\b|耳塞|毛绒玩具|毛絨玩具|口红|口紅|腮红|腮紅|眼影|唇|遮瑕|\blip\w*\b|\bblusher\b|\beyeshadows?\b|\bconcealer\b|钥匙|鑰匙|\bkey\s*(?:ring|chain|lanyard)|\btracer\b|\bclamps?\b|剪刀|\bscissors?\b|运费|運費|\bshipping\s*cost\b"),
)


def classify_product(name: str = "", spec: str = "", description: str = "",
                     english_name: str = "", category: str = "", **evidence: Any) -> dict[str, Any]:
    """Classify actual name/spec/description evidence, retaining uncertainty.

    A mixed bundle containing a covered pad is included as its complete line.
    Pure packaging/accessories are excluded even if they mention an primary_category.
    A generic adhesive spot requires explicit evidence that it protects feet.
    """
    fields = {"name": name, "spec": spec, "description": description,
              "english_name": english_name, "category": category, **evidence}
    fields = {str(k): str(v).strip() for k, v in fields.items() if v is not None and str(v).strip()}
    text = "\n".join(fields.values()).casefold()
    title = " ".join(str(x) for x in (name, english_name,
                        evidence.get("purchase_name", ""), evidence.get("product_name", ""))).casefold()
    # "primary_category paper card" is an accessory, not a bundle of actual sample_category.
    packaging_only = bool(re.search(r"(?:示例品类|primary_category).*(?:纸卡|紙卡|包装盒|包裝盒|包装袋|包裝袋|paper\s*card|packaging\s*(?:box|bag))", title))
    matches = [(kind, match.group()) for kind, pattern in _INCLUDE
               if (match := re.search(pattern, text, re.I))]
    if packaging_only and not re.search(r"含(?:有)?示例品类|包含示例品类|with\s+(?:an?\s+)?sample_category?", text):
        status, kind, reason = "exclude", "packaging", "Only packaging for a covered product; no covered pad is supplied."
    elif matches:
        status, kind, reason = "include", matches[0][0], "Product evidence describes an primary_category or an inside-shoe foot support/cushion/protection pad."
    else:
        excluded = next(((kind, m.group()) for kind, pattern in _EXCLUDE
                         if (m := re.search(pattern, text, re.I))), None)
        if excluded:
            status, kind, reason = "exclude", excluded[0], "Evidence describes a pure accessory/material or another product without a covered foot pad."
        else:
            status, kind, reason = "uncertain", "unconfirmed", "Evidence does not establish whether the supplied item is an inside-shoe foot pad."
    is_bundle = bool(re.search(r"套装|套裝|组合|組合|one pair.+one pair|\b(?:bundle|set|kit)\b", text))
    if status == "include" and is_bundle:
        reason += " Include the complete bundle line without splitting its amount or quantity."
    return {"rule_version": BUSINESS_RULE_VERSION, "scope": PRIMARY_CATEGORY_SCOPE,
            "status": status, "included": status == "include", "uncertain": status == "uncertain",
            "category": kind, "complete_bundle": is_bundle and status == "include",
            "reasons": [reason], "matched_terms": [value for _, value in matches], "evidence": fields}


def is_released_procurement(*, header_status: Any, line_status: Any, approval_status: Any,
                           execution_status: Any, stock_type: Any = 0, source_type: Any = 0,
                           parts_plan_id: Any = 0, quantity: Any = 0) -> bool:
    """Issued procurement is an actual order; unlinked special procurement is excluded."""
    return (str(header_status) == "0" and str(line_status) == "0"
            and str(approval_status) in {"2", "3"} and str(execution_status) in {"1", "2"}
            and int(stock_type) == 0 and int(source_type) == 0 and int(parts_plan_id) == 0
            and Decimal(str(quantity)) > 0)


def allocated_sales_amount(original_fc_total: Any, released_standard_quantity: Any,
                           original_standard_quantity: Any) -> Decimal:
    """Keep raw FC total and allocate by the released standard quantity, at SQL precision."""
    total, released, original = map(lambda x: Decimal(str(x)),
                                    (original_fc_total, released_standard_quantity, original_standard_quantity))
    if original <= 0 or released < 0:
        raise ValueError("Positive original and nonnegative released quantities required")
    return (total * released / original).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def approved_quarter(start: str | date, end: str | date) -> tuple[date, date]:
    def parse(value: str | date) -> date:
        if isinstance(value, datetime):
            return value.date()
        return value if isinstance(value, date) else date.fromisoformat(value)
    period = parse(start), parse(end)
    if period != (date(2026, 7, 1), date(2026, 10, 1)):
        raise ValueError("Only the independently verified 2026 Q3 period is approved")
    return period


def rank_by_currency(rows: Iterable[dict[str, Any]], limit: int = 10) -> dict[str, list[dict[str, Any]]]:
    """Rank customer totals separately per currency; quantities remain grouped by unit."""
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer between 1 and 50")
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        currency = str(row["currency"]).upper()
        groups.setdefault("CNY" if currency == "RMB" else currency, []).append(dict(row))
    return {currency: [dict(row, rank=i + 1) for i, row in enumerate(sorted(items,
                key=lambda x: (-Decimal(str(x["sales_amount"])), str(x["customer_id"])))[:limit])]
            for currency, items in sorted(groups.items())}
