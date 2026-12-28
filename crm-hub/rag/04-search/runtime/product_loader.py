from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml
from uuid import NAMESPACE_URL, uuid5

from config import PRODUCT_PREFIX
from data_sources.storage import product_with_manual_knowledge, read_manual_knowledge
from knowledge_document import parse_text
from profiles.profile_loader import TAG_FIELDS, load_default_product_profile


_SPLIT_RE = re.compile(r"[\s,，;；/|、+]+")


_PRODUCT_PROFILE = load_default_product_profile()
_PERFORMANCE_RULES = _PRODUCT_PROFILE.get("performance_attributes") or {}
_PERFORMANCE_LABELS = {
    key: str(rule.get("label") or key)
    for key, rule in _PERFORMANCE_RULES.items()
}


def _front_matter(text: str) -> dict[str, Any]:
    return parse_text(text)


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [_clean(v) for v in value if _clean(v)]
    text = _clean(value)
    return [text] if text else []


def _record_id(sku: str, factory: str) -> str:
    raw = f"{sku}::{factory}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:20]



def approved_knowledge(product):
    return [e for e in (product.get("Knowledge_Entries") or [])
            if not e.get("deleted") and e.get("review_status") == "approved"]


def with_approved_attributes(product):
    tags = {field: _list(product.get(field)) for field in TAG_FIELDS}
    observations = defaultdict(set)
    for entry in approved_knowledge(product):
        attributes = entry.get("attributes") or {}
        for field, items in tags.items():
            items.extend(attributes.get(field, []))
        for field, value in attributes.get("Performance_Attributes", {}).items():
            observations[field].add(value)

    performance = dict(product.get("Performance_Attributes") or {})
    conflicts = []
    for field, values in observations.items():
        if len(values) == 1:
            performance[field] = next(iter(values))
        else:
            performance.pop(field, None)
            conflicts.append(field)
    return {**product, **{field: list(dict.fromkeys(items)) for field, items in tags.items()},
            "Performance_Attributes": performance}, sorted(conflicts)


def basic_specifications(product):
    fields = ("source_specification_id", "specification_code", "specification_sku",
              "specification", "description", "english_description", "unit_raw")
    return [{k: row.get(k) for k in fields} for row in product.get("Specifications") or []]


RAW_SPEC_FIELDS = {"specification": "规格原文", "description": "产品说明原文", "english_description": "英文说明原文"}


def _semantic_body(product: dict[str, Any], offer: dict[str, Any]) -> str:
    parts: list[str] = []
    if product.get('Product_Name'):
        parts.append('产品名称：' + str(product['Product_Name']))
    category = _clean(product.get("Product_Category"))
    if category:
        parts.append(f"品类：{category}")

    material = _clean(offer.get("Material"))
    if material:
        parts.append(f"材质：{material}")

    detail = _clean(offer.get("Material_Detail"))
    if detail:
        parts.append(f"结构与材质细节：{detail}")

    function_tags = _list(product.get("Function_Tags"))
    if function_tags:
        parts.append("核心功能：" + "、".join(function_tags))

    performance = product.get("Performance_Attributes") or {}
    perf_items: list[str] = []
    if isinstance(performance, dict):
        for key, label in _PERFORMANCE_LABELS.items():
            value = performance.get(key)
            if value is not None and _clean(value):
                perf_items.append(f"{label}{_clean(value)}")
    if perf_items:
        parts.append("性能：" + "、".join(perf_items))

    scenario_tags = _list(product.get("Scenario_Tags"))
    if scenario_tags:
        parts.append("适用场景：" + "、".join(scenario_tags))

    special = _list(product.get("Special_Features"))
    if special:
        parts.append("特殊属性：" + "、".join(special))

    parts.extend("审核知识：" + e["text"] for e in approved_knowledge(product) if e.get("text"))
    for spec in basic_specifications(product):
        for field, label in RAW_SPEC_FIELDS.items():
            value = _clean(spec.get(field))
            if value:
                parts.append(label + "：" + value[:512])

    return "；".join(parts)


def _keywords(product: dict[str, Any], offer: dict[str, Any]) -> list[str]:
    values: list[str] = []
    values.append(str(product.get('Product_Name') or ''))
    values.extend(str(e.get('text', '')) for e in approved_knowledge(product))
    values.extend(_clean(spec.get(field)) for spec in basic_specifications(product) for field in RAW_SPEC_FIELDS)
    for key in ("Function_Tags", "Scenario_Tags", "Special_Features"):
        values.extend(_list(product.get(key)))

    material = _clean(offer.get("Material"))
    detail = _clean(offer.get("Material_Detail"))
    if material:
        values.append(material)
    if detail:
        values.extend([x for x in _SPLIT_RE.split(detail) if len(x) >= 2])

    perf = product.get("Performance_Attributes") or {}
    if isinstance(perf, dict):
        for key, label in _PERFORMANCE_LABELS.items():
            value = perf.get(key)
            cleaned = _clean(value)
            if value is None or not cleaned:
                continue

            rule = _PERFORMANCE_RULES.get(key) or {}
            keyword_rule = rule.get("keyword") or {}
            suppressed = {
                _clean(item).casefold()
                for item in (keyword_rule.get("suppress_label_values") or [])
                if _clean(item)
            }

            if cleaned.casefold() not in suppressed:
                values.append(label)
            values.append(f"{label}{cleaned}")

    category = _clean(product.get("Product_Category"))
    if category:
        values.append(category)

    seen: set[str] = set()
    result: list[str] = []
    for item in values:
        norm = item.casefold().strip()
        if norm and norm not in seen:
            seen.add(norm)
            result.append(item.strip())
    return result


def load_product_file(path: Path, product_data_root: Path, *, manual=None) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    product = _front_matter(text)
    if product.get("Lifecycle") == "disabled":
        return []
    if manual is None:
        manual = read_manual_knowledge(product_data_root)
    product = product_with_manual_knowledge(product, manual)
    product, performance_conflicts = with_approved_attributes(product)

    sku = _clean(product.get("SKU_ID"))
    category = _clean(product.get("Product_Category"))
    if not sku:
        raise ValueError(f"{path}: SKU_ID 不能为空")
    if not category:
        raise ValueError(f"{path}: Product_Category 不能为空")

    main_image = _clean(product.get("Main_Image")) or "main.jpg"
    image_path = (path.parent / main_image).resolve()
    try:
        image_ref = image_path.relative_to(product_data_root.resolve()).as_posix()
    except ValueError:
        image_ref = str(image_path)

    offers = product.get("Factory_Offers") or []
    if not isinstance(offers, list):
        raise ValueError(f"{path}: Factory_Offers must be a list")
    supplements = [{**entry["offer"], "OfferID": "manual-" + entry["entry_id"],
                    "Source_Reference": entry["evidence"], "Verification_Status": "approved"}
                   for entry in approved_knowledge(product) if entry.get("offer")]
    offers = [*offers, *supplements]
    knowledge_only = not offers and product.get("Knowledge_Only") is True
    if not offers and knowledge_only:
        offers = [{}]
    if not offers:
        raise ValueError(f"{path}: Factory_Offers 至少需要一条")

    records: list[dict[str, Any]] = []
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        factory = _clean(offer.get("Factory_Name"))
        if not factory and not knowledge_only:
            raise ValueError(f"{path}: Factory_Name 不能为空")

        body = _semantic_body(product, offer)
        records.append(
            {
                "record_id": _record_id(str(product.get("ProductID") or sku), str(offer.get("OfferID") or factory or "knowledge")),
                "product_id": product.get("ProductID") or str(uuid5(NAMESPACE_URL, "legacy-sku/" + sku)),
                "product_name": product.get("Product_Name"),
                "knowledge_only": knowledge_only,
                "provenance": product.get("CRM_Source") or {"source_id": "legacy"},
                "knowledge_updated_at": product.get("Knowledge_Updated_At"),
                "review_status": "source_raw_with_reviewed_knowledge" if product.get("CRM_Source") else "legacy",
                "product_sku": sku,
                "product_category": category,
                "source_file": path.resolve().as_posix(),
                "product": {
                    "main_image": image_ref if product.get("Main_Image") or not knowledge_only else None,
                    "name": product.get("Product_Name"),
                    "source_status": product.get("Source_Status") or {},
                    "specifications": basic_specifications(product),
                    "specification_text": [str(s.get("specification") or "") for s in basic_specifications(product)],
                    "manual_knowledge": [{key: value for key, value in entry.items() if key != "history"}
                                         for entry in approved_knowledge(product)],
                    "function_tags": _list(product.get("Function_Tags")),
                    "scenario_tags": _list(product.get("Scenario_Tags")),
                    "special_features": _list(product.get("Special_Features")),
                    "performance_attributes": product.get("Performance_Attributes") or {},
                    **({"performance_conflicts": performance_conflicts} if performance_conflicts else {}),
                },
                "factory_offer": {
                    **({"offer_id": offer["OfferID"]} if offer.get("OfferID") else {}),
                    "factory_name": factory,
                    "material": offer.get("Material"),
                    "material_detail": offer.get("Material_Detail"),
                    "price": offer.get("Price"),
                    "price_term": offer.get("Price_Term"),
                    "moq": offer.get("MOQ"),
                    "size_system": offer.get("Size_System"),
                    "size_range": offer.get("Size_Range"),
                    "currency": offer.get("Currency"), "unit": offer.get("Unit"),
                    "verified_at": offer.get("Verified_At"), "source_reference": offer.get("Source_Reference"),
                    "verification_status": offer.get("Verification_Status") or "legacy_unverified_current_validity",
                } if factory else None,
                "packaging_options": _list(product.get("Packaging_Options")),
                "keywords": _keywords(product, offer),
                "semantic_body": body,
                "semantic_text": PRODUCT_PREFIX + body,
            }
        )

    return records


def load_all_records(product_kb_dir: Path, product_data_root: Path) -> list[dict[str, Any]]:
    if not product_kb_dir.exists():
        raise FileNotFoundError(f"Product_KB 不存在：{product_kb_dir}")

    manual = read_manual_knowledge(product_data_root)
    records: list[dict[str, Any]] = []
    errors: list[str] = []

    for path in sorted(product_kb_dir.rglob("product.md")):
        try:
            records.extend(load_product_file(path, product_data_root, manual=manual))
        except Exception as exc:
            errors.append(f"{path}: {exc}")

    if errors:
        raise ValueError("产品资料读取失败：\n" + "\n".join(errors))

    if not records:
        raise ValueError(f"Product_KB 中没有找到有效 product.md：{product_kb_dir}")

    ids = [r["record_id"] for r in records]
    if len(ids) != len(set(ids)):
        raise ValueError("存在重复的 SKU_ID + Factory_Name，无法建立唯一检索记录")

    return records
