"""Explicit manual knowledge lifecycle; approved entries alone enter retrieval."""
import copy
from datetime import date
from math import isfinite
from uuid import uuid4
from knowledge_document import atomic_json, read_document, field_diff
from data_sources.engine import now
from data_sources.storage import (
    GenerationStore, MANUAL_KNOWLEDGE_FILE, MANUAL_PRODUCT_FIELDS,
    product_with_manual_knowledge, read_manual_knowledge,
)
from profiles.profile_loader import TAG_FIELDS, load_default_product_profile


PRODUCT_LOOKUP_FIELDS = ("product_id", "sku", "source_id", "external_id")


def matching_products(documents, *, product_id=None, sku=None, source_id=None, external_id=None):
    return [doc for doc in documents if doc.get("ProductID")
            and (product_id is None or doc["ProductID"] == product_id)
            and (sku is None or str(doc.get("SKU_ID") or "").strip().casefold() == sku.strip().casefold())
            and (source_id is None or (doc.get("CRM_Source") or {}).get("source_id") == source_id)
            and (external_id is None or (doc.get("CRM_Source") or {}).get("external_id") == external_id)]


def product_documents(generation):
    return (read_document(path) for path in (generation / "Product_KB").rglob("product.md"))


def validate_attributes(attributes):
    if not isinstance(attributes, dict) or attributes.keys() - (TAG_FIELDS.keys() | {"Performance_Attributes"}):
        raise ValueError("Use only the product profile tags and performance attributes")
    profile = load_default_product_profile()
    for field, tag_type in TAG_FIELDS.items():
        if field in attributes:
            tags = attributes[field]
            allowed = profile["tags"][tag_type]
            if not isinstance(tags, list) or any(tag not in allowed for tag in tags):
                raise ValueError("Use the product profile labels for " + field)
    values = attributes.get("Performance_Attributes", {})
    rules = profile.get("performance_attributes", {})
    if not isinstance(values, dict) or values.keys() - rules.keys():
        raise ValueError("Unknown product performance attribute")
    for field, value in values.items():
        rule = rules[field]
        if rule["type"] == "number":
            minimum = rule.get("min", -float("inf"))
            maximum = rule.get("max", float("inf"))
            valid = type(value) in (int, float) and minimum <= value <= maximum
            valid = valid and (isinstance(value, int) or isfinite(value))
        else:
            valid = isinstance(value, str) and value in rule.get("allowed", [])
        if not valid:
            raise ValueError("Invalid product performance value for " + field)


def validate_offer(offer):
    text_fields = {"Factory_Name", "Currency", "Unit", "Price_Term", "Verified_At"}
    required = text_fields | {"Price"}
    if not isinstance(offer, dict) or not required <= offer.keys() or offer.keys() - (required | {"MOQ"}):
        raise ValueError("A price offer requires factory, price, currency, unit, price term and verification date")
    if any(not isinstance(offer[field], str) or not offer[field].strip() for field in text_fields):
        raise ValueError("Price offer details cannot be blank")
    if len(offer["Currency"]) != 3 or not offer["Currency"].isascii() or not offer["Currency"].isalpha():
        raise ValueError("Use a three-letter currency code")
    price = offer["Price"]
    if type(price) not in (int, float) or not 0 < price < float("inf"):
        raise ValueError("Price must be a positive number")
    if "MOQ" in offer and (type(offer["MOQ"]) is not int or offer["MOQ"] <= 0):
        raise ValueError("MOQ must be a positive integer")
    if date.fromisoformat(offer["Verified_At"]).isoformat() != offer["Verified_At"]:
        raise ValueError("Use YYYY-MM-DD for the quote verification date")


def apply_change(doc, *, action="add", entry_id=None, text=None, actor=None, origin="human",
                 review_status="pending", attributes=None, evidence=None, offer=None):
    if action not in {"add", "edit", "delete", "approve", "body"} or not actor:
        raise ValueError("Explicit action and actor are required")
    if review_status not in {"pending", "approved", "rejected"}:
        raise ValueError("Invalid review status")
    if origin not in {"human", "ai"} or (origin == "ai" and (review_status == "approved" or action == "approve")):
        raise ValueError("AI knowledge requires later human review")
    if action in {"add", "edit"} and text is None and (attributes or offer):
        text = ""
    if action in {"add", "edit", "body"} and (not isinstance(text, str) or len(text) > 20000):
        raise ValueError("Knowledge must be bounded text")
    if any(item is not None for item in (attributes, evidence, offer)) and action not in {"add", "edit"}:
        raise ValueError("Attributes, offers and evidence are entered when adding or editing knowledge")
    if attributes is not None:
        validate_attributes(attributes)
    if evidence is not None and (not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 2000):
        raise ValueError("Evidence must be a short reference or a description of the observation")
    if offer is not None:
        validate_offer(offer)
    if action == "body":
        doc.setdefault("Markdown_History", []).append({"body": doc.body, "at": now(), "actor": actor})
        doc.body = text
        return entry_id

    entries = doc.setdefault("Knowledge_Entries", [])
    if action == "add":
        submitted = {"text": text, "origin": origin, "review_status": review_status, "attributes": attributes,
                     "evidence": evidence.strip() if evidence else None, "offer": offer}
        for existing in entries:
            if not existing.get("deleted") and all(existing.get(key) == value for key, value in submitted.items()):
                return existing["entry_id"]
        entry = {"entry_id": uuid4().hex, "revision": 1, "history": []}
        entries.append(entry)
    else:
        matched = [entry for entry in entries if entry["entry_id"] == entry_id]
        if len(matched) != 1 or matched[0].get("deleted"):
            raise ValueError("Unknown or deleted knowledge entry")
        entry = matched[0]
        entry.setdefault("history", []).append({key: copy.deepcopy(value) for key, value in entry.items() if key != "history"})
        entry["revision"] += 1
    entry.update(actor=actor, updated_at=now())
    if action in {"add", "edit"}:
        entry.update(text=text, origin=origin, review_status=review_status)
        if attributes is not None:
            entry["attributes"] = attributes
        if evidence is not None:
            entry["evidence"] = evidence.strip()
        if offer is not None:
            entry["offer"] = offer
    elif action == "delete":
        entry.update(deleted=True, review_status="deleted")
    else:
        entry["review_status"] = "approved"
    if entry["review_status"] == "approved" and (entry.get("attributes") or entry.get("offer")) and not entry.get("evidence"):
        raise ValueError("Provide the evidence for the attributes or quote before approval")
    return entry["entry_id"]


class KnowledgeManager:
    def __init__(self, root, index_builder):
        self.store, self.index_builder = GenerationStore(root), index_builder

    def change(self, product_id, *, action="add", entry_id=None, text=None, actor=None,
               origin="human", review_status="pending", attributes=None, evidence=None, offer=None):
        changes = [{"product_id": product_id, "action": action, "entry_id": entry_id, "text": text,
                    "attributes": attributes, "evidence": evidence, "offer": offer}]
        result = self.submit(changes, actor=actor, origin=origin, review_status=review_status)
        return {**result, "entry_id": result["changes"][0]["entry_id"]}

    def find(self, sku, source_id=None):
        if not sku.strip():
            return []
        return matching_products(product_documents(self.store.current()), sku=sku, source_id=source_id)

    def submit(self, changes, *, actor, origin="human", review_status="pending", locations=None):
        """Save all submissions and publish a single index generation upon success."""
        if not isinstance(changes, list) or not changes:
            raise ValueError("The maintenance file requires one or more product entries")
        fields = set(PRODUCT_LOOKUP_FIELDS) | {"action", "entry_id", "text", "attributes", "evidence", "offer"}
        for item in changes:
            if not isinstance(item, dict) or item.keys() - fields or not (item.get("sku") or item.get("product_id")):
                raise ValueError("每条补充需要产品编号 sku 或已核实的 product_id")
            if any(not isinstance(item[key], str) or not item[key].strip() for key in PRODUCT_LOOKUP_FIELDS if key in item):
                raise ValueError("产品编号和来源 ID 必须填写为非空文本")
        with self.store.lock():
            current = self.store.current()
            documents = list(product_documents(current))
            manual = read_manual_knowledge(current)
            updates, receipts = [], []
            for index, item in enumerate(changes):
                where = f"{locations[index]} " if locations else ""
                lookup = {key: item[key] for key in PRODUCT_LOOKUP_FIELDS if key in item}
                matches = matching_products(documents, **lookup)
                if len(matches) != 1:
                    problem = "产品编号有重号，请填写对应的CRM 产品ID。" if matches else "未找到该产品，请核对产品编号和CRM 产品ID。"
                    raise ValueError(where + problem + "  " + str(item.get("sku") or item["product_id"]) + "（需匹配到唯一产品）")
                raw = matches[0]
                product_id = raw["ProductID"]
                before = product_with_manual_knowledge(raw, manual)
                doc = copy.deepcopy(before)
                options = {key: value for key, value in item.items() if key not in PRODUCT_LOOKUP_FIELDS}
                try:
                    entry_id = apply_change(doc, actor=actor, origin=origin, review_status=review_status, **options)
                except ValueError as exc:
                    raise ValueError(where + str(exc)) from exc
                receipt = {"product_id": product_id, "entry_id": entry_id, "action": item.get("action", "add")}
                receipts.append(receipt)
                if doc == before and doc.body == before.body:
                    continue
                doc["Knowledge_Updated_At"] = now()
                manual[product_id] = {
                    "sku": raw.get("SKU_ID"), "source": raw.get("CRM_Source") or {},
                    "fields": {key: doc[key] for key in MANUAL_PRODUCT_FIELDS if key in doc},
                    **({"body": doc.body} if doc.body != raw.body else {}),
                }
                updates.append({**receipt, "field_diff": field_diff(before, doc)})
            if not updates:
                return {"status": "NO_CHANGE", "generation_id": current.name, "index": None, "changes": receipts}
            candidate, previous = self.store.candidate()
            atomic_json(candidate / MANUAL_KNOWLEDGE_FILE, manual)
            report = {"kind": "manual_knowledge", "changes": updates}
            atomic_json(candidate / "_State/change-set.json", report)
            build = self.index_builder(candidate)
            generation = self.store.publish(candidate, previous, build, report)
            return {"status": "PUBLISHED", "generation_id": generation, "index": build, "changes": receipts}
